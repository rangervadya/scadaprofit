"""Conservative cleanup and recovery using the original raster evidence."""
from collections import defaultdict
import math

import cv2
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

def recover_raster_diagonal(edges, bgr, ocr_status):
    """Recover a unique diagonal obscured by a broad OCR fallback box."""
    height, width = bgr.shape[:2]
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    ink = gray < 185
    allowed = {"ambiguous-component", "blue-note-block-review"}

    def supported(a, b):
        length = float(np.linalg.norm(b - a))
        points = np.rint(np.linspace(a, b, max(2, round(length) + 1))).astype(int)
        hits = [
            0 <= x < width and 0 <= y < height
            and ink[max(0, y-2):y+3, max(0, x-2):x+3].any()
            for x, y in points
        ]
        longest_break = max(map(len, "".join("1" if hit else "0" for hit in hits).split("1")))
        return np.mean(hits) >= 0.95 and longest_break <= 3

    def angle(a, b):
        norm = np.linalg.norm(a) * np.linalg.norm(b)
        if not norm:
            return 180.0
        return math.degrees(math.acos(float(np.clip(np.dot(a, b) / norm, -1, 1))))

    def join(left, right):
        _, _, a, b = left
        _, _, c, d = right
        gap = c - b
        length = float(np.linalg.norm(gap))
        if length > min(width, height) * 0.075:
            return None
        turn = (max(angle(b-a, gap), angle(gap, d-c))
                if length > 0.5 else angle(b-a, d-c))
        return length if turn <= 8 and supported(b, c) else None

    blocks = (ocr_status.get("qwen") or {}).get("block_diagnostics") or []
    next_id = max(
        (int(e["id"][1:]) for e in edges
         if isinstance(e.get("id"), str) and e["id"].startswith("E")
         and e["id"][1:].isdecimal()),
        default=0,
    ) + 1
    recovered = 0

    for block in blocks:
        if block.get("strategy") != "whole-block-fallback":
            continue
        if block.get("row_peaks", 0) < 4 or block.get("accepted_lines", 0) < 3:
            continue
        box = block.get("bbox") or {}
        try:
            x, y, w, h = (float(box[k]) for k in ("x", "y", "w", "h"))
        except (KeyError, TypeError, ValueError):
            continue
        if not (0 < w <= width * 0.35 and 0 < h <= height * 0.35):
            continue

        def inside(points):
            return len(points) >= 2 and all(x <= px <= x+w and y <= py <= y+h
                                            for px, py in points)

        adjacent = defaultdict(list)
        selected = []
        for edge in edges:
            geometry = edge.get("geometry") or []
            raw = edge.get("raw_geometry") or []
            if not inside(geometry):
                continue
            if edge.get("cad_include") is True:
                selected.append(edge)
                continue
            if (edge.get("cad_reason") not in allowed or edge.get("source") == "manual"
                    or len(geometry) != 2 or len(raw) != 2 or not inside(raw)
                    or edge.get("ocr_overlap", 0) >= 0.1
                    or edge.get("text_crossing") or not edge.get("component_id")):
                continue
            start, end = edge.get("from"), edge.get("to")
            if not start or not end or start == end:
                continue
            a, b = np.asarray(raw, dtype=float)
            g0, g1 = np.asarray(geometry, dtype=float)
            if np.linalg.norm(a-g0) + np.linalg.norm(b-g1) > np.linalg.norm(b-g0) + np.linalg.norm(a-g1):
                a, b = b, a
            if np.linalg.norm(b-a) < 8 or not supported(a, b):
                continue
            adjacent[start].append((end, edge, a, b))
            adjacent[end].append((start, edge, b, a))

        candidates = defaultdict(list)
        for start, first_edges in adjacent.items():
            for first in first_edges:
                for second in adjacent[first[0]]:
                    component = first[1]["component_id"]
                    if second[0] == start or second[1]["component_id"] != component:
                        continue
                    gap1 = join(first, second)
                    if gap1 is None:
                        continue
                    for third in adjacent[second[0]]:
                        end = third[0]
                        if (end in {start, first[0], second[0]} or str(start) >= str(end)
                                or third[1]["component_id"] != component):
                            continue
                        chain = first, second, third
                        if not any(item[1]["cad_reason"] == "blue-note-block-review" for item in chain):
                            continue
                        delta = np.abs(third[3] - first[2])
                        if min(delta) < 0.25 * max(delta):
                            continue
                        gap2 = join(second, third)
                        if gap2 is not None:
                            candidates[start, first[0], second[0], end].append((gap1 + gap2, chain))

        if len(candidates) != 1:
            continue
        (start, joint1, joint2, end), options = next(iter(candidates.items()))
        options.sort(key=lambda option: option[0])
        if len(options) > 1 and options[1][0] - options[0][0] < 2:
            continue
        _, chain = options[0]

        # Require one competing automatic edge in the same OCR box.
        # Leave the candidate alone when another selected edge touches its interior.
        interior = {joint1, joint2}
        touching = [
            edge for edge in edges
            if edge.get("cad_include") is True
            and {edge.get("from"), edge.get("to")} & interior
        ]
        if len(touching) != 1 or touching[0] not in selected:
            continue
        competitor = touching[0]
        if (competitor.get("component_id") != chain[0][1]["component_id"]
                or competitor.get("source") == "manual"
                or competitor.get("cad_reason") != "collinear-continuation"):
            continue

        points = []
        for _, _, a, b in chain:
            for point in (a.tolist(), b.tolist()):
                if not points or math.dist(points[-1], point) > 0.01:
                    points.append(point)

        source_edges = [item[1] for item in chain]
        competitor["cad_include"] = False
        competitor["cad_reason"] = "raster-diagonal-alternative-review"
        edges.append({
            "id": f"E{next_id}",
            "from": start,
            "to": end,
            "geometry": points,
            "source": "candidate",
            "detector": "RASTER_DIAGONAL",
            "component_id": source_edges[0]["component_id"],
            "confidence": min(float(edge.get("confidence") or 0) for edge in source_edges),
            "cad_include": True,
            "cad_reason": "raster-diagonal-recovery",
            "recovered_from": [edge["id"] for edge in source_edges],
        })
        next_id += 1
        recovered += 1

    return recovered


def recover_raster_tee_runs(edges, bgr):
    """Recover two raster-backed runs with a shared observed branch contact."""
    height, width = bgr.shape[:2]
    ink = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY) < 185

    def supported(a, b):
        length = float(np.linalg.norm(b - a))
        points = np.rint(np.linspace(a, b, max(2, round(length) + 1))).astype(int)
        hits = [
            0 <= x < width and 0 <= y < height
            and ink[max(0, y-2):y+3, max(0, x-2):x+3].any()
            for x, y in points
        ]
        breaks = "".join("1" if hit else "0" for hit in hits).split("1")
        return np.mean(hits) >= .95 and max(map(len, breaks)) <= 3

    def straight(a, b):
        na, nb = np.linalg.norm(a), np.linalg.norm(b)
        return bool(na and nb and np.dot(a, b) >= na * nb * math.cos(math.radians(8)))

    def joined(left, right):
        _, _, a, b = left
        _, _, c, d = right
        gap = c - b
        length = np.linalg.norm(gap)
        if length > min(width, height) * .075 or not straight(b-a, d-c):
            return False
        return length <= .5 or (
            straight(b-a, gap) and straight(gap, d-c) and supported(b, c)
        )

    adjacent = defaultdict(list)
    for edge in edges:
        if (edge.get("cad_include") is not False
                or edge.get("cad_reason") != "ambiguous-component"
                or edge.get("continuation_candidate") is not True
                or edge.get("source") == "manual"
                or edge.get("text_crossing")
                or (edge.get("ocr_overlap") or 0) >= .10):
            continue
        raw = edge.get("raw_geometry") or []
        geometry = edge.get("geometry") or []
        start, end = edge.get("from"), edge.get("to")
        component = edge.get("component_id")
        if len(raw) != 2 or len(geometry) != 2 or not component or not start or not end or start == end:
            continue
        a, b = np.asarray(raw, dtype=float)
        g0, g1 = np.asarray(geometry, dtype=float)
        if np.linalg.norm(a-g0) + np.linalg.norm(b-g1) > np.linalg.norm(b-g0) + np.linalg.norm(a-g1):
            a, b = b, a
        if np.linalg.norm(b-a) < 8 or not supported(a, b):
            continue

        dx, dy = np.abs(b-a)
        if dy <= dx * .16:
            axis = 0
        elif dx <= dy * .16:
            axis = 1
        else:
            continue
        adjacent[component, axis, start].append((end, edge, a, b))
        adjacent[component, axis, end].append((start, edge, b, a))

    horizontal = defaultdict(list)
    vertical = defaultdict(list)
    for (component, axis, start), first_edges in adjacent.items():
        for first in first_edges:
            for second in adjacent[component, axis, first[0]]:
                if second[0] == start or not joined(first, second):
                    continue
                for third in adjacent[component, axis, second[0]]:
                    if third[0] in {start, first[0], second[0]} or not joined(second, third):
                        continue
                    chain = (first, second, third)
                    if axis == 0:
                        if third[3][0] > first[2][0]:
                            horizontal[component, second[0]].append((start, chain))
                    else:
                        vertical[component, start].append(chain)

    def geometry(parts):
        points = []
        for _, _, a, b in parts:
            for point in (a.tolist(), b.tolist()):
                if not points or math.dist(points[-1], point) > .01:
                    points.append(point)
        return points

    def activate(edge, start, end, points, source_ids):
        edge.update(
            {"from": start, "to": end, "geometry": points,
             "auto_joined_gap": False, "cad_include": True,
             "cad_reason": "raster-tee-continuation", "recovered_from": source_ids}
        )

    recovered = 0
    used = set()
    for key, runs in horizontal.items():
        pairs = [
            (start, trunk, branch)
            for start, trunk in runs
            for branch in vertical.get(key, [])
            if np.linalg.norm(trunk[2][2] - branch[0][2]) <= .75
        ]
        if len(pairs) != 1:
            continue
        start, trunk, branch = pairs[0]
        trunk_ids = [part[1]["id"] for part in trunk]
        branch_ids = [part[1]["id"] for part in branch]
        ids = set(trunk_ids + branch_ids)
        if len(ids) != 6 or ids & used:
            continue

        # Preserve internal graph connections if another accepted edge uses them.
        internal = {trunk[0][0], branch[0][0], branch[1][0]}
        blockers = [
            edge for edge in edges
            if edge.get("cad_include") is True
            and {edge.get("from"), edge.get("to")} & internal
        ]
        if blockers:
            if len(blockers) != 1:
                continue
            blocker = blockers[0]
            raw = blocker.get("raw_geometry") or []
            if (blocker.get("source") == "manual" or blocker.get("detector") == "MANUAL"
                    or blocker.get("cad_reason") != "collinear-continuation"
                    or len(raw) != 2):
                continue

            a, b = np.asarray(raw, dtype=float)
            delta = b - a
            length = float(np.linalg.norm(delta))
            if not 8 <= length <= min(width, height) * .03:
                continue

            normal = np.array([-delta[1], delta[0]]) / length
            points = np.linspace(a, b, max(2, round(length) + 1))
            hits = np.zeros(len(points), dtype=bool)
            for offset in (-1, 0, 1):
                xs, ys = np.rint(points + offset * normal).astype(int).T
                valid = (0 <= xs) & (xs < width) & (0 <= ys) & (ys < height)
                hits[valid] |= ink[ys[valid], xs[valid]]

            if hits.mean() >= .50 or hits[:8].mean() >= .50 or hits[-8:].mean() >= .50:
                continue
            blocker["cad_include"] = False
            blocker["cad_reason"] = "unsupported-tee-contact-review"

        junction = key[1]
        activate(trunk[1][1], start, junction, geometry(trunk[:2]), trunk_ids[:2])
        activate(branch[0][1], junction, branch[-1][0], geometry(branch), branch_ids)
        trunk[2][1]["cad_include"] = True
        trunk[2][1]["cad_reason"] = "raster-tee-continuation"

        used.update(ids)
        recovered += 1

    return recovered
