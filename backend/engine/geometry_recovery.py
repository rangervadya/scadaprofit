"""Conservative cleanup and recovery using the original raster evidence."""
from collections import defaultdict
import math

import numpy as np


def _review_unsupported_margin_strokes(edges, ink):
    """Keep long, unsupported vertical detections near page sides for review."""
    height, width = ink.shape[:2]
    margin = width * 0.05

    for edge in edges:
        if not edge.get("cad_include"):
            continue

        points = edge.get("geometry") or []
        if len(points) < 2:
            continue

        xs, ys = zip(*points)
        if max(ys) - min(ys) < height * 0.25 or max(xs) - min(xs) > 3:
            continue
        if min(xs) > margin and max(xs) < width - 1 - margin:
            continue

        y0 = max(0, math.ceil(min(ys)))
        y1 = min(height, math.floor(max(ys)) + 1)
        if y1 <= y0:
            continue

        x = round((min(xs) + max(xs)) / 2)
        x0 = max(0, x - 2)
        x1 = min(width, x + 3)
        if x1 <= x0:
            continue

        supported_rows = np.any(ink[y0:y1, x0:x1] != 0, axis=1)
        if supported_rows.mean() < 0.15:
            edge["cad_include"] = False
            edge["cad_reason"] = "unsupported-margin-stroke-review"


def filter_paper_rules(edges, ink):
    """Keep horizontal ruling and unsupported margin strokes for review."""
    _review_unsupported_margin_strokes(edges, ink)
    width = ink.shape[1]
    ruling = np.count_nonzero(ink, axis=1) >= width * 0.85
    if not ruling.any():
        return ink
    rows = np.flatnonzero(ruling)
    for edge in edges:
        points = edge.get('geometry', ())
        if len(points) < 2:
            continue
        xs, ys = zip(*points)
        if max(xs) - min(xs) < max(30, width * 0.04) or max(ys) - min(ys) > 3:
            continue
        if np.any((rows >= max(ys) - 2) & (rows <= min(ys) + 2)):
            edge['cad_include'] = False
            edge['cad_reason'] = 'paper-rule-review'
    result = ink.copy()
    result[rows] = 0
    return result


def recover_vertical_connections(nodes, edges, ink, text_mask=None):
    """Connect separate primary routes across a nearly continuous ink stroke."""
    height, width = ink.shape
    coordinates = {node['id']: (node['x'], node['y']) for node in nodes}
    primary = defaultdict(set)
    anchors = set()
    existing = set()
    for edge in edges:
        a, b = edge['from'], edge['to']
        existing.add(frozenset((a, b)))
        if edge.get('cad_include') and a in coordinates and b in coordinates:
            primary[a].add(b)
            primary[b].add(a)
            if math.dist(coordinates[a], coordinates[b]) >= 35:
                anchors.update((a, b))

    components = {}
    for start in primary:
        if start in components:
            continue
        pending = [start]
        while pending:
            node = pending.pop()
            if node not in components:
                components[node] = start
                pending.extend(primary[node])

    candidates = defaultdict(list)
    anchors = sorted(anchors, key=lambda node: coordinates[node][1])
    max_length = min(120, height * 0.15)
    for index, a in enumerate(anchors):
        ax, ay = coordinates[a]
        for b in anchors[index + 1:]:
            bx, by = coordinates[b]
            dy = by - ay
            if dy > max_length:
                break
            if (dy < 35 or abs(bx - ax) > min(9, dy * 0.10)
                    or components[a] == components[b] or frozenset((a, b)) in existing):
                continue
            # A sustained dark column must be visible between the endpoints.
            # Ignore only a short margin at the existing junctions.
            t = np.linspace(0.06, 0.94, max(12, round(dy)))
            xs = np.clip(np.rint(ax + (bx - ax) * t).astype(int), 0, width - 1)
            ys = np.clip(np.rint(ay + dy * t).astype(int), 0, height - 1)
            corridor = np.clip(xs[:, None] + np.arange(-2, 3), 0, width - 1)
            hits = np.any(ink[ys[:, None], corridor] != 0, axis=1)
            support = float(hits.mean())
            gaps = np.diff(np.flatnonzero(np.r_[True, hits, True])) - 1
            if support < 0.96 or gaps.max() > 4:
                continue
            if text_mask is not None and np.count_nonzero(text_mask[ys, xs]) > len(xs) * 0.12:
                continue
            candidates[a].append((b, support))
            candidates[b].append((a, support))

    added = 0
    node_by_id = {node['id']: node for node in nodes}
    for a in anchors:
        if len(candidates[a]) != 1:
            continue
        b, support = candidates[a][0]
        if coordinates[a][1] >= coordinates[b][1] or len(candidates[b]) != 1:
            continue
        if components[a] == components[b]:
            continue
        old_component = components[b]
        for node, component in components.items():
            if component == old_component:
                components[node] = components[a]
        added += 1
        edges.append({
            'id': f'IR{added}', 'from': a, 'to': b,
            'geometry': [list(coordinates[a]), list(coordinates[b])],
            'cad_include': True, 'cad_reason': 'ink-supported-vertical-connection',
            'detector': 'INK', 'source': 'ink-recovery', 'ink_support': round(support, 3),
            'confidence': round(support * 0.85, 3), 'suggested_role': 'pipe',
        })
        for node_id in (a, b):
            node = node_by_id[node_id]
            node['degree'] += 1
            node['review'] = False
    return added


def review_ocr_note_strokes(edges, annotations):
    """Keep blue strokes inside compact, clustered OCR boxes for review."""
    boxes = []
    for annotation in annotations or ():
        if annotation.get("source") != "tesseract":
            continue
        text = annotation.get("text") or ""
        if not any(char.isalpha() for char in text):
            continue
        if sum(char.isalnum() for char in text) < 2:
            continue
        box = annotation.get("bbox") or {}
        try:
            x, y, width, height = (float(box[key]) for key in ("x", "y", "w", "h"))
        except (KeyError, TypeError, ValueError):
            continue
        if 8 <= width <= 150 and 8 <= height <= 65:
            boxes.append((x, y, width, height))

    centers = [(x + width / 2, y + height / 2) for x, y, width, height in boxes]
    supported = []
    for (x, y, width, height), (cx, cy) in zip(boxes, centers):
        rows = [ny for nx, ny in centers if abs(nx - cx) <= 150 and abs(ny - cy) <= 120]
        if len(rows) >= 4 and max(rows) - min(rows) >= 35:
            supported.append((x - 3, y - 3, x + width + 3, y + height + 3))

    demoted = 0
    for edge in edges:
        if edge.get("cad_include") is not True:
            continue
        if edge.get("source") == "manual" or edge.get("inkColor") != "blue":
            continue
        points = edge.get("geometry") or []
        if len(points) < 2:
            continue
        if any(
            all(left <= x <= right and top <= y <= bottom for x, y in points)
            for left, top, right, bottom in supported
        ):
            edge["cad_include"] = False
            edge["cad_reason"] = "ocr-note-stroke-review"
            demoted += 1
    return demoted
