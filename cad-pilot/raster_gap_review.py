"""Find short gaps on blue ink for review by a CAD operator."""

from heapq import heappop, heappush
from itertools import combinations
from math import cos, hypot, radians
import json
import sys

import numpy as np
from PIL import Image


NEIGHBORS = [(dy, dx, hypot(dx, dy)) for dy in (-1, 0, 1)
             for dx in (-1, 0, 1) if dx or dy]
MIN_END_ALIGNMENT = cos(radians(30))


def ink_distance(mask):
    """Distance to blue ink within the radius used by the gap checks."""
    radius = 3
    height, width = mask.shape
    padded = np.pad(mask, radius)
    distance = np.full(mask.shape, radius + 1.0, dtype=np.float32)
    for dy in range(-radius, radius + 1):
        for dx in range(-radius, radius + 1):
            shifted = padded[radius + dy:radius + dy + height,
                             radius + dx:radius + dx + width]
            distance[shifted] = np.minimum(distance[shifted], hypot(dx, dy))
    return distance


def segment_distances(points, starts, ends):
    vectors = ends - starts
    relative = points[:, None] - starts
    length_sq = np.maximum(np.sum(vectors ** 2, axis=1), 1e-8)
    along = np.clip(np.sum(relative * vectors, axis=2) / length_sq, 0., 1.)
    return np.linalg.norm(relative - vectors * along[:, :, None], axis=2)


def simplify(points, tolerance=1.1):
    if len(points) <= 2:
        return points
    distances = segment_distances(points, points[:1], points[-1:])[:, 0]
    split = np.argmax(distances)
    if distances[split] <= tolerance:
        return points[[0, -1]]
    return np.vstack((simplify(points[:split + 1], tolerance)[:-1],
                      simplify(points[split:], tolerance)))


def raster_route(a, b, distance, chord):
    low = np.maximum(0, np.floor(np.minimum(a, b) - 13).astype(int))
    high = np.minimum(distance.shape[::-1], np.ceil(np.maximum(a, b) + 14).astype(int))
    crop = distance[low[1]:high[1], low[0]:high[0]]
    start = tuple((np.rint(a).astype(int) - low)[::-1])
    end = tuple((np.rint(b).astype(int) - low)[::-1])
    if max(crop[start], crop[end]) > 2.25:
        return None

    best, previous = {start: 0.}, {}
    queue = [(hypot(start[0] - end[0], start[1] - end[1]), 0., start)]
    height, width = crop.shape
    while queue:
        _, cost, position = heappop(queue)
        if cost != best[position]:
            continue
        if position == end:
            path = [position]
            while position != start:
                position = previous[position]
                path.append(position)
            points = np.array(path[::-1], dtype=float)[:, ::-1] + low
            points[0], points[-1] = a, b
            return simplify(points)

        y, x = position
        for dy, dx, length in NEIGHBORS:
            yy, xx = y + dy, x + dx
            if not (0 <= yy < height and 0 <= xx < width) or crop[yy, xx] > 2.25:
                continue
            next_pos = yy, xx
            next_cost = cost + length * (1 + .26 * crop[next_pos])
            if next_cost > 2.3 * chord or next_cost >= best.get(next_pos, float('inf')):
                continue
            best[next_pos] = next_cost
            previous[next_pos] = position
            estimate = next_cost + hypot(yy - end[0], xx - end[1])
            heappush(queue, (estimate, next_cost, next_pos))
    return None


def route_cost(path, chord, first_direction, last_direction, distance, other_segments):
    if path is None or not 2 <= len(path) <= 8:
        return None
    vectors = np.diff(path, axis=0)
    lengths = np.linalg.norm(vectors, axis=1)
    if min(lengths) < 2 or lengths.sum() > 1.4 * chord:
        return None
    directions = vectors / lengths[:, None]
    # A connection must leave both pipes along their local axis. A side stroke
    # or a bent leader can have strong ink without satisfying this condition.
    if min(directions[0] @ first_direction, -directions[-1] @ last_direction) < MIN_END_ALIGNMENT:
        return None
    if np.any(np.sum(directions[1:] * directions[:-1], axis=1) < .10):
        return None

    points = np.concatenate([
        np.linspace(a, b, int(np.ceil(length)) + 1)
        for a, b, length in zip(path, path[1:], lengths)
    ])
    x, y = np.rint(points).astype(int).T
    if np.any((x < 0) | (y < 0) | (x >= distance.shape[1]) | (y >= distance.shape[0])):
        return None
    support = distance[y, x]
    if np.mean(support <= 2.25) < .98 or np.max(support) > 3.15:
        return None
    middle = points[(np.linalg.norm(points - path[0], axis=1) > 5)
                    & (np.linalg.norm(points - path[-1], axis=1) > 5)]
    if len(middle) and np.any(segment_distances(middle, *other_segments) < 2):
        return None
    return float(lengths.sum() + np.mean(support) * 8 + len(path) * 2)


def candidates(pipes, distance):
    lines = [np.asarray(pipe['points'], dtype=float) for pipe in pipes]
    segments = [(a, b, i) for i, line in enumerate(lines)
                for a, b in zip(line, line[1:]) if np.linalg.norm(a - b) >= 1]
    if len(segments) < 2:
        return []
    starts = np.stack([s[0] for s in segments])
    ends = np.stack([s[1] for s in segments])
    owners = np.asarray([s[2] for s in segments])

    free = []
    for i, line in enumerate(lines):
        for endpoint, neighbor in ((line[0], line[1]), (line[-1], line[-2])):
            x, y = np.rint(endpoint).astype(int)
            if not (0 <= x < distance.shape[1] and 0 <= y < distance.shape[0]):
                continue
            direction = endpoint - neighbor
            length = np.linalg.norm(direction)
            if length < 1:
                continue
            others = owners != i
            if np.any(segment_distances(endpoint[None, :], starts[others], ends[others]) <= 2.5):
                continue
            free.append((i, endpoint, direction / length))

    ranked = []
    for (i, a, u), (j, b, v) in combinations(free, 2):
        chord = np.linalg.norm(b - a)
        if i == j or not 12 <= chord <= 70 or min(u @ (b - a), v @ (a - b)) < -.1 * chord:
            continue
        others = (owners != i) & (owners != j)
        routes = [np.stack((a, b)), raster_route(a, b, distance, chord)]
        options = [(cost, path) for path in routes
                   if (cost := route_cost(path, chord, u, v, distance, (starts[others], ends[others]))) is not None]
        if options:
            cost, path = min(options, key=lambda option: option[0])
            ranked.append((cost, i, j, path))

    accepted, used = [], set()
    for _, i, j, path in sorted(ranked, key=lambda item: item[0]):
        anchors = ((i, tuple(path[0])), (j, tuple(path[-1])))
        if any(anchor in used for anchor in anchors):
            continue
        used.update(anchors)
        accepted.append({
            'id': f'gap_{len(accepted) + 1}',
            'anchorPipeIds': [pipes[i]['id'], pipes[j]['id']],
            'points': path.round(2).tolist(),
        })
        if len(accepted) == 32:
            break
    return accepted


def main():
    project = json.load(sys.stdin)
    with Image.open(sys.argv[1]) as image:
        if image.size != (project['width'], project['height']):
            raise SystemExit('Prepared image dimensions must match the CAD graph.')
        red, green, blue = np.moveaxis(np.asarray(image.convert('RGB'), dtype=np.int16), -1, 0)
    mask = (blue - red >= 9) & (blue - green >= 5) & (red < 200)
    print(json.dumps(candidates(project['pipes'], ink_distance(mask))))


if __name__ == '__main__':
    main()
