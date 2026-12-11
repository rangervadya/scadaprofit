#!/usr/bin/env python3
"""CAD Reconstruction Engine: non-destructive candidate geometry extraction.

Geometry and OCR are parallel channels. OCR boxes are NEVER subtracted from the
geometry image, because doing so can sever a pipe under a handwritten label.
Detected segments are candidates; ambiguous joins remain review items.
"""
from __future__ import annotations
import argparse
import json
import math
import os
import re
import sys
import time
import base64
import hashlib
import socket
import urllib.request
import urllib.error
from contextvars import ContextVar
from io import BytesIO
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageOps

from structured_model import build_document_model
from recognition_channels import split_recognition_channels
from cad_symbols import catalog_manifest
from topology_reconstruction import attach_pipes_to_symbols, split_segments_at_endpoint_junctions
from annotation_linking import link_annotations
from engineering_validation import validate_engineering_model
from clean_layout import build_clean_layout
from clean_export import build_layout_svg, build_layout_dxf
from drawing_template import build_drawing_template
from drawing_quality import validate_clean_layout
from cad_overlay import render_cad_alignment_overlay
from pipeline_diagnostics import build_pipeline_diagnostics
from reference_vectorization import build_reference_trace
from centerline_vectorization import build_centerline_trace
from geometry_recovery import filter_paper_rules, recover_vertical_connections
from geometry_recovery import recover_raster_diagonal, recover_raster_tee_runs, review_ocr_note_strokes
from openrouter_ai import (
    DEFAULT_MODEL as DEFAULT_OPENROUTER_MODEL, test_openrouter_ai,
    openrouter_ocr_annotations, openrouter_semantic_routes,
)
from moss_ai import (
    DEFAULT_MODEL as DEFAULT_MOSS_MODEL, test_moss_ai,
    moss_ocr_annotations, moss_semantic_routes,
)


_QWEN_AUDIT: ContextVar[dict | None] = ContextVar('qwen_audit', default=None)


def _progress(stage: str, message: str) -> None:
    """Emit a concise, immediately flushed progress line for the parent process."""
    safe_stage = re.sub(r'[^A-Z0-9_-]', '', str(stage).upper())[:16] or 'JOB'
    safe_message = re.sub(r'[\r\n]+', ' ', str(message)).strip()[:500]
    sys.stderr.write(f'[{safe_stage}] {safe_message}\n')
    sys.stderr.flush()


def load_image(path: str) -> np.ndarray:
    pil = ImageOps.exif_transpose(Image.open(path)).convert('RGB')
    return cv2.cvtColor(np.array(pil), cv2.COLOR_RGB2BGR)


def _order_quad(points: np.ndarray) -> np.ndarray:
    points = np.asarray(points, dtype=np.float32).reshape(4, 2)
    ordered = np.zeros((4, 2), dtype=np.float32)
    sums, diffs = points.sum(axis=1), np.diff(points, axis=1).reshape(-1)
    ordered[0], ordered[2] = points[np.argmin(sums)], points[np.argmax(sums)]
    ordered[1], ordered[3] = points[np.argmin(diffs)], points[np.argmax(diffs)]
    return ordered


def _detect_page_quad(bgr: np.ndarray) -> np.ndarray | None:
    """Find a large four-corner paper boundary; return None when uncertain."""
    h, w = bgr.shape[:2]
    scale = min(1.0, 1400.0 / max(h, w))
    small = cv2.resize(bgr, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA) if scale < 1 else bgr
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    blurred = cv2.GaussianBlur(gray, (5, 5), 0)
    edges = cv2.Canny(blurred, 35, 110)
    edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8), iterations=2)
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    image_area = float(small.shape[0] * small.shape[1])
    for contour in sorted(contours, key=cv2.contourArea, reverse=True)[:12]:
        if cv2.contourArea(contour) < image_area * 0.42:
            break
        perimeter = cv2.arcLength(contour, True)
        approx = cv2.approxPolyDP(contour, 0.018 * perimeter, True)
        if len(approx) == 4 and cv2.isContourConvex(approx):
            quad = _order_quad(approx.reshape(4, 2) / scale)
            side_lengths = [np.linalg.norm(quad[(i + 1) % 4] - quad[i]) for i in range(4)]
            if min(side_lengths) >= min(h, w) * 0.35:
                return quad
    return None


def _warp_page(bgr: np.ndarray, quad: np.ndarray) -> np.ndarray:
    tl, tr, br, bl = _order_quad(quad)
    width = max(np.linalg.norm(tr - tl), np.linalg.norm(br - bl))
    height = max(np.linalg.norm(bl - tl), np.linalg.norm(br - tr))
    target_w, target_h = max(2, int(round(width))), max(2, int(round(height)))
    destination = np.array([[0, 0], [target_w - 1, 0], [target_w - 1, target_h - 1], [0, target_h - 1]], dtype=np.float32)
    transform = cv2.getPerspectiveTransform(np.array([tl, tr, br, bl], dtype=np.float32), destination)
    return cv2.warpPerspective(bgr, transform, (target_w, target_h), borderValue=(255, 255, 255))


def _detect_text_rotation(bgr: np.ndarray) -> tuple[int, float, float]:
    """Use Tesseract OSD only when both orientation and script evidence are strong.

    Technical drawings contain sparse labels, symbols and dimension lines. OSD can
    misclassify such pages (for example, report Arabic with very low script
    confidence) and a weak 180-degree guess must not rotate the source image.
    Thresholds are configurable for deployments with a validated document set.
    """
    min_orientation = max(0.0, float(os.getenv('OSD_MIN_ORIENTATION_CONFIDENCE', '8.0')))
    min_script = max(0.0, float(os.getenv('OSD_MIN_SCRIPT_CONFIDENCE', '2.0')))
    try:
        import pytesseract
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        result = pytesseract.image_to_osd(Image.fromarray(rgb), config='--psm 0')
        rotate_match = re.search(r'Rotate:\s*(0|90|180|270)', result)
        confidence_match = re.search(r'Orientation confidence:\s*([0-9.]+)', result)
        script_confidence_match = re.search(r'Script confidence:\s*([0-9.]+)', result)
        rotation = int(rotate_match.group(1)) if rotate_match else 0
        confidence = float(confidence_match.group(1)) if confidence_match else 0.0
        script_confidence = float(script_confidence_match.group(1)) if script_confidence_match else 0.0
        trusted = confidence >= min_orientation and script_confidence >= min_script
        return (rotation if trusted else 0, confidence, script_confidence)
    except Exception:
        return 0, 0.0, 0.0


def _detect_text_rotation_fallback(bgr: np.ndarray) -> dict[str, Any] | None:
    """Score four page orientations with OCR when Tesseract OSD is inconclusive.

    This deliberately requires a clear score margin: on sparse engineering
    drawings a weak OCR guess must not override the user's source image.
    Returns diagnostics even when no orientation is accepted.
    """
    try:
        import pytesseract
        from pytesseract import Output

        max_edge = max(300, min(1800, int(os.getenv('OSD_FALLBACK_MAX_EDGE', '900'))))
        timeout = max(1.0, min(15.0, float(os.getenv('OSD_FALLBACK_TIMEOUT_SECONDS', '4.0'))))
        min_score = max(0.0, float(os.getenv('OSD_FALLBACK_MIN_SCORE', '18.0')))
        min_gap = max(0.0, float(os.getenv('OSD_FALLBACK_MIN_GAP', '3.0')))
        min_margin = max(0.0, min(1.0, float(os.getenv('OSD_FALLBACK_MIN_MARGIN', '0.12'))))
        lang = os.getenv('OSD_FALLBACK_LANG', 'rus+eng').strip() or 'eng'

        h, w = bgr.shape[:2]
        scale = min(1.0, max_edge / max(h, w))
        sample = cv2.resize(bgr, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA) if scale < 1 else bgr.copy()
        scores: dict[str, float] = {}
        diagnostics: dict[str, Any] = {}
        rotations = {
            0: sample,
            90: cv2.rotate(sample, cv2.ROTATE_90_CLOCKWISE),
            180: cv2.rotate(sample, cv2.ROTATE_180),
            270: cv2.rotate(sample, cv2.ROTATE_90_COUNTERCLOCKWISE),
        }
        for angle, candidate in rotations.items():
            gray = cv2.cvtColor(candidate, cv2.COLOR_BGR2GRAY)
            try:
                data = pytesseract.image_to_data(
                    Image.fromarray(gray), lang=lang, config='--oem 1 --psm 11',
                    output_type=Output.DICT, timeout=timeout
                )
                score = 0.0
                accepted_tokens = 0
                for raw_text, raw_conf in zip(data.get('text', []), data.get('conf', [])):
                    token = str(raw_text or '').strip()
                    try:
                        confidence = float(raw_conf)
                    except (TypeError, ValueError):
                        continue
                    if confidence < 25 or not any(char.isalnum() for char in token):
                        continue
                    score += (confidence / 100.0) ** 1.5 * min(len(token), 8)
                    accepted_tokens += 1
                scores[str(angle)] = round(score, 2)
                diagnostics[str(angle)] = {'tokens': accepted_tokens, 'status': 'ok'}
            except Exception as error:
                scores[str(angle)] = 0.0
                diagnostics[str(angle)] = {'tokens': 0, 'status': type(error).__name__}

        ranked = sorted(((score, int(angle)) for angle, score in scores.items()), reverse=True)
        if not ranked:
            return {'accepted': False, 'rotation_degrees': None, 'scores': scores, 'candidates': diagnostics, 'reason': 'no_candidates'}
        best_score, best_angle = ranked[0]
        second_score = ranked[1][0] if len(ranked) > 1 else 0.0
        required_gap = max(min_gap, best_score * min_margin)
        accepted = best_score >= min_score and (best_score - second_score) >= required_gap
        # OCR token counts can be misleading on engineering drawings: dimensions,
        # callout numbers and mirrored-looking glyphs often make an upside-down
        # (180-degree) pass score slightly higher than the already upright page.
        # Require stronger relative evidence before flipping a page by 180 degrees.
        relative_margin = (best_score - second_score) / max(best_score, 1.0)
        min_180_margin = max(0.0, min(0.95, float(os.getenv('OSD_FALLBACK_180_MIN_MARGIN', '0.35'))))
        if accepted and best_angle == 180 and relative_margin < min_180_margin:
            accepted = False
            reason = 'ambiguous_180_requires_stronger_ocr_margin'
        else:
            reason = 'clear_ocr_margin' if accepted else 'ambiguous_ocr_scores'
        return {
            'accepted': bool(accepted),
            'rotation_degrees': best_angle if accepted else None,
            'scores': scores, 'candidates': diagnostics,
            'winner_score': round(best_score, 2), 'runner_up_score': round(second_score, 2),
            'required_margin': round(required_gap, 2),
            'relative_margin': round(relative_margin, 4),
            'minimum_180_relative_margin': min_180_margin, 'reason': reason,
        }
    except Exception as error:
        return {
            'accepted': False, 'rotation_degrees': None, 'scores': {},
            'candidates': {}, 'reason': f'fallback_unavailable:{type(error).__name__}',
        }


def _estimate_document_skew(bgr: np.ndarray) -> dict[str, Any]:
    """Estimate small page rotation only when horizontal AND vertical evidence agrees."""
    h, w = bgr.shape[:2]
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(cv2.GaussianBlur(gray, (3, 3), 0), 45, 130)
    min_dimension = min(h, w)
    min_length = max(36, int(min_dimension * 0.035))
    threshold = max(24, int(min_dimension * 0.018))
    lines = cv2.HoughLinesP(edges, 1, np.pi / 1800.0, threshold=threshold,
                            minLineLength=min_length, maxLineGap=max(10, int(min_dimension * 0.012)))
    horizontal: list[tuple[float, float]] = []
    vertical: list[tuple[float, float]] = []
    if lines is not None:
        for raw in np.asarray(lines).reshape(-1, 4):
            x1, y1, x2, y2 = map(float, raw)
            dx, dy = x2 - x1, y2 - y1
            length = math.hypot(dx, dy)
            if length < min_length:
                continue
            angle = math.degrees(math.atan2(dy, dx))
            # Express both horizontal and vertical families as a small signed tilt.
            horizontal_offset = ((angle + 45.0) % 90.0) - 45.0
            if abs(horizontal_offset) <= 7.0:
                if abs(angle) <= 35.0 or abs(angle) >= 145.0:
                    horizontal.append((horizontal_offset, length))
                else:
                    vertical.append((horizontal_offset, length))
    def weighted_median(values: list[tuple[float, float]]) -> float:
        ranked = sorted(values, key=lambda item: item[0])
        half = sum(weight for _, weight in ranked) / 2.0
        accumulated = 0.0
        for value, weight in ranked:
            accumulated += weight
            if accumulated >= half:
                return value
        return ranked[-1][0]
    min_total_length = max(150.0, math.hypot(w, h) * 0.10)
    if len(horizontal) < 2 or len(vertical) < 2:
        return {"accepted": False, "angle_degrees": 0.0, "horizontal_lines": len(horizontal),
                "vertical_lines": len(vertical), "reason": "insufficient_two_axis_evidence"}
    h_angle = weighted_median(horizontal)
    v_angle = weighted_median(vertical)
    combined = weighted_median(horizontal + vertical)
    deviations = [abs(value - combined) for value, _ in horizontal + vertical]
    total_length = sum(length for _, length in horizontal + vertical)
    max_angle = max(0.25, min(4.0, float(os.getenv('DESKEW_MAX_ANGLE_DEG', '2.5'))))
    consistent = (abs(h_angle - v_angle) <= 0.85 and
                  float(np.median(deviations)) <= 0.55 and
                  max(deviations, default=0.0) <= 1.35)
    accepted = (consistent and total_length >= min_total_length and
                0.30 <= abs(combined) <= max_angle)
    return {"accepted": bool(accepted), "angle_degrees": round(combined, 3) if accepted else 0.0,
            "horizontal_lines": len(horizontal), "vertical_lines": len(vertical),
            "horizontal_angle": round(h_angle, 3), "vertical_angle": round(v_angle, 3),
            "median_deviation": round(float(np.median(deviations)), 3) if deviations else 0.0,
            "evidence_length_px": round(total_length, 1), "minimum_evidence_length_px": round(min_total_length, 1),
            "reason": "consistent_two_axis_evidence" if accepted else "weak_or_inconsistent_skew_evidence"}


def _rotate_expand(bgr: np.ndarray, angle_degrees: float) -> np.ndarray:
    """Rotate an image without clipping page content; expose a white canvas."""
    h, w = bgr.shape[:2]
    centre = (w / 2.0, h / 2.0)
    matrix = cv2.getRotationMatrix2D(centre, float(angle_degrees), 1.0)
    radians = math.radians(abs(float(angle_degrees)))
    new_w = int(math.ceil(w * math.cos(radians) + h * math.sin(radians)))
    new_h = int(math.ceil(h * math.cos(radians) + w * math.sin(radians)))
    matrix[0, 2] += new_w / 2.0 - centre[0]
    matrix[1, 2] += new_h / 2.0 - centre[1]
    return cv2.warpAffine(bgr, matrix, (new_w, new_h), flags=cv2.INTER_CUBIC,
                          borderMode=cv2.BORDER_CONSTANT, borderValue=(255, 255, 255))


def prepare_document_image(bgr: np.ndarray, rotation_degrees: int | None = None) -> tuple[np.ndarray, dict[str, Any]]:
    """Rectify a photographed page and rotate confidently detected text upright."""
    original_h, original_w = bgr.shape[:2]
    quad = _detect_page_quad(bgr)
    prepared = _warp_page(bgr, quad) if quad is not None else bgr.copy()
    rotation_diagnostics = None
    if rotation_degrees is None:
        rotation_degrees, orientation_confidence, script_confidence = _detect_text_rotation(prepared)
        min_orientation = max(0.0, float(os.getenv('OSD_MIN_ORIENTATION_CONFIDENCE', '8.0')))
        min_script = max(0.0, float(os.getenv('OSD_MIN_SCRIPT_CONFIDENCE', '2.0')))
        osd_trusted = orientation_confidence >= min_orientation and script_confidence >= min_script
        if rotation_degrees:
            orientation_decision = 'auto_applied'
        elif not osd_trusted:
            rotation_diagnostics = _detect_text_rotation_fallback(prepared)
            if rotation_diagnostics and rotation_diagnostics.get('accepted'):
                rotation_degrees = int(rotation_diagnostics.get('rotation_degrees') or 0)
                orientation_decision = 'fallback_ocr_applied' if rotation_degrees else 'fallback_ocr_preserved_upright'
            else:
                orientation_decision = 'preserved_low_confidence'
        else:
            orientation_decision = 'preserved_no_rotation'
    else:
        orientation_confidence = 100.0
        script_confidence = 100.0
        orientation_decision = 'explicit_rotation'
    rotation_degrees = int(rotation_degrees or 0) % 360
    rotate_codes = {90: cv2.ROTATE_90_CLOCKWISE, 180: cv2.ROTATE_180, 270: cv2.ROTATE_90_COUNTERCLOCKWISE}
    if rotation_degrees in rotate_codes:
        prepared = cv2.rotate(prepared, rotate_codes[rotation_degrees])
    skew_diagnostics = _estimate_document_skew(prepared)
    deskew_applied = False
    if skew_diagnostics.get("accepted"):
        prepared = _rotate_expand(prepared, float(skew_diagnostics["angle_degrees"]))
        deskew_applied = True
    return prepared, {
        "original_width": original_w, "original_height": original_h,
        "page_quad_detected": quad is not None,
        "perspective_corrected": quad is not None,
        "rotation_degrees": rotation_degrees,
        "orientation_confidence": round(float(orientation_confidence), 2),
        "script_confidence": round(float(script_confidence), 2),
        "orientation_min_confidence": max(0.0, float(os.getenv('OSD_MIN_ORIENTATION_CONFIDENCE', '8.0'))),
        "script_min_confidence": max(0.0, float(os.getenv('OSD_MIN_SCRIPT_CONFIDENCE', '2.0'))),
        "orientation_decision": orientation_decision,
        "orientation_fallback": rotation_diagnostics,
        "deskew": {**skew_diagnostics, "applied": deskew_applied},
        "prepared_width": int(prepared.shape[1]), "prepared_height": int(prepared.shape[0]),
    }


def normalize_document(bgr: np.ndarray) -> tuple[np.ndarray, dict[str, Any]]:
    """Flatten uneven paper lighting; do not crop or warp content."""
    h, w = bgr.shape[:2]
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    # Background estimate larger than text/pipe widths.
    k = max(31, (min(h, w) // 12) | 1)
    bg = cv2.medianBlur(gray, k)
    norm = cv2.divide(gray, np.maximum(bg, 1), scale=245)
    norm = np.clip(norm, 0, 255).astype(np.uint8)
    # Mild contrast stretch, not hard binarization.
    p1, p99 = np.percentile(norm, [1, 99])
    if p99 > p1 + 10:
        norm = np.clip((norm.astype(np.float32) - p1) * (255.0 / (p99 - p1)), 0, 255).astype(np.uint8)
    return norm, {"background_kernel": int(k), "contrast_p01": float(p1), "contrast_p99": float(p99)}


def make_ink_layers(bgr: np.ndarray, norm_gray: np.ndarray) -> dict[str, Any]:
    """Separate blue, dark and locally-contrasted faint ink without binarizing the source.

    The adaptive layer recovers pale pencil and weak pen marks under uneven
    illumination. A luminance ceiling prevents bright paper texture from being
    promoted solely because it is darker than its local neighbourhood.
    """
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    h, saturation, value = cv2.split(hsv)
    blue = ((h >= 82) & (h <= 155) & (saturation >= 22) & (value <= 252)).astype(np.uint8) * 255
    dark = (norm_gray < 158).astype(np.uint8) * 255

    min_side = min(norm_gray.shape[:2])
    max_odd = min(61, min_side if min_side % 2 else min_side - 1)
    block_size = max(3, min(max_odd, max(15, (min_side // 30) | 1)))
    if block_size % 2 == 0:
        block_size -= 1
    if block_size >= 3:
        adaptive = cv2.adaptiveThreshold(
            norm_gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
            cv2.THRESH_BINARY_INV, block_size,
            max(4, min(12, int(os.getenv("ADAPTIVE_INK_C", "8"))))
        )
        faint = cv2.bitwise_and(adaptive, (norm_gray < 226).astype(np.uint8) * 255)
        faint = cv2.bitwise_and(faint, cv2.bitwise_not(dark))
        faint = cv2.bitwise_and(faint, cv2.bitwise_not(blue))
    else:
        faint = np.zeros_like(norm_gray)

    combined = cv2.bitwise_or(cv2.bitwise_or(blue, dark), faint)
    # Remove isolated sensor speckles while retaining one- and two-pixel strokes.
    count, labels, stats, _ = cv2.connectedComponentsWithStats(combined, 8)
    filtered = np.zeros_like(combined)
    min_area = 2 if combined.size < 2_000_000 else 3
    for component in range(1, count):
        if stats[component, cv2.CC_STAT_AREA] >= min_area:
            filtered[labels == component] = 255
    return {
        "blue": cv2.bitwise_and(blue, filtered),
        "dark": cv2.bitwise_and(dark, filtered),
        "faint": cv2.bitwise_and(faint, filtered),
        "combined": filtered,
        "adaptive_block_size": block_size,
    }


def make_ink_mask(bgr: np.ndarray, norm_gray: np.ndarray) -> np.ndarray:
    return make_ink_layers(bgr, norm_gray)["combined"]


def _annotate_edge_ink_color(edges: list[dict[str, Any]], blue_mask: np.ndarray,
                             dark_mask: np.ndarray) -> dict[str, int]:
    """Attach measured pen-colour evidence without changing line inclusion.

    Blue and dark ink are evidence only: colour is not used to decide whether
    a stroke is an original pipe or a later correction.
    """
    if blue_mask.shape != dark_mask.shape:
        return {"classifiedBlue": 0, "classifiedDark": 0, "classifiedMixed": 0, "unknown": len(edges)}
    blue = cv2.dilate(blue_mask, np.ones((3, 3), np.uint8), iterations=1) > 0
    dark_only_mask = cv2.bitwise_and(dark_mask, cv2.bitwise_not(blue_mask))
    dark = cv2.dilate(dark_only_mask, np.ones((3, 3), np.uint8), iterations=1) > 0
    height, width = blue.shape[:2]
    counts = {"classifiedBlue": 0, "classifiedDark": 0, "classifiedMixed": 0, "unknown": 0}
    for edge in edges:
        samples: list[tuple[int, int]] = []
        geometry = edge.get("geometry") or []
        for start, end in zip(geometry, geometry[1:]):
            try:
                ax, ay, bx, by = float(start[0]), float(start[1]), float(end[0]), float(end[1])
            except (TypeError, ValueError, IndexError):
                continue
            length = math.hypot(bx - ax, by - ay)
            n = max(2, int(length / 3.0) + 1)
            for t in np.linspace(0.0, 1.0, n):
                x = min(width - 1, max(0, int(round(ax + (bx - ax) * t))))
                y = min(height - 1, max(0, int(round(ay + (by - ay) * t))))
                samples.append((x, y))
        if not samples:
            edge["inkColor"] = "unknown"
            edge["inkColorConfidence"] = 0.0
            edge["inkColorEvidence"] = {"blueCoverage": 0.0, "darkCoverage": 0.0, "samples": 0}
            counts["unknown"] += 1
            continue
        blue_coverage = sum(bool(blue[y, x]) for x, y in samples) / len(samples)
        dark_coverage = sum(bool(dark[y, x]) for x, y in samples) / len(samples)
        if blue_coverage >= 0.40 and blue_coverage >= dark_coverage * 1.25:
            color = "blue"
        elif dark_coverage >= 0.40 and dark_coverage >= blue_coverage * 1.25:
            color = "dark"
        elif min(blue_coverage, dark_coverage) >= 0.20:
            color = "mixed"
        else:
            color = "unknown"
        confidence = abs(blue_coverage - dark_coverage) / max(blue_coverage, dark_coverage, 0.01)
        edge["inkColor"] = color
        edge["inkColorConfidence"] = round(confidence if color in {"blue", "dark"} else 0.0, 3)
        edge["inkColorEvidence"] = {"blueCoverage": round(blue_coverage, 3),
                                    "darkCoverage": round(dark_coverage, 3),
                                    "samples": len(samples)}
        counts[{"blue": "classifiedBlue", "dark": "classifiedDark", "mixed": "classifiedMixed"}.get(color, "unknown")] += 1
    return counts

def _parse_json_object(content: str) -> dict[str, Any]:
    """Parse a JSON object even when a vision model surrounds it with prose."""
    text = re.sub(r'<think>.*?</think>', '', str(content or ''), flags=re.S).strip()
    try:
        value = json.loads(text)
        if isinstance(value, dict):
            return value
    except Exception:
        pass
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char != '{':
            continue
        try:
            value, _ = decoder.raw_decode(text[index:])
            if isinstance(value, dict):
                return value
        except Exception:
            continue
    raise ValueError('Модель не вернула JSON-объект с annotations.')


OCR_RESPONSE_SCHEMA: dict[str, Any] = {
    'type': 'object',
    'properties': {
        'annotations': {
            'type': 'array', 'maxItems': 64,
            'items': {
                'type': 'object',
                'properties': {
                    'text': {'type': 'string'},
                    # Compact [x1, y1, x2, y2] form cuts response tokens;
                    # the OCR parser maps it back to the same source-pixel box.
                    'bbox': {
                        'type': 'array', 'minItems': 4, 'maxItems': 4,
                        'items': {'type': 'number'},
                    },
                    'confidence': {'type': 'number'},
                },
                'required': ['text', 'bbox'],
            },
        },
    },
    'required': ['annotations'],
}


OCR_BLOCK_RESPONSE_SCHEMA: dict[str, Any] = {
    'type': 'object',
    'properties': {
        'annotations': {
            'type': 'array', 'maxItems': 32,
            'items': {
                'type': 'object',
                'properties': {
                    'text': {'type': 'string'},
                    # Compact [x1, y1, x2, y2] form cuts response tokens;
                    # the OCR parser maps it back to the same source-pixel box.
                    'bbox': {
                        'type': 'array', 'minItems': 4, 'maxItems': 4,
                        'items': {'type': 'number'},
                    },
                    'confidence': {'type': 'number'},
                },
                'required': ['text', 'bbox'],
            },
        },
    },
    'required': ['annotations'],
}


OCR_ROW_RESPONSE_SCHEMA: dict[str, Any] = {
    'type': 'object',
    'properties': {
        'text': {'type': 'string'},
        'confidence': {'type': 'number'},
        'cells': {
            'type': 'array', 'maxItems': 16,
            'items': {
                'type': 'object',
                'properties': {
                    'text': {'type': 'string'},
                    'bbox': {'type': 'array', 'minItems': 4, 'maxItems': 4,
                             'items': {'type': 'number'}},
                    'confidence': {'type': 'number'},
                },
                'required': ['text', 'bbox'],
            },
        },
    },
    'required': ['text', 'confidence'],
}

OCR_LIST_ROW_RESPONSE_SCHEMA = {
    'type': 'object',
    'properties': {
        'position': {'type': ['string', 'null']},
        'designation': {'type': ['string', 'null']},
        'code': {'type': ['string', 'null']},
        'confidence': {'type': 'number'},
    },
    'required': ['position', 'designation', 'code', 'confidence'],
}


def _clean_numbered_ocr_fields(parsed: dict[str, Any]) -> dict[str, str]:
    position = str(parsed.get('position') or '').strip()
    designation = ' '.join(str(parsed.get('designation') or '').split())
    code = str(parsed.get('code') or '').strip()
    if re.fullmatch(r'[①-⑳]', position):
        position = str(ord(position) - ord('①') + 1)
    if code.startswith('(') and code.endswith(')'):
        code = code[1:-1].strip()
    return {
        'position': position if re.fullmatch(r'[0-9]{1,2}', position) else '?',
        'designation': designation if re.search(r'[А-Яа-яЁёA-Za-zΔ]', designation) else '?',
        'code': code if re.fullmatch(r'[0-9?]{3,6}', code) else '?',
    }


def _shared_ocr_code(first: str, second: str) -> str:
    """Retain only digits two complete readings have in common."""
    if len(first) != len(second) or not re.fullmatch(r'[0-9]{3,6}', second):
        return '?'
    return ''.join(a if a == b else '?' for a, b in zip(first, second))


def _format_numbered_ocr_row(parsed: dict[str, Any]) -> str:
    fields = _clean_numbered_ocr_fields(parsed)
    position, designation, code = fields['position'], fields['designation'], fields['code']
    if position == designation == code == '?':
        return '?'
    return f'{position}) {designation} ({code})'


OCR_ROWS_RESPONSE_SCHEMA: dict[str, Any] = {
    'type': 'object',
    'properties': {
        'rows': {
            'type': 'array', 'minItems': 2, 'maxItems': 2,
            'items': {
                'type': 'object',
                'properties': {
                    'text': {'type': 'string'},
                    'confidence': {'type': 'number'},
                    # Optional cell boxes are used for compact handwritten
                    # tables. Coordinates refer to the exact image sent for
                    # the paired-row request, not to the original page.
                    'cells': {
                        'type': 'array', 'maxItems': 16,
                        'items': {
                            'type': 'object',
                            'properties': {
                                'text': {'type': 'string'},
                                'bbox': {
                                    'type': 'array', 'minItems': 4, 'maxItems': 4,
                                    'items': {'type': 'number'},
                                },
                                'confidence': {'type': 'number'},
                            },
                            'required': ['text', 'bbox'],
                        },
                    },
                },
                'required': ['text', 'confidence'],
            },
        },
    },
    'required': ['rows'],
}


def _detect_handwritten_row_bands(image: Image.Image, block: dict[str, Any]) -> list[dict[str, int]]:
    """Locate individual handwritten rows using the numbered left margin.

    A vertical ink projection in the narrow left column finds the circled item
    markers without requiring a separate OCR result. We use non-maximum
    suppression to estimate how many rows exist, then fit a regular row pitch
    to those ink peaks. This is more stable than asking a 4B model to read a
    dense ten-row note as one image.
    """
    try:
        x, y = int(block['x']), int(block['y'])
        width, height = int(block['w']), int(block['h'])
        if width < 90 or height < 65:
            return []
        crop = image.crop((max(0, x), max(0, y), min(image.width, x + width), min(image.height, y + height))).convert('RGB')
        rgb = np.asarray(crop)
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
        hue, sat, val = cv2.split(hsv)
        ink = (((hue >= 82) & (hue <= 155) & (sat >= 18) & (val <= 252)) | (gray < 145)).astype(np.uint8)
        strip_width = max(18, min(42, int(round(width * 0.12))))
        projection = ink[:, :strip_width].sum(axis=1).astype(np.float32)
        smooth_width = max(5, int(round(height * 0.045)) | 1)
        smooth = np.convolve(projection, np.ones(smooth_width, dtype=np.float32) / smooth_width, mode='same')
        if float(smooth.max(initial=0.0)) < 1.8:
            return []

        # Find distinct ink bands in the number column, suppressing multiple
        # peaks from one hand-drawn circle. Keep 5..18 rows; other note layouts
        # use the whole-block OCR fallback.
        local_peaks: list[tuple[float, int]] = []
        for yy in range(1, height - 1):
            if smooth[yy] >= smooth[yy - 1] and smooth[yy] >= smooth[yy + 1] and smooth[yy] >= 2.0:
                local_peaks.append((float(smooth[yy]), yy))
        min_spacing = max(9, int(round(height * 0.055)))
        selected_peaks: list[tuple[float, int]] = []
        for score, yy in sorted(local_peaks, reverse=True):
            if all(abs(yy - old_y) >= min_spacing for _old_score, old_y in selected_peaks):
                selected_peaks.append((score, yy))
        selected_peaks.sort(key=lambda item: item[1])
        if not 3 <= len(selected_peaks) <= 18:
            return []

        # The source-ink block detector estimates the number of actual text
        # rows after joining glyphs. Trust that count when available: a ruled
        # table can create extra local peaks that are not text rows.
        row_hint = int(block.get('row_peaks', 0) or 0)
        row_count = row_hint if 3 <= row_hint <= 18 else len(selected_peaks)
        if row_count > len(selected_peaks):
            row_count = len(selected_peaks)
        hinted_rows = 3 <= row_hint <= 18
        target_pitch = (height * 0.90 / float(max(1, row_count - 1))) if hinted_rows else height / float(row_count + 1)
        best = None
        min_pitch = max(8.5, target_pitch * 0.76)
        max_pitch = min(64.0, target_pitch * 1.24)
        for pitch in np.linspace(min_pitch, max_pitch, 85):
            if hinted_rows:
                start_min = max(1.0, pitch * 0.04)
                start_max = min(pitch * 0.50, height - pitch * (row_count - 1))
            else:
                start_min = max(1.0, pitch * 0.32)
                start_max = min(pitch * 1.55, height / max(1, row_count))
            if start_max < start_min:
                continue
            for row_start in np.linspace(start_min, start_max, 55):
                centers = [row_start + i * pitch for i in range(row_count)]
                if centers[-1] >= height - 1.0:
                    continue
                score = 0.0
                for center in centers:
                    cy = int(round(center))
                    lo, hi = max(0, cy - 2), min(height, cy + 3)
                    score += float(np.max(smooth[lo:hi])) if hi > lo else 0.0
                score -= abs(float(pitch) - target_pitch) * row_count * 0.10
                if best is None or score > best[0]:
                    best = (score, float(pitch), float(row_start), centers)
        if best is None:
            return []
        _score, pitch, _start, centers = best
        peak_floor = max(1.6, float(np.percentile(smooth, 72)) * 0.26)
        if sum(float(np.max(smooth[max(0, int(c)-2):min(height, int(c)+3)])) >= peak_floor for c in centers) < max(2, int(math.ceil(row_count * 0.60))):
            return []

        # Cut at ink valleys close to the midpoint. A shared boundary keeps
        # neighboring crops from including the same handwritten characters.
        body_ink = ink[:, strip_width:].sum(axis=1)
        if body_ink.max(initial=0) == 0:
            body_ink = projection
        boundaries = [max(0, int(math.floor(centers[0] - pitch / 2)))]
        for upper, lower in zip(centers, centers[1:]):
            middle = (upper + lower) / 2
            radius = (lower - upper) * 0.18
            choices = range(max(1, math.ceil(middle - radius)),
                            min(height - 1, math.floor(middle + radius)) + 1)
            cut = min(choices, key=lambda yy: (int(body_ink[yy]), abs(yy - middle)),
                      default=round(middle))
            boundaries.append(cut)
        boundaries.append(min(height, int(math.ceil(centers[-1] + pitch / 2))))

        rows = []
        for index, center in enumerate(centers):
            top, bottom = boundaries[index:index + 2]
            strip = ink[top:bottom, :strip_width]
            body = ink[top:bottom, strip_width:]
            if not strip.any() or not body.any():
                continue
            if bottom - top < 9:
                continue
            rows.append({'x': x, 'y': y + top, 'w': width, 'h': bottom - top,
                         'row': len(rows) + 1, 'center_y': round(y + center, 1),
                         'pitch': round(pitch, 1), 'ink_peak': round(float(np.max(smooth[max(0, int(center)-2):min(height, int(center)+3)])), 2)})
        return rows if len(rows) >= 3 else []
    except Exception:
        return []


def _run_numbered_row_ocr(image: Image.Image, block: dict[str, Any], rows: list[dict[str, int]], *,
                          url: str, model: str, timeout: float, max_edge: int,
                          max_tokens: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Read dense lists one row at a time and smaller tables in pairs.

    A pair crop keeps the same horizontal context and, after Ollama's max-edge
    resize, approximately the same pixel height per row as a single-row crop.
    Rows that are absent, malformed, or below the normal confidence threshold
    are re-read individually. Thus batching removes repeated prompt prefill for
    clear rows without silently accepting weaker readings.
    """
    results: list[dict[str, Any]] = []
    row_diags: list[dict[str, Any]] = []
    batch_diags: list[dict[str, Any]] = []
    dense_list = len(rows) >= 8
    default_batch_size = '1' if dense_list else '2'
    batch_size = max(1, min(2, int(os.getenv('QWEN_OCR_ROW_BATCH_SIZE', default_batch_size))))
    batches = [rows[index:index + batch_size] for index in range(0, len(rows), batch_size)]
    _progress('OCR', f'Handwritten rows: {len(rows)} detected; batches={len(batches)}')

    def row_box(row: dict[str, Any]) -> tuple[int, int, int, int]:
        left = max(0, int(row['x']) - 2)
        top = max(0, int(row['y']))
        right = min(image.width, int(row['x'] + row['w']) + 4)
        bottom = min(image.height, int(row['y'] + row['h']))
        return left, top, right, bottom

    def written_item_number(value: dict[str, Any]) -> int | None:
        # Parse only an explicit item marker or
        # a numeral followed by text so ordinary numbers stay table values.
        text = str(value.get('text') or '').strip()
        circled = re.match(r'^[①-⑳]', text)
        if circled:
            return ord(circled[0]) - ord('①') + 1
        match = re.match(r'^[(]?([0-9]{1,2})\s*(?:[).:]|\s+(?=[А-Яа-яЁёA-Za-z]))', text)
        return int(match[1]) if match else None

    def normalize(value: Any) -> tuple[str, float, bool]:
        text = re.sub(r'\s+', ' ', str(value.get('text', '') if isinstance(value, dict) else '')).strip() or '?'
        try:
            confidence = float(value.get('confidence', 0) or 0) if isinstance(value, dict) else 0.0
        except (TypeError, ValueError):
            confidence = 0.0
        if 0 <= confidence <= 1:
            confidence *= 100.0
        confidence = max(0.0, min(100.0, confidence))
        alnum = bool(re.search(r'[A-Za-zА-Яа-я0-9ØøΦφДдУу]', text))
        return text, confidence, bool(confidence >= 58 and alnum and '?' not in text)

    def make_result(row: dict[str, Any], box: tuple[int, int, int, int],
                    parsed_row: Any, *, diag: dict[str, Any], fallback: bool = False) -> dict[str, Any]:
        left, top, right, bottom = box
        text, confidence, verified = normalize(parsed_row)
        diag.update({'text_preview': text[:100], 'confidence': round(confidence, 1),
                     'accepted': bool(text != '?' and bool(re.search(r'[A-Za-zА-Яа-я0-9ØøΦφДдУу]', text))),
                     'verified': verified, 'fallback_single_row': fallback})
        return {
            'id': f'QBR{row["row"]}', 'text': text,
            'confidence': round(confidence, 1),
            'bbox': {'x': left, 'y': top, 'w': right-left, 'h': bottom-top},
            'verified': verified, 'include': verified,
            'geometry_exclude': True, 'source': 'qwen3-vl-block',
            'block_line': True, 'row_index': row['row'],
        }

    def make_cell_results(row: dict[str, Any], cells: Any, *,
                          crop_origin: tuple[int, int], coordinate_scale: float,
                          sent_size: tuple[int, int], row_source_box: tuple[int, int, int, int],
                          row_confidence: float) -> list[dict[str, Any]]:
        if not isinstance(cells, list) or len(cells) < 2 or coordinate_scale <= 0:
            return []
        crop_left, crop_top = crop_origin
        sent_width, sent_height = sent_size
        row_left, row_top, row_right, row_bottom = row_source_box
        output: list[dict[str, Any]] = []
        for cell_index, cell in enumerate(cells[:16], 1):
            if not isinstance(cell, dict):
                continue
            text = re.sub(r'\s+', ' ', str(cell.get('text') or '')).strip()
            raw_box = cell.get('bbox') or cell.get('box')
            if not text or not isinstance(raw_box, (list, tuple)) or len(raw_box) != 4:
                continue
            try:
                x1, y1, x2, y2 = (float(value) for value in raw_box)
                confidence = float(cell.get('confidence', row_confidence) or 0)
            except (TypeError, ValueError):
                continue
            if 0 <= confidence <= 1:
                confidence *= 100.0
            if not all(math.isfinite(value) for value in (x1, y1, x2, y2, confidence)):
                continue
            # Reject malformed boxes instead of allowing them to drift to a
            # different part of the sheet during crop/resize coordinate mapping.
            if (x2 <= x1 or y2 <= y1 or x1 < -2 or y1 < -2
                    or x2 > sent_width + 2 or y2 > sent_height + 2):
                continue
            gx1 = crop_left + max(0.0, x1) / coordinate_scale
            gy1 = crop_top + max(0.0, y1) / coordinate_scale
            gx2 = crop_left + min(float(sent_width), x2) / coordinate_scale
            gy2 = crop_top + min(float(sent_height), y2) / coordinate_scale
            # A cell must belong to this row. This catches tile-relative or
            # normalized boxes that were accidentally reported in another space.
            if gy2 < row_top - 8 or gy1 > row_bottom + 8:
                continue
            gx1 = max(float(row_left), gx1)
            gy1 = max(float(row_top), gy1)
            gx2 = min(float(row_right), gx2)
            gy2 = min(float(row_bottom), gy2)
            bw, bh = gx2 - gx1, gy2 - gy1
            if bw < 2 or bh < 3:
                continue
            has_alnum = bool(re.search(r'[A-Za-zА-Яа-я0-9ØøΦφДдУу]', text))
            if not has_alnum:
                continue
            verified = confidence >= 58 and text != '?'
            output.append({
                'id': f'QBR{row["row"]}C{cell_index}', 'text': text,
                'confidence': round(max(0.0, min(100.0, confidence)), 1),
                'bbox': {'x': round(gx1, 2), 'y': round(gy1, 2),
                         'w': round(bw, 2), 'h': round(bh, 2)},
                'verified': verified, 'include': verified,
                'geometry_exclude': True, 'source': 'qwen3-vl-block',
                'block_line': True, 'row_index': row['row'],
                'table_cell': True,
                'bbox_coordinate_space': 'original-image-pixels',
                'bbox_source': 'paired-row-crop-cell',
                'source_crop_xyxy': [int(crop_left), int(crop_top),
                                     int(crop_left + round(sent_width / coordinate_scale)),
                                     int(crop_top + round(sent_height / coordinate_scale))],
                'source_row_bbox': {'x': int(row_left), 'y': int(row_top),
                                    'w': int(row_right - row_left), 'h': int(row_bottom - row_top)},
            })
        return output

    def single_row_read(row: dict[str, Any], *, batch_index: int, reason: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        box = row_box(row)
        left, top, right, bottom = box
        crop = image.crop((left, top, right, bottom)).convert('RGB')
        color_crop = crop
        if dense_list:
            # The red channel separates blue handwriting from the light paper.
            # Keep the crop geometry intact for back-projecting any cell boxes.
            crop = ImageOps.autocontrast(crop.getchannel('R'), cutoff=1).convert('RGB')
        scale = min(4.0, max(2.5, 84.0 / max(1.0, crop.height)))
        crop = crop.resize((max(1, int(round(crop.width * scale))),
                            max(1, int(round(crop.height * scale)))), Image.Resampling.LANCZOS)
        diag: dict[str, Any] = {'row': row['row'], 'center_y': row['center_y'],
                                'bbox': {'x': left, 'y': top, 'w': right-left, 'h': bottom-top},
                                'input_size': list(crop.size), 'batch_index': batch_index,
                                'request_mode': 'single_fallback', 'fallback_reason': reason}
        _progress('OCR', f'Handwritten row {row["row"]} individual retry started ({reason})')
        prompt = (
            'Это ОДНА строка рукописного нумерованного списка на инженерной схеме. '
            'Выполни точное OCR только этой строки. Прочитай слева направо. '
            'Сохрани номер слева, все кириллические и латинские буквы, цифры, знаки +, '
            'скобки и код в конце без исправления и перевода. Не описывай графику. '
            'Считывай номер и код с изображения независимо. Не вычисляй пропущенный номер по порядку. '
            'Не подставляй тип арматуры или цифры кода по контексту. При частичной нечитаемости используй [?] только '
            'вместо нечитабельного фрагмента; если строка совсем не читается, text="?". '
            'Если строка — компактная таблица с раздельными колонками, добавь cells: '
            'каждый элемент отдельно с tight bbox [x1,y1,x2,y2] в пикселях именно этого '
            'отправленного изображения; не используй нормированные координаты 0..1000. '
            'Для обычной текстовой строки cells не добавляй. '
            'Верни один JSON-объект с полями text и confidence, а для числовой таблицы также cells. '
            'confidence — число 0..100, не завышай уверенность.'
        )
        schema = OCR_ROW_RESPONSE_SCHEMA
        if dense_list:
            schema = OCR_LIST_ROW_RESPONSE_SCHEMA
            prompt = (
                'На фото одна строка рукописной ведомости. Перепиши видимые символы буквально. '
                'position — номер в кружке слева. designation — обозначение между номером и последней группой в скобках. '
                'code — цифры последней группы, без скобок, с ведущими нулями. '
                'Неразборчивую цифру замени на ?. Для целиком неразборчивого поля верни null. '
                'Не выводи номер из порядка строк и не дополняй сокращения. '
                'Ответ только JSON: position, designation, code, confidence (0–100).'
            )
        try:
            row_timeout = max(8.0, min(25.0, float(timeout) / max(1, len(rows))))
            parsed, resize_scale, sent_size = _qwen_call(
                crop, prompt, url=url, model=model, timeout=row_timeout,
                max_edge=max_edge, num_predict=max(128, min(320, int(max_tokens))),
                diagnostics=diag, format_schema=schema
            )
            if dense_list and any(key in parsed for key in ('position', 'designation', 'code')):
                fields = _clean_numbered_ocr_fields(parsed)
                if _analysis_has_qwen_budget(row_timeout, 0, 90):
                    retry_diag: dict[str, Any] = {}
                    diag['color_retry'] = retry_diag
                    try:
                        reread, _, _ = _qwen_call(
                            color_crop.resize(crop.size, Image.Resampling.LANCZOS),
                            prompt + ' Перепроверь только видимые буквы и цифры. ',
                            url=url, model=model, timeout=row_timeout,
                            max_edge=max_edge, num_predict=max(128, min(320, int(max_tokens))),
                            diagnostics=retry_diag, format_schema=schema,
                        )
                        first_text, _, first_confident = normalize({**parsed, 'text': _format_numbered_ocr_row(fields)})
                        second_text, _, second_confident = normalize({**reread, 'text': _format_numbered_ocr_row(reread)})
                        diag['agreed'] = first_confident and second_confident and first_text == second_text
                        reread_fields = _clean_numbered_ocr_fields(reread)
                        for key, value in fields.copy().items():
                            candidate = reread_fields[key]
                            current = str(value or '').strip()
                            replacement = str(candidate or '').strip()
                            if not current or current in ('?', '[?]'):
                                fields[key] = candidate
                            elif key == 'code' and '?' in current and len(current) == len(replacement) and replacement.isascii() and replacement.isdigit():
                                if all(a == '?' or a == b for a, b in zip(current, replacement)):
                                    fields[key] = candidate
                            elif key == 'code' and first_confident and second_confident and current != replacement:
                                fields[key] = _shared_ocr_code(current, replacement)
                    except Exception as error:
                        retry_diag['error'] = str(error)[:180]
                if _analysis_has_qwen_budget(row_timeout, 0, 120):
                    code_diag: dict[str, Any] = {}
                    diag['code_crop'] = code_diag
                    try:
                        suffix = color_crop.crop((int(color_crop.width * 0.30), 0, color_crop.width, color_crop.height))
                        zoom = max(2, min(4, math.ceil(110 / suffix.height)))
                        suffix = suffix.resize((suffix.width * zoom, suffix.height * zoom), Image.Resampling.LANCZOS)
                        code_read, _, _ = _qwen_call(
                            suffix,
                            'Прочитай только последний код в круглых скобках справа. '
                            'Передай цифры с ведущими нулями. Если цифра не читается, поставь ?. '
                            'Если кода на изображении нет, верни null. Ответ JSON: code и confidence (0–100).',
                            url=url, model=model, timeout=row_timeout, max_edge=max_edge, num_predict=96,
                            diagnostics=code_diag, format_schema={
                                'type': 'object',
                                'properties': {
                                    'code': {'type': ['string', 'null']},
                                    'confidence': {'type': 'number'},
                                },
                                'required': ['code', 'confidence'],
                            },
                        )
                        closeup = _clean_numbered_ocr_fields(code_read)['code']
                        _, closeup_confidence, _ = normalize(code_read)
                        if closeup_confidence >= 70 and re.fullmatch(r'[0-9]{3,6}', closeup):
                            current_code = fields['code']
                            if current_code == '?' or (len(current_code) == len(closeup) and
                                    all(a == '?' or a == b for a, b in zip(current_code, closeup))):
                                fields['code'] = closeup
                            elif current_code != closeup:
                                fields['code'] = _shared_ocr_code(current_code, closeup)
                                diag['agreed'] = False
                    except Exception as error:
                        code_diag['error'] = str(error)[:180]
                diag['fields'] = fields
                parsed = {**parsed, 'text': _format_numbered_ocr_row(fields)}
            diag['sent_size'] = list(sent_size)
            _row_text, row_confidence, row_verified = normalize(parsed)
            cell_results = make_cell_results(
                row, parsed.get('cells') if isinstance(parsed, dict) else None,
                crop_origin=(left, top), coordinate_scale=scale * resize_scale,
                sent_size=sent_size, row_source_box=box, row_confidence=row_confidence
            ) if row_verified and row_confidence >= 70.0 else []
            if len(cell_results) >= 2:
                diag.update({'table_cells': len(cell_results), 'cell_boxes_used': True,
                             'bbox_coordinate_space': 'original-image-pixels',
                             'crop_origin': [left, top],
                             'crop_coordinate_scale': round(float(scale * resize_scale), 6),
                             'sent_size': list(sent_size)})
                result = cell_results
            else:
                result = [make_result(row, box, parsed, diag=diag, fallback=True)]
                if 'fields' in diag:
                    result[0]['ocr_fields'] = diag['fields']
                    result[0]['ocr_agreed'] = bool(diag.get('agreed'))
        except Exception as error:
            diag['error'] = (str(error).strip() or error.__class__.__name__)[:180]
            diag['confidence'] = 0.0
            diag['accepted'] = False
            diag['verified'] = False
            diag['fallback_single_row'] = True
            result = [{
                'id': f'QBR{row["row"]}', 'text': '?', 'confidence': 0.0,
                'bbox': {'x': left, 'y': top, 'w': right-left, 'h': bottom-top},
                'verified': False, 'include': False, 'geometry_exclude': True,
                'source': 'qwen3-vl-block', 'block_line': True, 'row_index': row['row'],
            }]
        accepted = bool(result) and all(item.get('verified') for item in result)
        state = 'accepted' if accepted else ('failed' if diag.get('error') else 'review')
        _progress('OCR', f'Handwritten row {row["row"]} individual retry completed ({state})')
        return result, diag

    for batch_index, batch in enumerate(batches, 1):
        first_box, last_box = row_box(batch[0]), row_box(batch[-1])
        left = min(item[0] for item in (first_box, last_box))
        top = first_box[1]
        right = max(item[2] for item in (first_box, last_box))
        bottom = last_box[3]
        batch_diag: dict[str, Any] = {
            'batch': batch_index, 'rows': [int(row['row']) for row in batch],
            'bbox': {'x': left, 'y': top, 'w': right-left, 'h': bottom-top},
        }
        batch_diags.append(batch_diag)
        _progress('OCR', f'Handwritten batch {batch_index}/{len(batches)} started; rows {batch[0]["row"]}-{batch[-1]["row"]}')

        parsed_rows: list[Any] | None = None
        if len(batch) == 2:
            crop = image.crop((left, top, right, bottom)).convert('RGB')
            # Scale by the number of rows, preserving roughly the same target
            # height for each row as the former one-request-per-row approach.
            target_height = 84.0 * len(batch)
            scale = min(4.0, max(2.5, target_height / max(1.0, crop.height)))
            crop = crop.resize((max(1, int(round(crop.width * scale))),
                                max(1, int(round(crop.height * scale)))), Image.Resampling.LANCZOS)
            prompt = (
                'На изображении ровно ДВЕ соседние строки одного рукописного нумерованного '
                'списка инженерной схемы. Прочитай ОБЕ строки полностью, отдельно, сверху вниз. '
                'Для каждой сохрани номер слева, кириллические и латинские буквы, цифры, знаки +, '
                'скобки и коды в конце буквально, без исправлений и перевода. Не описывай графику, '
                'не пропускай короткие цифры и не объединяй строки. Если фрагмент неразборчив, '
                'поставь [?] только на его месте; не додумывай текст. Если строка является '
                'короткой таблицей с раздельными колонками (например, номер строки и несколько чисел), '
                'добавь для неё cells: каждый номер/элемент отдельным объектом с tight bbox именно '
                'в отправленном изображении пары строк: [x1,y1,x2,y2], начало координат слева сверху. '
                'Не добавляй cells для обычного предложения или списка без колонок. Поле text всей строки '
                'всё равно обязательно оставь как резервную расшифровку. Верни ровно два объекта '
                'в массиве rows в том же порядке сверху вниз. Каждый объект содержит text и confidence. '
                'Переписывай только видимые символы с соответствующей строки изображения. '
                'confidence — число 0..100, не завышай уверенность. Только JSON.'
            )
            batch_diag.update({'input_size': list(crop.size), 'request_mode': 'paired_rows', 'crop_upscale': round(float(scale), 6)})
            try:
                batch_timeout = max(12.0, min(35.0, float(timeout) / max(1, len(batches))))
                parsed, batch_resize_scale, sent_size = _qwen_call(
                    crop, prompt, url=url, model=model, timeout=batch_timeout,
                    max_edge=max_edge, num_predict=max(256, min(440, int(max_tokens))),
                    diagnostics=batch_diag, format_schema=OCR_ROWS_RESPONSE_SCHEMA
                )
                batch_diag['sent_size'] = list(sent_size)
                batch_coordinate_scale = scale * batch_resize_scale
                value = parsed.get('rows') if isinstance(parsed, dict) else None
                if isinstance(value, list) and len(value) == len(batch) and all(isinstance(item, dict) for item in value):
                    first_number, second_number = (written_item_number(item) for item in value)
                    if first_number is not None and second_number is not None and first_number >= second_number:
                        batch_diag['fallback_reason'] = 'paired_item_numbers_conflict'
                    else:
                        parsed_rows = value
                else:
                    batch_diag['fallback_reason'] = 'paired_response_incomplete'
            except Exception as error:
                batch_diag['error'] = (str(error).strip() or error.__class__.__name__)[:180]
                batch_diag['fallback_reason'] = 'paired_request_failed'
        else:
            batch_diag['request_mode'] = 'single_row'
            batch_diag['fallback_reason'] = 'isolated_dense_list_row' if dense_list else 'odd_final_row'

        for index, row in enumerate(batch):
            box = row_box(row)
            if parsed_rows is not None:
                row_diag = {
                    'row': row['row'], 'center_y': row['center_y'],
                    'bbox': {'x': box[0], 'y': box[1], 'w': box[2]-box[0], 'h': box[3]-box[1]},
                    'batch_index': batch_index, 'batch_size': len(batch),
                    'request_mode': 'paired_rows', 'batch_ollama_total_ms': batch_diag.get('ollama_total_ms'),
                    'batch_eval_count': batch_diag.get('eval_count'),
                }
                parsed_row = parsed_rows[index]
                _text, _confidence, verified = normalize(parsed_row)
                # A compact table needs cell-level positions. Keep these as
                # separate OCR entities so 1/2/3/4 remain over their source
                # columns instead of being printed as one centred sentence.
                if verified and _confidence >= 70.0 and isinstance(parsed_row, dict) and parsed_row.get('cells'):
                    cell_results = make_cell_results(
                        row, parsed_row.get('cells'), crop_origin=(left, top),
                        coordinate_scale=batch_coordinate_scale, sent_size=sent_size,
                        row_source_box=box, row_confidence=_confidence
                    )
                    if len(cell_results) >= 2:
                        results.extend(cell_results)
                        row_diag.update({'table_cells': len(cell_results), 'cell_boxes_used': True,
                                         'bbox_coordinate_space': 'original-image-pixels',
                                         'crop_origin': [left, top],
                                         'crop_coordinate_scale': round(float(batch_coordinate_scale), 6),
                                         'sent_size': list(sent_size)})
                        row_diags.append(row_diag)
                        _progress('OCR', f'Handwritten row {row["row"]} completed (batched, {len(cell_results)} cells)')
                        continue
                # Batched reads are accepted only at a stronger confidence. Any
                # borderline row gets the original single-row image/read path.
                if verified and _confidence >= 70.0:
                    result = make_result(row, box, parsed_row, diag=row_diag)
                    results.append(result)
                    row_diags.append(row_diag)
                    _progress('OCR', f'Handwritten row {row["row"]} completed (batched, accepted)')
                    continue
                reason = 'paired_low_confidence_or_unreadable'
            else:
                reason = str(batch_diag.get('fallback_reason') or 'paired_response_unavailable')
            row_results, row_diag = single_row_read(row, batch_index=batch_index, reason=reason)
            results.extend(row_results)
            row_diags.append(row_diag)
        _progress('OCR', f'Handwritten batch {batch_index}/{len(batches)} completed')

    return results, {
        'rows_detected': len(rows), 'rows_returned': len(results),
        'row_diagnostics': row_diags, 'row_batch_diagnostics': batch_diags,
        'row_batches': len(batches), 'row_batch_size': batch_size,
        'single_row_fallbacks': sum(1 for item in row_diags if item.get('request_mode') == 'single_fallback'),
    }


def _candidate_handwritten_text_blocks(items: list[dict[str, Any]], width: int, height: int,
                                       max_blocks: int = 2,
                                       image: Image.Image | None = None) -> list[dict[str, Any]]:
    """Find dense handwritten note blocks from OCR boxes *and source ink*.

    OCR boxes alone are not a reliable locator: a model can miss every row of a
    handwritten list. The ink-based pass removes long page/pipe rules, joins
    nearby glyphs on the same row, and looks for compact components containing
    several horizontal text rows. It is deliberately limited to a few compact
    blocks so full pipe networks are not sent back to OCR as one giant crop.
    """
    boxes: list[tuple[float, float, float, float]] = []
    for item in items:
        box = item.get('bbox') or {}
        try:
            x, y, w, h = (float(box[k]) for k in ('x', 'y', 'w', 'h'))
        except (KeyError, TypeError, ValueError):
            continue
        if w >= 2 and h >= 2:
            boxes.append((x, y, w, h))

    candidates: list[tuple[float, dict[str, Any]]] = []

    # First: OCR detections can group words and rows even when the original
    # pixels are faint. Keep these as candidate blocks, not as proof of text.
    if len(boxes) >= 5:
        parent = list(range(len(boxes)))

        def find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        def union(a: int, b: int) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        max_x_gap = max(24.0, min(width, height) * 0.035)
        max_y_gap = max(20.0, min(width, height) * 0.030)
        for i, (ax, ay, aw, ah) in enumerate(boxes):
            for j in range(i + 1, len(boxes)):
                bx, by, bw, bh = boxes[j]
                ix = max(0.0, min(ax + aw, bx + bw) - max(ax, bx))
                iy = max(0.0, min(ay + ah, by + bh) - max(ay, by))
                x_overlap = ix / max(1.0, min(aw, bw))
                y_overlap = iy / max(1.0, min(ah, bh))
                x_gap = max(0.0, max(ax - (bx + bw), bx - (ax + aw)))
                y_gap = max(0.0, max(ay - (by + bh), by - (ay + ah)))
                same_row = y_overlap >= 0.22 and x_gap <= max_x_gap
                stacked_rows = x_overlap >= 0.18 and y_gap <= max_y_gap
                close_diagonal = math.hypot(x_gap, y_gap) <= 14.0
                if same_row or stacked_rows or close_diagonal:
                    union(i, j)

        groups: dict[int, list[tuple[float, float, float, float]]] = {}
        for i, box in enumerate(boxes):
            groups.setdefault(find(i), []).append(box)
        image_area = float(width * height)
        for group in groups.values():
            if len(group) < 5:
                continue
            left = min(box[0] for box in group)
            top = min(box[1] for box in group)
            right = max(box[0] + box[2] for box in group)
            bottom = max(box[1] + box[3] for box in group)
            bw, bh = right - left, bottom - top
            area = bw * bh
            aspect = bw / max(1.0, bh)
            if bw < 65 or bh < 48 or area > image_area * 0.28:
                continue
            if not 0.24 <= aspect <= 6.2:
                continue
            score = len(group) * 2.0 + min(12.0, bh / 18.0) - area / max(1.0, image_area) * 10.0
            candidates.append((score, {
                'x': max(0, int(math.floor(left))),
                'y': max(0, int(math.floor(top))),
                'w': min(width, int(math.ceil(right))) - max(0, int(math.floor(left))),
                'h': min(height, int(math.ceil(bottom))) - max(0, int(math.floor(top))),
                'source_boxes': len(group),
                'detection_source': 'ocr-box-cluster',
                'row_peaks': 0,
            }))

    # Second: detect a dense handwritten list even when OCR found few/no boxes.
    # Long dimension rules and pipe strokes are removed before connected
    # components are built; the surviving compact components must contain
    # multiple separated horizontal ink bands (not just one long line).
    if image is not None and width >= 160 and height >= 120:
        try:
            rgb = np.asarray(image.convert('RGB') if isinstance(image, Image.Image) else image)
            if rgb.ndim == 3 and rgb.shape[2] >= 3:
                rgb = rgb[:, :, :3].copy()
                if rgb.shape[1] != width or rgb.shape[0] != height:
                    rgb = cv2.resize(rgb, (width, height), interpolation=cv2.INTER_AREA)
                gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
                hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
                # Dark pencil/ink and saturated blue/red pen on light paper.
                ink = ((gray < 205) | ((hsv[:, :, 1] > 30) & (hsv[:, :, 2] < 250))).astype(np.uint8) * 255
                # Remove only very long page rules; shorter handwritten rows
                # must remain intact for the multi-line detector.
                h_kernel = max(60, int(width * 0.42))
                v_kernel = max(60, int(height * 0.55))
                long_h = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((1, h_kernel), np.uint8))
                long_v = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((v_kernel, 1), np.uint8))
                text_ink = cv2.subtract(ink, cv2.bitwise_or(long_h, long_v))
                join_w = max(20, min(48, int(min(width, height) * 0.17)))
                row_joined = cv2.morphologyEx(text_ink, cv2.MORPH_CLOSE, np.ones((1, join_w), np.uint8))
                # Join vertically separated text rows into one candidate block.
                # This affects OCR-region detection only, never the pipe geometry mask.
                vertical_join = max(10, min(40, int(height * 0.20)))
                row_block = cv2.morphologyEx(row_joined, cv2.MORPH_CLOSE, np.ones((vertical_join, 1), np.uint8))
                connected = cv2.dilate(row_block, np.ones((3, 3), np.uint8), iterations=1)
                count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(connected, 8)
                image_area = float(width * height)
                for comp_index in range(1, count):
                    x, y, bw, bh, pixel_area = map(int, stats[comp_index])
                    if bw < max(70, int(width * 0.055)) or bh < max(45, int(height * 0.05)):
                        continue
                    if bw > width * 0.78 or bh > height * 0.72 or pixel_area > image_area * 0.22:
                        continue
                    aspect = bw / max(1.0, bh)
                    if not 0.35 <= aspect <= 5.0:
                        continue
                    roi = row_joined[y:y + bh, x:x + bw]
                    profile = (roi > 0).sum(axis=1).astype(np.float32)
                    smooth = cv2.blur(profile.reshape(-1, 1), (1, 5)).reshape(-1)
                    threshold = max(3.0, bw * 0.018)
                    peaks: list[int] = []
                    for row in range(2, max(2, len(smooth) - 2)):
                        if smooth[row] < threshold or smooth[row] < smooth[row - 1] or smooth[row] < smooth[row + 1]:
                            continue
                        if not peaks or row - peaks[-1] >= 7:
                            peaks.append(row)
                        elif smooth[row] > smooth[peaks[-1]]:
                            peaks[-1] = row
                    if len(peaks) < 3:
                        continue
                    # Extend to include OCR boxes in/near the pixel-derived block;
                    # this gives the line OCR pass a complete text region even if
                    # the first pass detected only a few characters.
                    left, top, right, bottom = x, y, x + bw, y + bh
                    seed_count = 0
                    for bx, by, bww, bhh in boxes:
                        cx, cy = bx + bww / 2.0, by + bhh / 2.0
                        if left - 14 <= cx <= right + 14 and top - 14 <= cy <= bottom + 14:
                            left = min(left, int(math.floor(bx)))
                            top = min(top, int(math.floor(by)))
                            right = max(right, int(math.ceil(bx + bww)))
                            bottom = max(bottom, int(math.ceil(by + bhh)))
                            seed_count += 1
                    left, top = max(0, left), max(0, top)
                    right, bottom = min(width, right), min(height, bottom)
                    area_ratio = ((right - left) * (bottom - top)) / max(1.0, image_area)
                    score = 18.0 + len(peaks) * 3.5 + min(20.0, seed_count * 1.5) - area_ratio * 40.0
                    candidates.append((score, {
                        'x': left, 'y': top, 'w': right - left, 'h': bottom - top,
                        'source_boxes': seed_count,
                        'detection_source': 'source-ink-multiline-block',
                        'row_peaks': len(peaks),
                    }))
        except Exception:
            # OCR box clustering remains available when the image heuristic
            # cannot process an unusual image encoding.
            pass

    candidates.sort(key=lambda item: item[0], reverse=True)
    selected: list[dict[str, Any]] = []
    for _score, box in candidates:
        if any(_boxes_overlap(box, existing) > 0.48 for existing in selected):
            continue
        # Skip large clusters that merely encompass most of a drawing.
        if box['w'] * box['h'] > width * height * 0.30:
            continue
        selected.append(box)
        if len(selected) >= max_blocks:
            break
    return selected


def _run_handwritten_block_ocr(original: Image.Image, seed_items: list[dict[str, Any]], *,
                               url: str, model: str, timeout: float, max_edge: int,
                               max_tokens: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Second OCR pass: transcribe compact handwritten notes line-by-line."""
    blocks = _candidate_handwritten_text_blocks(seed_items, *original.size, max_blocks=2, image=original)
    _progress('OCR', f'Handwritten note blocks detected: {len(blocks)}')
    results: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []
    for block_index, block in enumerate(blocks, 1):
        _progress('OCR', f'Handwritten block {block_index}/{len(blocks)} started')
        results_before_block = len(results)
        pad_x = max(8, int(block['w'] * 0.06))
        pad_y = max(8, int(block['h'] * 0.08))
        left = max(0, block['x'] - pad_x)
        top = max(0, block['y'] - pad_y)
        right = min(original.width, block['x'] + block['w'] + pad_x)
        bottom = min(original.height, block['y'] + block['h'] + pad_y)
        crop = original.crop((left, top, right, bottom))
        diag: dict[str, Any] = {'block': block_index, 'bbox': {'x': left, 'y': top, 'w': right-left, 'h': bottom-top},
                                'seed_boxes': block['source_boxes'], 'detection_source': block.get('detection_source'), 'row_peaks': block.get('row_peaks', 0)}
        row_bands = _detect_handwritten_row_bands(original, block)
        if len(row_bands) >= 3:
            row_results, row_summary = _run_numbered_row_ocr(
                original, block, row_bands, url=url, model=model, timeout=timeout,
                max_edge=max_edge, max_tokens=max_tokens
            )
            # The note recognizer can return separate cells for one physical row.
            # Keep one CAD item per row while retaining the original cells for review.
            rows_by_index: dict[int, list[dict[str, Any]]] = {}
            for item in row_results:
                rows_by_index.setdefault(item['row_index'], []).append(item)
            positions: dict[str, int] = {}
            for item in row_results:
                position = str(item.get('ocr_fields', {}).get('position') or '').strip()
                if re.fullmatch(r'[0-9]{1,2}', position):
                    positions[position] = positions.get(position, 0) + 1
            for item in row_results:
                fields = item.get('ocr_fields')
                if fields and positions.get(str(fields.get('position') or '').strip(), 0) > 1:
                    item['text'] = _format_numbered_ocr_row({**fields, 'position': None})
                    item['verified'] = item['include'] = item['ocr_agreed'] = False
            for cells in rows_by_index.values():
                cells.sort(key=lambda item: item['bbox']['x'])
                if len(cells) > 1 and all(
                    re.fullmatch(r'[+−-]?\d+(?:[.,]\d+)?[).]?', item['text'].strip())
                    for item in cells
                ):
                    results.extend(cells)
                    continue
                first = cells[0]
                row_box = first.get('source_row_bbox', first['bbox'])
                results.append({
                    **first, 'bbox': row_box, 'note_row': True,
                    'text': ' '.join(item['text'] for item in cells),
                    'confidence': min(item['confidence'] for item in cells),
                    'ocr_cells': cells if len(cells) > 1 else [],
                })
            diag.update(row_summary)
            diag['strategy'] = 'numbered-left-margin-row-crops'
            diag['accepted_lines'] = len(rows_by_index)
            diag['verified_lines'] = sum(all(item.get('verified') for item in cells) for cells in rows_by_index.values())
            diagnostics.append(diag)
            _progress('OCR', f'Handwritten block {block_index}/{len(blocks)} completed ({len(rows_by_index)} rows)')
            continue
        prompt = (
            'Это крупный фрагмент рукописной технической схемы с плотной текстовой заметкой или нумерованным списком. '
            'Выполни OCR ИМЕННО текста, не геометрии. Прочитай каждую строку целиком слева направо и сверху вниз. '
            'Сохраняй номера пунктов, кириллические и латинские буквы, цифры, скобки, плюсы, дроби и коды в скобках. '
            'НЕ дроби слово на отдельные буквы и не объединяй соседние строки. Одна строка списка — один объект annotations. '
            'Если часть строки не читается, поставь ? на месте пропуска. Не восстанавливай числа по порядку и не используй LaTeX. '
            'Если строку совсем нельзя прочитать, верни text="?" с рамкой всей строки. '
            'bbox должен охватывать полную строку, включая номер пункта слева и код/значение справа. '
            'bbox — массив [x1,y1,x2,y2] в пикселях фрагмента: левый верхний и правый нижний углы. '
            'Верни только JSON вида {"annotations":[{"text":"1) пример (0405)",'
            '"bbox":[10,12,230,32],"confidence":60}]}. '
            'Максимум 32 строки. Никаких пояснений.'
        )
        try:
            parsed, resize_scale, sent_size = _qwen_call(
                crop, prompt, url=url, model=model, timeout=timeout,
                max_edge=max_edge, num_predict=max_tokens, diagnostics=diag,
                format_schema=OCR_BLOCK_RESPONSE_SCHEMA
            )
            raw_items, key = _annotation_items_from_response(parsed)
            diag['json_key'] = key
            diag['raw_lines'] = len(raw_items)
            for raw in raw_items:
                if not isinstance(raw, dict):
                    continue
                text_value = raw.get('text', raw.get('value', raw.get('label', '')))
                text = re.sub(r'\s+', ' ', str(text_value)).strip()
                bbox = raw.get('bbox') or raw.get('box')
                if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
                    x1, y1, x2, y2 = map(float, bbox)
                    raw_box = {'x': x1, 'y': y1, 'w': x2-x1, 'h': y2-y1}
                elif isinstance(bbox, dict):
                    try:
                        raw_box = {key: float(bbox[key]) for key in ('x','y','w','h')}
                    except (KeyError, TypeError, ValueError):
                        continue
                else:
                    continue
                confidence = float(raw.get('confidence', raw.get('score', 0)) or 0)
                if 0 <= confidence <= 1:
                    confidence *= 100
                x = int(round(left + raw_box['x'] / max(resize_scale, 1e-9)))
                y = int(round(top + raw_box['y'] / max(resize_scale, 1e-9)))
                bw = int(round(raw_box['w'] / max(resize_scale, 1e-9)))
                bh = int(round(raw_box['h'] / max(resize_scale, 1e-9)))
                x = max(0, min(original.width - 1, x))
                y = max(0, min(original.height - 1, y))
                bw = max(0, min(original.width - x, bw))
                bh = max(0, min(original.height - y, bh))
                if not text or bw < 4 or bh < 5:
                    continue
                alnum = bool(re.search(r'[A-Za-zА-Яа-я0-9ØøΦφДдУу]', text))
                verified = confidence >= 58 and alnum and text != '?'
                results.append({
                    'id': f'QB{len(results)+1}', 'text': text,
                    'confidence': round(max(0.0, min(100.0, confidence)), 1),
                    'bbox': {'x': x, 'y': y, 'w': bw, 'h': bh},
                    'verified': verified, 'include': verified,
                    'geometry_exclude': True, 'source': 'qwen3-vl-block',
                    'block_line': True, 'note_row': True,
                })
            diag['accepted_lines'] = len(results) - results_before_block
            diag['strategy'] = 'whole-block-fallback'
        except Exception as error:
            diag['error'] = str(error).strip()[:180]
        diagnostics.append(diag)
        if diag.get('error'):
            _progress('OCR', f'Handwritten block {block_index}/{len(blocks)} failed: {diag.get("error", "unknown error")}')
        else:
            _progress('OCR', f'Handwritten block {block_index}/{len(blocks)} completed ({diag.get("accepted_lines", 0)} lines)')
    return results, diagnostics

PIPE_RESPONSE_SCHEMA: dict[str, Any] = {
    'type': 'object',
    'properties': {
        'routes': {
            'type': 'array', 'maxItems': 64,
            'items': {
                'type': 'object',
                'properties': {
                    'id': {'type': 'string'},
                    'points': {
                        'type': 'array', 'minItems': 2, 'maxItems': 64,
                        'items': {
                            'type': 'array', 'minItems': 2, 'maxItems': 2,
                            'items': {'type': 'number'},
                        },
                    },
                    'confidence': {'type': 'number'},
                },
                'required': ['points'],
            },
        },
    },
    'required': ['routes'],
}


# Reserve time before the Node worker's hard timeout so a partial graph can be
# built/exported instead of the Python process being SIGTERM-killed mid-request.
_ANALYSIS_HARD_DEADLINE: float | None = None

def _qwen_attempt_worst_case_seconds(timeout: float, retry_budget: int) -> float:
    factor = max(1.0, min(2.0, float(os.getenv('QWEN_RETRY_TIMEOUT_FACTOR', '1.6'))))
    max_timeout = max(timeout, min(600.0, float(os.getenv('QWEN_RETRY_TIMEOUT_MAX', '360'))))
    attempts = max(0, min(3, int(retry_budget))) + 1
    return sum(min(max_timeout, timeout * (factor ** index)) for index in range(attempts))

def _analysis_has_qwen_budget(timeout: float, retry_budget: int, reserve_seconds: float) -> bool:
    deadline = _ANALYSIS_HARD_DEADLINE
    if deadline is None:
        return True
    required = _qwen_attempt_worst_case_seconds(timeout, retry_budget) + max(0.0, reserve_seconds)
    return time.monotonic() + required <= deadline


CHECKPOINT_VERSION = 1


def _sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _tile_checkpoint_signature(image_sha256: str, stage: str, tile_index: int,
                               settings: dict[str, Any]) -> str:
    identity = {
        'version': CHECKPOINT_VERSION,
        'image_sha256': image_sha256,
        'stage': stage,
        'tile': int(tile_index),
        'settings': settings,
    }
    encoded = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def _tile_checkpoint_path(checkpoint_dir: str | Path | None, stage: str, tile_index: int) -> Path | None:
    if not checkpoint_dir:
        return None
    return Path(checkpoint_dir) / f'{stage}-tile-{int(tile_index):02d}.json'


def _load_tile_checkpoint(checkpoint_dir: str | Path | None, stage: str, tile_index: int,
                          signature: str) -> dict[str, Any] | None:
    path = _tile_checkpoint_path(checkpoint_dir, stage, tile_index)
    if path is None or not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
        if (payload.get('version') != CHECKPOINT_VERSION
                or payload.get('signature') != signature
                or payload.get('stage') != stage
                or int(payload.get('tile', 0)) != int(tile_index)
                or payload.get('status') not in {'completed', 'completed_empty'}):
            return None
        if not isinstance(payload.get('items'), list) or not isinstance(payload.get('diagnostics'), dict):
            return None
        return payload
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None


def _save_tile_checkpoint(checkpoint_dir: str | Path | None, stage: str, tile_index: int,
                          signature: str, items: list[dict[str, Any]],
                          diagnostics: dict[str, Any]) -> None:
    path = _tile_checkpoint_path(checkpoint_dir, stage, tile_index)
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        'version': CHECKPOINT_VERSION,
        'signature': signature,
        'stage': stage,
        'tile': int(tile_index),
        'status': 'completed' if items else 'completed_empty',
        'saved_at': time.time(),
        'items': items,
        'diagnostics': diagnostics,
    }
    temporary = path.with_name(path.name + f'.{os.getpid()}.tmp')
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _is_retryable_qwen_error(error: Exception) -> bool:
    if isinstance(error, (TimeoutError, socket.timeout, ConnectionResetError, BrokenPipeError)):
        return True
    if isinstance(error, urllib.error.HTTPError):
        return error.code in {408, 425, 429, 500, 502, 503, 504}
    if isinstance(error, urllib.error.URLError):
        reason = getattr(error, 'reason', None)
        return isinstance(reason, (TimeoutError, socket.timeout, ConnectionResetError, OSError))
    message = str(error).lower()
    return bool(re.search(r'ollama http (?:408|425|429|500|502|503|504)\b', message)) or 'timed out' in message or 'timeout' in message


def _qwen_call_with_retry(rgb: Image.Image, prompt: str, *, url: str, model: str, timeout: float,
                          max_edge: int, num_predict: int, diagnostics: dict[str, Any],
                          format_schema: dict[str, Any] | None, retry_state: dict[str, int],
                          stage: str, tile_index: int) -> tuple[dict[str, Any], float, tuple[int, int]]:
    """Retry transient model failures with a bounded per-tile budget and audit trail."""
    attempt = 0
    errors: list[str] = []
    history: list[dict[str, Any]] = []
    factor = max(1.0, min(2.0, float(os.getenv('QWEN_RETRY_TIMEOUT_FACTOR', '1.6'))))
    max_timeout = max(timeout, min(600.0, float(os.getenv('QWEN_RETRY_TIMEOUT_MAX', '360'))))
    backoff = max(0.0, min(5.0, float(os.getenv('QWEN_RETRY_BACKOFF_SECONDS', '1'))))
    retry_budget_at_start = max(0, int(retry_state.get('remaining', 0) or 0))
    while True:
        attempt += 1
        attempt_diag: dict[str, Any] = {}
        attempt_timeout = min(max_timeout, timeout * (factor ** (attempt - 1)))
        attempt_started = time.perf_counter()
        try:
            parsed, resize_scale, sent_size = _qwen_call(
                rgb, prompt, url=url, model=model, timeout=attempt_timeout,
                max_edge=max_edge, num_predict=num_predict,
                diagnostics=attempt_diag, format_schema=format_schema
            )
            elapsed_ms = round((time.perf_counter() - attempt_started) * 1000.0, 1)
            history.append({
                'attempt': attempt, 'timeout_seconds': round(attempt_timeout, 1),
                'status': 'completed', 'elapsed_ms': elapsed_ms,
                'ollama_total_ms': attempt_diag.get('ollama_total_ms'),
                'eval_count': attempt_diag.get('eval_count'),
            })
            diagnostics.update(attempt_diag)
            diagnostics['attempts'] = attempt
            diagnostics['retry_count'] = max(0, attempt - 1)
            diagnostics['retry_budget_at_start'] = retry_budget_at_start
            diagnostics['attempt_history'] = history
            if errors:
                diagnostics['previous_attempt_errors'] = errors[-2:]
            return parsed, resize_scale, sent_size
        except Exception as error:
            elapsed_ms = round((time.perf_counter() - attempt_started) * 1000.0, 1)
            message = (str(error).strip() or error.__class__.__name__)[:220]
            errors.append(message)
            history.append({
                'attempt': attempt, 'timeout_seconds': round(attempt_timeout, 1),
                'status': 'failed', 'elapsed_ms': elapsed_ms,
                'error': message,
                'ollama_total_ms': attempt_diag.get('ollama_total_ms'),
                'eval_count': attempt_diag.get('eval_count'),
            })
            diagnostics.update(attempt_diag)
            if retry_state.get('remaining', 0) > 0 and _is_retryable_qwen_error(error):
                retry_state['remaining'] -= 1
                next_timeout = min(max_timeout, attempt_timeout * factor)
                _progress(stage, f'Tile {tile_index}: transient error on attempt {attempt}; retrying attempt {attempt + 1} with timeout={next_timeout:.0f}s; retries_left={retry_state["remaining"]}')
                if backoff:
                    time.sleep(backoff)
                continue
            diagnostics['attempts'] = attempt
            diagnostics['retry_count'] = max(0, attempt - 1)
            diagnostics['retry_budget_at_start'] = retry_budget_at_start
            diagnostics['attempt_history'] = history
            diagnostics['attempt_errors'] = errors[-3:]
            raise


def _qwen_call(rgb: Image.Image, prompt: str, *, url: str, model: str, timeout: float,
               max_edge: int, num_predict: int = 1536, diagnostics: dict[str, Any] | None = None,
               format_schema: dict[str, Any] | None = None) -> tuple[dict[str, Any], float, tuple[int, int]]:
    """Run one bounded local Ollama vision request and return its resize transform."""
    src_w, src_h = rgb.size
    resize_scale = min(1.0, max_edge / max(src_w, src_h))
    if resize_scale < 1.0:
        rgb = rgb.resize((max(1, round(src_w * resize_scale)), max(1, round(src_h * resize_scale))), Image.Resampling.LANCZOS)
    total_started = time.perf_counter()
    encode_started = time.perf_counter()
    image_buffer = BytesIO()
    # Huffman-table optimization adds CPU work but does not improve decoded
    # image pixels. Keep quality=93 and skip only this lossless file-size pass.
    rgb.save(image_buffer, format='JPEG', quality=93, optimize=False)
    encoded = base64.b64encode(image_buffer.getvalue()).decode('ascii')
    encode_ms = (time.perf_counter() - encode_started) * 1000.0
    payload = {
        'model': model,
        # Retain the model between nearby jobs to avoid an unnecessary cold load.
        # This changes residency only, never model sampling or image quality.
        'keep_alive': (os.getenv('QWEN_KEEP_ALIVE', '10m').strip() or '10m'),
        'messages': [{'role': 'user', 'content': prompt, 'images': [encoded]}],
        'stream': False,
        'format': format_schema or 'json',
        'options': {
            'temperature': 0,
            'num_ctx': max(2048, min(8192, int(os.getenv('QWEN_NUM_CTX', '4096')))),
            'num_batch': max(32, min(512, int(os.getenv('QWEN_NUM_BATCH', '96')))),
            'num_thread': max(1, min(8, int(os.getenv('QWEN_NUM_THREADS', '2')))),
            'num_predict': max(128, min(2048, int(num_predict))),
        },
    }
    request = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        headers={'Content-Type': 'application/json'}, method='POST'
    )
    request_started = time.perf_counter()
    audit = _QWEN_AUDIT.get()
    if audit is not None:
        audit['requests'] += 1
        audit['runtime'] = {key: payload['options'][key] for key in ('num_ctx', 'num_batch', 'num_thread')}
        audit['runtime'].update(model=model, keep_alive=payload['keep_alive'])
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read().decode('utf-8'))
    except urllib.error.HTTPError as error:
        try:
            detail = error.read().decode('utf-8', errors='replace')[:500]
        except Exception:
            detail = ''
        raise RuntimeError(f'Ollama HTTP {error.code}: {detail or error.reason}') from error
    request_ms = (time.perf_counter() - request_started) * 1000.0
    if audit is not None:
        if body.get('done_reason') == 'length':
            audit['truncated_responses'] += 1
        if isinstance(body.get('load_duration'), (int, float)):
            audit['load_ms'] += body['load_duration'] / 1_000_000
    if body.get('error'):
        raise RuntimeError(str(body['error']))
    parse_started = time.perf_counter()
    content = (body.get('message') or {}).get('content', '')
    if not content:
        raise ValueError('Ollama вернула пустое message.content; проверьте совместимость модели и /api/chat.')
    if diagnostics is not None:
        # Capture a bounded raw response before parsing. This preserves the
        # evidence when a model emits malformed/truncated JSON and parsing fails.
        diagnostics.update({
            'done': body.get('done'),
            'done_reason': body.get('done_reason'),
            'truncated': body.get('done_reason') == 'length',
            'eval_count': body.get('eval_count'),
            'prompt_eval_count': body.get('prompt_eval_count'),
            'response_chars': len(content),
            'response_sha256': hashlib.sha256(content.encode('utf-8', errors='replace')).hexdigest(),
            'response_preview': content[:2000],
            'response_preview_truncated': len(content) > 2000,
            'jpeg_base64_encode_ms': round(encode_ms, 1),
            'ollama_http_ms': round(request_ms, 1),
            'ollama_load_ms': round(float(body['load_duration']) / 1_000_000.0, 1) if isinstance(body.get('load_duration'), (int, float)) else None,
            'ollama_total_ms': round(float(body['total_duration']) / 1_000_000.0, 1) if isinstance(body.get('total_duration'), (int, float)) else None,
            'ollama_prompt_eval_ms': round(float(body['prompt_eval_duration']) / 1_000_000.0, 1) if isinstance(body.get('prompt_eval_duration'), (int, float)) else None,
            'ollama_eval_ms': round(float(body['eval_duration']) / 1_000_000.0, 1) if isinstance(body.get('eval_duration'), (int, float)) else None,
        })
    try:
        parsed = _parse_json_object(content)
    except Exception as error:
        if diagnostics is not None:
            diagnostics['json_parse_error'] = (str(error).strip() or error.__class__.__name__)[:240]
            diagnostics['json_parse_ms'] = round((time.perf_counter() - parse_started) * 1000.0, 1)
            diagnostics['request_total_ms'] = round((time.perf_counter() - total_started) * 1000.0, 1)
        raise
    if diagnostics is not None:
        diagnostics.update({
            'json_keys': sorted(str(key) for key in parsed.keys()),
            'annotations_key_count': next((len(parsed[key]) for key in ('annotations', 'texts', 'text_regions', 'labels', 'objects', 'items') if isinstance(parsed.get(key), list)), None),
            'routes_key_count': next((len(parsed[key]) for key in ('routes', 'pipes', 'pipe_routes', 'polylines', 'paths', 'traces') if isinstance(parsed.get(key), list)), None),
            'json_parse_ms': round((time.perf_counter() - parse_started) * 1000.0, 1),
            'request_total_ms': round((time.perf_counter() - total_started) * 1000.0, 1),
        })
    return parsed, resize_scale, rgb.size



def _annotation_items_from_response(parsed: dict[str, Any]) -> tuple[list[Any], str | None]:
    """Accept common OCR JSON key variants while keeping the parser deterministic."""
    for key in ('annotations', 'texts', 'text_regions', 'labels', 'objects', 'items'):
        value = parsed.get(key)
        if isinstance(value, list):
            return value, key
    if isinstance(parsed.get('text'), str) and any(key in parsed for key in ('bbox', 'box', 'bbox_2d')):
        return [parsed], 'single_object'
    return [], None


def _clip_segment_to_rect(a: list[float], b: list[float], rect: tuple[float, float, float, float]) -> tuple[list[float], list[float]] | None:
    """Liang-Barsky clipping; rect is (left, top, right, bottom)."""
    x0, y0, x1, y1 = map(float, (a[0], a[1], b[0], b[1]))
    left, top, right, bottom = rect
    dx, dy = x1 - x0, y1 - y0
    u0, u1 = 0.0, 1.0
    for p, q in ((-dx, x0 - left), (dx, right - x0), (-dy, y0 - top), (dy, bottom - y0)):
        if abs(p) < 1e-12:
            if q < 0:
                return None
            continue
        r = q / p
        if p < 0:
            u0 = max(u0, r)
        else:
            u1 = min(u1, r)
        if u0 > u1:
            return None
    return ([round(x0 + u0 * dx, 1), round(y0 + u0 * dy, 1)],
            [round(x0 + u1 * dx, 1), round(y0 + u1 * dy, 1)])


def _clip_polyline_to_rect(points: list[list[float]], rect: tuple[float, float, float, float]) -> list[list[list[float]]]:
    """Clip a polyline into visible fragments inside one non-overlap tile core."""
    fragments: list[list[list[float]]] = []
    current: list[list[float]] = []
    for index in range(len(points) - 1):
        clipped = _clip_segment_to_rect(points[index], points[index + 1], rect)
        if clipped is None:
            if len(current) >= 2:
                fragments.append(current)
            current = []
            continue
        first, last = clipped
        if current and math.dist(current[-1], first) <= 1.5:
            if math.dist(current[-1], last) > 0.5:
                current.append(last)
        else:
            if len(current) >= 2:
                fragments.append(current)
            current = [first, last]
    if len(current) >= 2:
        fragments.append(current)
    return fragments


def _tesseract_failed_ocr_tiles(original: Image.Image, tile_diagnostics: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Recover review-only text candidates from Qwen OCR tiles that failed.

    This supplement never counts as a successful Qwen tile: the job remains
    incomplete until the configured vision-model coverage is complete. OCR
    boxes from this pass are review annotations, not engineering assertions.
    """
    failed = [item for item in tile_diagnostics if item.get('tile_status') == 'failed']
    try:
        max_tiles = max(0, min(9, int(os.getenv('QWEN_TESSERACT_FALLBACK_MAX_TILES', '9'))))
    except (TypeError, ValueError):
        max_tiles = 9
    if not failed or max_tiles <= 0:
        return [], []
    try:
        timeout = max(1.0, min(8.0, float(os.getenv('QWEN_TESSERACT_FALLBACK_TIMEOUT_SECONDS', '3.0'))))
    except (TypeError, ValueError):
        timeout = 3.0
    try:
        max_edge = max(600, min(2400, int(os.getenv('QWEN_TESSERACT_FALLBACK_MAX_EDGE', '1600'))))
    except (TypeError, ValueError):
        max_edge = 1600
    lang = os.getenv('QWEN_TESSERACT_FALLBACK_LANG', 'rus+eng').strip() or 'eng'
    try:
        import pytesseract
        from pytesseract import Output
    except Exception as error:
        unavailable = [{'tile': item.get('tile'), 'status': 'unavailable', 'error': type(error).__name__}
                       for item in failed[:max_tiles]]
        return [], unavailable

    recovered: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []
    for tile_diag in failed[:max_tiles]:
        tile_index = int(tile_diag.get('tile', 0) or 0)
        coords = tile_diag.get('source_crop_xyxy')
        diag: dict[str, Any] = {'tile': tile_index, 'status': 'started'}
        try:
            if not isinstance(coords, (list, tuple)) or len(coords) != 4:
                raise ValueError('missing_source_crop_coordinates')
            left, top, right, bottom = (int(value) for value in coords)
            left, top = max(0, left), max(0, top)
            right, bottom = min(original.width, right), min(original.height, bottom)
            if right - left < 12 or bottom - top < 12:
                raise ValueError('failed_tile_crop_is_too_small')
            crop = original.crop((left, top, right, bottom)).convert('RGB')
            requested_scale = min(2.0, max_edge / max(crop.size))
            scale = requested_scale if abs(requested_scale - 1.0) > 0.001 else 1.0
            if scale != 1.0:
                crop = crop.resize((max(1, round(crop.width * scale)), max(1, round(crop.height * scale))), Image.Resampling.LANCZOS)
            data = pytesseract.image_to_data(
                crop, lang=lang, config='--oem 1 --psm 11',
                output_type=Output.DICT, timeout=timeout
            )
            accepted = 0
            for raw_text, raw_conf, raw_x, raw_y, raw_w, raw_h in zip(
                    data.get('text', []), data.get('conf', []), data.get('left', []),
                    data.get('top', []), data.get('width', []), data.get('height', [])):
                text_value = re.sub(r'\s+', ' ', str(raw_text or '')).strip()
                try:
                    confidence = float(raw_conf)
                    x, y, bw, bh = (int(round(float(value) / scale)) for value in (raw_x, raw_y, raw_w, raw_h))
                except (TypeError, ValueError, OverflowError):
                    continue
                has_alnum = bool(re.search(r'[A-Za-zА-Яа-я0-9ØøΦφДдУу]', text_value))
                if not text_value or len(text_value) > 180 or confidence < 20 or not has_alnum:
                    continue
                if bw < 2 or bh < 2 or x < -2 or y < -2:
                    continue
                x = max(0, min(original.width - left - 1, x))
                y = max(0, min(original.height - top - 1, y))
                bw = max(0, min(right - left - x, bw))
                bh = max(0, min(bottom - top - y, bh))
                if bw < 2 or bh < 2:
                    continue
                recovered.append({
                    'id': f'TF{tile_index}_{len(recovered) + 1}', 'text': text_value,
                    'confidence': round(max(0.0, min(100.0, confidence)), 1),
                    'bbox': {'x': left + x, 'y': top + y, 'w': bw, 'h': bh},
                    # Tesseract confidence is useful for sorting, not proof of a
                    # correct engineering transcription. Always require operator review.
                    'verified': False, 'include': False, 'verification_required': True,
                    'geometry_exclude': confidence >= 25, 'source': 'tesseract-tile',
                    'tile': tile_index, 'coordinate_space': 'source_image_px',
                })
                accepted += 1
            diag.update({'status': 'completed', 'annotations': accepted, 'crop_xyxy': [left, top, right, bottom],
                         'scale': round(float(scale), 4)})
        except Exception as error:
            diag.update({'status': 'failed', 'annotations': 0, 'error': (str(error).strip() or type(error).__name__)[:180]})
        diagnostics.append(diag)
        _progress('OCR', f'Tesseract fallback for failed Qwen tile {tile_index}: {diag.get("status")}; annotations={diag.get("annotations", 0)}')
    return recovered, diagnostics


def _qwen_annotations(image_path: str, original_width: int, original_height: int, checkpoint_dir: str | Path | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """OCR handwriting in overlapping enlarged tiles; keep low-confidence boxes as geometry masks."""
    url = os.getenv('OLLAMA_CHAT_URL', 'http://127.0.0.1:11434/api/chat').strip()
    model = os.getenv('QWEN_MODEL', 'qwen3-vl:4b-instruct').strip()
    calls_ok = 0
    errors: list[str] = []
    try:
        max_edge = max(1024, int(os.getenv('QWEN_MAX_IMAGE_EDGE', '1280')))
        timeout = max(20.0, min(180.0, float(os.getenv('QWEN_OCR_TIMEOUT', '105'))))
        max_output_tokens = max(384, min(2048, int(os.getenv('QWEN_OCR_MAX_TOKENS', '1024'))))
        retry_budget_per_tile = max(0, min(2, int(os.getenv('QWEN_TILE_RETRY_BUDGET', '0'))))
        image_sha256 = _sha256_file(image_path)
        upscale = max(1.0, min(2.5, float(os.getenv('QWEN_OCR_UPSCALE', '1.25'))))
        with Image.open(image_path) as source:
            original = ImageOps.exif_transpose(source).convert('RGB')
        normalized = os.getenv('QWEN_OCR_NORMALIZED_COORDS', '0') == '1'
        prompt_template = (
            'Ты читаешь рукописную инженерную схему. Это задача OCR, не трассировки линий. '
            'Внимательно перечисли все читаемые надписи в ЭТОМ фрагменте, включая отдельные цифры, '
            'числа, DN, Ду, Ø, диаметры, размеры, буквенные коды и единицы. Не пропускай короткие метки. '
            'Не переписывай трубы, стрелки и графические символы. Отмечай ВСЕ видимые рукописные текстовые области, '
            'даже если слово или цифры невозможно прочитать: в таком случае верни text="?" и bbox всей надписи. '
            'Не пропускай неразборчивые рукописные пометки. Один bbox — одна надпись или одна группа цифр, '
            'которая написана слитно. Не объединяй разнесённые подписи. Если чтение сомнительно, укажи '
            'наиболее вероятный буквальный текст и низкую confidence; не придумывай символы. '
            'Границы bbox должны охватывать все штрихи надписи, включая длинные связные рукописные штрихи. '
            'bbox — массив [x1,y1,x2,y2] в пикселях отправленного изображения: левый верхний и правый нижний углы. '
            'Верни объект annotations как массив, даже если найден только один текст. '
            'Не возвращай один объект text/bbox вместо массива. Если видишь таблицу или несколько колонок, '
            'верни каждую ячейку отдельно: номер строки и каждое значение — отдельные annotations с тесным bbox. '
            'Никогда не объединяй всю строку, таблицу или несколько разнесённых чисел в один bbox. '
            'Координаты строго в пикселях именно этого отправленного фрагмента, от его левого верхнего угла; '
            'не используй нормализацию 0..1000 и не пересчитывай координаты на весь лист. '
            'Пример формы: {"annotations":[{"text":"1500","bbox":[10,20,45,34],"confidence":72}]}. '
            'Максимум 64 текстовые области на фрагмент. Размер изображения: {width}x{height} px.'
        )
        if normalized:
            prompt_template = prompt_template.replace(
                'в пикселях отправленного изображения', 'в диапазоне 0..1000 по каждой оси'
            ).replace(
                'Координаты строго в пикселях именно этого отправленного фрагмента, от его левого верхнего угла; '
                'не используй нормализацию 0..1000 и не пересчитывай координаты на весь лист.',
                'Используй шкалу 0..1000 по каждой оси отправленного фрагмента. '
                'Левый верхний угол (0,0), правый нижний (1000,1000).'
            )
        # Two-by-two crops enlarge handwritten numbers without losing the page context
        # entirely. A 12% overlap prevents labels on tile borders from being clipped.
        grid = max(1, min(2, int(os.getenv('QWEN_OCR_TILE_GRID', '2'))))
        if original_width < 720 or original_height < 520:
            grid = 1
        tile_w = max(1, int(round(original_width / grid)))
        tile_h = max(1, int(round(original_height / grid)))
        overlap = 0.12
        xs = sorted(set([0] + [max(0, original_width - tile_w)] if grid == 2 else [round(i * (original_width - tile_w) / max(1, grid - 1)) for i in range(grid)]))
        ys = sorted(set([0] + [max(0, original_height - tile_h)] if grid == 2 else [round(i * (original_height - tile_h) / max(1, grid - 1)) for i in range(grid)]))
        # Expand adjacent crops slightly around their seam; clamp at image edges.
        pad_x, pad_y = int(tile_w * overlap / 2), int(tile_h * overlap / 2)
        regions = []
        for y0 in ys:
            for x0 in xs:
                left = max(0, x0 - (pad_x if x0 else 0))
                top = max(0, y0 - (pad_y if y0 else 0))
                right = min(original_width, x0 + tile_w + (pad_x if x0 + tile_w < original_width else 0))
                bottom = min(original_height, y0 + tile_h + (pad_y if y0 + tile_h < original_height else 0))
                region = (left, top, right, bottom)
                if region not in regions:
                    regions.append(region)

        items: list[dict[str, Any]] = []
        tile_errors = []
        tile_diagnostics: list[dict[str, Any]] = []
        _progress('OCR', f'Image OCR started: {len(regions)} tiles ({grid}x{grid}); retry_budget_per_tile={retry_budget_per_tile}')
        for tile_index, (left, top, right, bottom) in enumerate(regions, 1):
            _progress('OCR', f'Tile {tile_index}/{len(regions)} started')
            crop = original.crop((left, top, right, bottom))
            # Actually magnify each crop so small handwritten figures reach the
            # vision model at a readable pixel height; respect the VRAM edge cap.
            requested_crop_scale = min(upscale, max_edge / max(crop.size))
            crop_scale = requested_crop_scale if requested_crop_scale > 1.001 else 1.0
            if crop_scale > 1.001:
                crop = crop.resize((max(1, round(crop.width * crop_scale)), max(1, round(crop.height * crop_scale))), Image.Resampling.LANCZOS)
            sent_scale = min(1.0, max_edge / max(crop.size))
            prompt_width = max(1, round(crop.width * sent_scale))
            prompt_height = max(1, round(crop.height * sent_scale))
            prompt = prompt_template.replace('{width}', str(prompt_width)).replace('{height}', str(prompt_height))
            call_diagnostics: dict[str, Any] = {
                'tile': tile_index, 'crop_size': list(crop.size),
                'source_crop_xyxy': [int(left), int(top), int(right), int(bottom)],
            }
            checkpoint_settings = {
                'prompt_version': 4 if normalized else 3, 'model': model, 'grid': grid,
                'region': [int(left), int(top), int(right), int(bottom)],
                'crop_scale': round(float(crop_scale), 6), 'max_edge': max_edge,
                'max_output_tokens': max_output_tokens, 'upscale': upscale,
            }
            checkpoint_signature = _tile_checkpoint_signature(image_sha256, 'ocr', tile_index, checkpoint_settings)
            cached = _load_tile_checkpoint(checkpoint_dir, 'ocr', tile_index, checkpoint_signature)
            if cached is not None:
                cached_items = cached['items']
                items.extend(cached_items)
                calls_ok += 1
                cached_diag = dict(cached['diagnostics'])
                cached_diag.update({'tile': tile_index, 'tile_status': cached.get('status'), 'resumed_from_checkpoint': True})
                cached_diag['accepted_annotations'] = len(cached_items)
                tile_diagnostics.append(cached_diag)
                _progress('OCR', f'Tile {tile_index}/{len(regions)} restored from checkpoint; annotations={len(cached_items)}')
                continue
            reserve_seconds = max(480.0, min(900.0, float(os.getenv('QWEN_OCR_EXPORT_RESERVE_SECONDS', '720'))))
            if not _analysis_has_qwen_budget(timeout, retry_budget_per_tile, reserve_seconds):
                call_diagnostics.update({
                    'tile_status': 'deferred',
                    'error': 'Отложено: оставлено время для рукописного OCR, Tesseract и экспорта частичного результата.',
                    'attempts': 0,
                    'deferred_for_job_deadline': True,
                })
                tile_diagnostics.append(call_diagnostics)
                tile_errors.append(f'плитка {tile_index} отложена до следующего запуска')
                _progress('OCR', f'Tile {tile_index}/{len(regions)} deferred to preserve time for OCR post-processing and graph export')
                continue
            tile_retry_state = {'remaining': retry_budget_per_tile}
            tile_item_start = len(items)
            try:
                parsed, resize_scale, sent_size = _qwen_call_with_retry(
                    crop, prompt, url=url, model=model, timeout=timeout,
                    max_edge=max_edge, num_predict=max_output_tokens, diagnostics=call_diagnostics,
                    format_schema=OCR_RESPONSE_SCHEMA, retry_state=tile_retry_state,
                    stage='OCR', tile_index=tile_index
                )
                coordinate_scale = crop_scale * resize_scale
                sent_width, sent_height = sent_size
                call_diagnostics.update({
                    'source_crop_xyxy': [int(left), int(top), int(right), int(bottom)],
                    'crop_upscale': round(float(crop_scale), 6),
                    'request_resize_scale': round(float(resize_scale), 6),
                    'sent_size': [int(sent_width), int(sent_height)],
                    'bbox_coordinate_space': ('normalized_0_1000_mapped_to_source_image_pixels' if normalized
                                              else 'sent_tile_pixels_mapped_to_source_image_pixels'),
                })
                raw_items, annotation_key = _annotation_items_from_response(parsed)
                if annotation_key is None:
                    raise ValueError('Qwen OCR ответ не содержит массива annotations.')
                call_diagnostics['annotation_key'] = annotation_key
                call_diagnostics['raw_annotations'] = len(raw_items)
                call_diagnostics['possibly_capped_at_schema_limit'] = len(raw_items) >= 64
                call_diagnostics['raw_annotation_samples'] = []
                call_diagnostics['rejected_out_of_crop_samples'] = []
                call_diagnostics['rejected_invalid_bbox'] = 0
                call_diagnostics['missing_confidence'] = 0
                accepted_before = len(items)
                for raw in raw_items:
                    if not isinstance(raw, dict):
                        continue
                    text_value = raw.get('text', raw.get('value', raw.get('label', raw.get('content', ''))))
                    text = re.sub(r'\s+', ' ', str(text_value)).strip()
                    bbox = raw.get('bbox') or raw.get('box') or raw.get('bbox_2d') or raw.get('box_2d')
                    try:
                        if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
                            x1, y1, x2, y2 = map(float, bbox)
                            box = {'x': x1, 'y': y1, 'w': x2 - x1, 'h': y2 - y1}
                        elif isinstance(bbox, dict):
                            box = {key: float(bbox[key]) for key in ('x', 'y', 'w', 'h')}
                        else:
                            raise ValueError('missing_or_malformed_bbox')
                    except (KeyError, TypeError, ValueError, OverflowError):
                        call_diagnostics['rejected_invalid_bbox'] = int(call_diagnostics.get('rejected_invalid_bbox', 0)) + 1
                        continue
                    if len(call_diagnostics['raw_annotation_samples']) < 8:
                        call_diagnostics['raw_annotation_samples'].append({
                            'text': text[:120], 'bbox': bbox,
                            'confidence': raw.get('confidence', raw.get('score')),
                        })
                    # Reject model boxes that are clearly outside the crop it saw.
                    # Small excursions are clipped below; grossly invalid boxes
                    # are not allowed to migrate into the centre of the source page.
                    raw_left, raw_top = float(box['x']), float(box['y'])
                    raw_right = raw_left + float(box['w'])
                    raw_bottom = raw_top + float(box['h'])
                    if normalized:
                        if not all(0 <= value <= 1000 for value in (raw_left, raw_top, raw_right, raw_bottom)):
                            call_diagnostics['rejected_out_of_crop_boxes'] = call_diagnostics.get('rejected_out_of_crop_boxes', 0) + 1
                            continue
                        raw_left, raw_right = raw_left * sent_width / 1000, raw_right * sent_width / 1000
                        raw_top, raw_bottom = raw_top * sent_height / 1000, raw_bottom * sent_height / 1000
                    if (not all(math.isfinite(value) for value in (raw_left, raw_top, raw_right, raw_bottom))
                            or raw_right <= raw_left or raw_bottom <= raw_top
                            or raw_right <= 0 or raw_bottom <= 0 or raw_left >= sent_width * 1.08
                            or raw_top >= sent_height * 1.08
                            or raw_left < -sent_width * 0.08 or raw_top < -sent_height * 0.08):
                        call_diagnostics['rejected_out_of_crop_boxes'] = int(call_diagnostics.get('rejected_out_of_crop_boxes', 0)) + 1
                        if len(call_diagnostics['rejected_out_of_crop_samples']) < 8:
                            call_diagnostics['rejected_out_of_crop_samples'].append({
                                'text': text[:120], 'bbox': bbox,
                                'sent_size': [int(sent_width), int(sent_height)],
                            })
                        continue
                    box['x'] = max(0.0, min(float(sent_width), raw_left))
                    box['y'] = max(0.0, min(float(sent_height), raw_top))
                    box['w'] = max(0.0, min(float(sent_width) - box['x'], raw_right - box['x']))
                    box['h'] = max(0.0, min(float(sent_height) - box['y'], raw_bottom - box['y']))
                    confidence_value = raw.get('confidence', raw.get('score'))
                    if confidence_value is None:
                        call_diagnostics['missing_confidence'] = int(call_diagnostics.get('missing_confidence', 0)) + 1
                    try:
                        confidence = float(confidence_value) if confidence_value is not None else 0.0
                    except (TypeError, ValueError, OverflowError):
                        confidence = 0.0
                    if not math.isfinite(confidence):
                        confidence = 0.0
                    if 0 <= confidence <= 1:
                        confidence *= 100
                    x = int(round(left + box['x'] / coordinate_scale))
                    y = int(round(top + box['y'] / coordinate_scale))
                    bw = int(round(box['w'] / coordinate_scale))
                    bh = int(round(box['h'] / coordinate_scale))
                    x = max(0, min(original_width - 1, x))
                    y = max(0, min(original_height - 1, y))
                    bw = max(0, min(original_width - x, bw))
                    bh = max(0, min(original_height - y, bh))
                    if not text or bw < 2 or bh < 2:
                        continue
                    has_alnum = bool(re.search(r'[A-Za-zА-Яа-я0-9ØøΦφДдУу]', text))
                    if not has_alnum and text != '?':
                        continue
                    accepted = confidence >= 65 and has_alnum
                    # Even a not-yet-approved reading marks a text-shaped region so
                    # its strokes cannot silently become pipe geometry.
                    geometry_exclude = confidence >= 25 and (has_alnum or text in {'?', '??', 'неразборчиво'})
                    items.append({
                        'id': f'Q{len(items) + 1}', 'text': text,
                        'confidence': round(max(0.0, min(100.0, confidence)), 1),
                        'bbox': {'x': x, 'y': y, 'w': bw, 'h': bh},
                        'verified': accepted, 'include': accepted,
                        'geometry_exclude': geometry_exclude,
                        'source': 'qwen3-vl', 'tile': tile_index,
                        'coordinate_space': 'source_image_px',
                        'source_tile_xyxy': [int(left), int(top), int(right), int(bottom)],
                    })
                calls_ok += 1
                tile_items = items[tile_item_start:]
                call_diagnostics['accepted_annotations'] = len(tile_items)
                call_diagnostics['tile_status'] = 'completed' if tile_items else 'completed_empty'
                _save_tile_checkpoint(checkpoint_dir, 'ocr', tile_index, checkpoint_signature, tile_items, call_diagnostics)
                tile_diagnostics.append(call_diagnostics)
                _progress('OCR', f'Tile {tile_index}/{len(regions)} completed; annotations={call_diagnostics["accepted_annotations"]}')
            except Exception as error:
                del items[tile_item_start:]
                message = str(error).strip()[:180] or error.__class__.__name__
                tile_errors.append(message)
                call_diagnostics['error'] = message
                call_diagnostics['tile_status'] = 'failed'
                call_diagnostics['attempts'] = int(call_diagnostics.get('attempts', 1) or 1)
                tile_diagnostics.append(call_diagnostics)
                _progress('OCR', f'Tile {tile_index}/{len(regions)} failed after {call_diagnostics["attempts"]} attempt(s): {message}')

        tile_fallback_items, tile_fallback_diagnostics = _tesseract_failed_ocr_tiles(original, tile_diagnostics)
        if tile_fallback_items:
            items.extend(tile_fallback_items)
        for tile_diag in tile_diagnostics:
            matching = next((item for item in tile_fallback_diagnostics if item.get('tile') == tile_diag.get('tile')), None)
            if matching is not None:
                tile_diag['tesseract_fallback'] = matching
        _progress('OCR', f'Tesseract recovered {len(tile_fallback_items)} review annotations from {len(tile_fallback_diagnostics)} failed Qwen tiles; Qwen completeness is unchanged')

        # A second, line-oriented OCR pass reads dense handwritten note blocks
        # as whole rows instead of independent glyph boxes. This is especially
        # useful for the numbered handwritten list at the right of the drawing.
        block_tokens = max(768, min(2048, int(os.getenv('QWEN_OCR_BLOCK_MAX_TOKENS', '1536'))))
        block_pass_deferred = calls_ok != len(regions)
        if not block_pass_deferred and calls_ok > 0:
            _progress('OCR', 'Handwritten note OCR pass started after full tile coverage')
            block_items, block_diagnostics = _run_handwritten_block_ocr(
                original, items, url=url, model=model, timeout=timeout,
                max_edge=max_edge, max_tokens=block_tokens
            )
            _progress('OCR', f'Handwritten note OCR pass completed; blocks={len(block_diagnostics)} rows={sum(int(item.get("rows_returned", 0) or 0) for item in block_diagnostics)}')
        else:
            block_items, block_diagnostics = [], []
            _progress('OCR', 'Handwritten note OCR pass deferred until all OCR tiles are complete')
        # Prefer a full-row transcription over tiny OCR fragments inside it.
        for block_item in block_items:
            bb = block_item['bbox']
            kept_items = []
            for old_item in items:
                ob = old_item.get('bbox') or {}
                try:
                    old_area = float(ob['w']) * float(ob['h'])
                    block_area = float(bb['w']) * float(bb['h'])
                except Exception:
                    kept_items.append(old_item)
                    continue
                inside = (
                    float(ob.get('x', 0)) >= bb['x'] - 3 and
                    float(ob.get('y', 0)) >= bb['y'] - 3 and
                    float(ob.get('x', 0)) + float(ob.get('w', 0)) <= bb['x'] + bb['w'] + 3 and
                    float(ob.get('y', 0)) + float(ob.get('h', 0)) <= bb['y'] + bb['h'] + 3
                )
                if inside and old_area < block_area * 0.62:
                    continue
                kept_items.append(old_item)
            items = kept_items
            items.append(block_item)

        # Deduplicate boxes repeated in overlapping seams. Preserve native Qwen
        # wording over supplemental Tesseract text when boxes substantially overlap.
        items.sort(key=lambda item: (
            0 if item.get('note_row') else 1 if item.get('source') == 'qwen3-vl' else 2,
            item['bbox']['y'] if item.get('note_row') else 0,
            -float(item.get('confidence', 0) or 0),
        ))
        deduped: list[dict[str, Any]] = []
        for item in items:
            box = item['bbox']
            duplicate_index = None
            for index, existing in enumerate(deduped):
                other = existing['bbox']
                ix = max(0, min(box['x'] + box['w'], other['x'] + other['w']) - max(box['x'], other['x']))
                iy = max(0, min(box['y'] + box['h'], other['y'] + other['h']) - max(box['y'], other['y']))
                inter = ix * iy
                smaller = min(box['w'] * box['h'], other['w'] * other['h'])
                if item.get('note_row') and existing.get('note_row'):
                    if inter / max(box['w'] * box['h'], other['w'] * other['h'], 1) < 0.75:
                        continue
                if smaller > 0 and inter / smaller >= 0.42:
                    duplicate_index = index
                    break
            if duplicate_index is None:
                deduped.append(item)
            else:
                # Keep the higher-confidence spelling and union the text-region box.
                old = deduped[duplicate_index]
                ob = old['bbox']
                left2, top2 = min(ob['x'], box['x']), min(ob['y'], box['y'])
                right2 = max(ob['x'] + ob['w'], box['x'] + box['w'])
                bottom2 = max(ob['y'] + ob['h'], box['y'] + box['h'])
                if not old.get('note_row'):
                    old['bbox'] = {'x': left2, 'y': top2, 'w': right2 - left2, 'h': bottom2 - top2}
                old['geometry_exclude'] = old.get('geometry_exclude') or item.get('geometry_exclude')
        for index, item in enumerate(deduped, 1):
            item['id'] = f'Q{index}'
            item.pop('tile', None)
        failed_tiles = [int(item.get('tile', 0)) for item in tile_diagnostics if item.get('tile_status') not in {'completed', 'completed_empty'}]
        complete = calls_ok == len(regions)
        return deduped, {
            'available': calls_ok > 0, 'complete': complete, 'model': model, 'annotations': len(deduped),
            'tiles': len(regions), 'successful_tiles': calls_ok, 'failed_tiles': failed_tiles,
            'tiles_with_annotations': sum(1 for item in tile_diagnostics if item.get('accepted_annotations', 0) > 0),
            'truncated_tiles': sum(1 for item in tile_diagnostics if item.get('truncated')),
            'tile_diagnostics': tile_diagnostics,
            'block_passes': len(block_diagnostics), 'block_diagnostics': block_diagnostics,
            'block_pass_deferred': bool(block_pass_deferred),
            'block_annotations': sum(1 for item in deduped if item.get('source') == 'qwen3-vl-block'),
            'native_qwen_annotations': sum(1 for item in deduped if item.get('source') in {'qwen3-vl', 'qwen3-vl-block'}),
            'tesseract_tile_fallback_annotations': sum(1 for item in deduped if item.get('source') == 'tesseract-tile'),
            'tesseract_tile_fallback_diagnostics': tile_fallback_diagnostics,
            'recognized_anything': bool(deduped),
            'empty_result': calls_ok > 0 and not deduped,
            'error': ('; '.join(tile_errors[:2])[:220] if tile_errors else (('OCR-ответы достигли лимита токенов.' if any(item.get('truncated') for item in tile_diagnostics) else 'Все плитки обработаны, но Qwen не вернула распознанных надписей.') if calls_ok > 0 and not deduped else None)),
            'incomplete_reason': (f'Не обработаны OCR-плитки: {failed_tiles}' if failed_tiles else None),
        }
    except Exception as error:
        reason = str(error).strip() or error.__class__.__name__
        return [], {'available': False, 'complete': False, 'model': model, 'annotations': 0,
                    'tiles': len(tile_diagnostics) if 'tile_diagnostics' in locals() else 0,
                    'successful_tiles': calls_ok, 'tile_diagnostics': tile_diagnostics if 'tile_diagnostics' in locals() else [],
                    'error': reason[:220]}


def _semantic_error_hint(error: Exception, model: str) -> tuple[str, str]:
    """Return a user-facing diagnosis and a concrete corrective action."""
    message = str(error).strip() or error.__class__.__name__
    lower = message.lower()
    if 'urlopen error' in lower or 'connection refused' in lower or 'name or service not known' in lower or 'temporary failure in name resolution' in lower:
        return (
            f"Не удаётся подключиться к Ollama: {message[:180]}",
            "Проверьте, что контейнер Ollama запущен и адрес OLLAMA_CHAT_URL доступен из контейнера приложения."
        )
    if '404' in lower or 'not found' in lower or 'model' in lower and ('pull' in lower or 'missing' in lower):
        return (
            f"Модель {model} не найдена в Ollama: {message[:180]}",
            f"Выполните: docker compose exec ollama ollama pull {model} — затем перезапустите app."
        )
    if 'timed out' in lower or 'timeout' in lower or 'time-out' in lower:
        return (
            f"Qwen не успел обработать изображение: {message[:180]}",
            "Успешные плитки сохраняются в .checkpoints. Повторите обработку того же задания: будут запрошены только неготовые плитки. Если тайм-ауты повторяются, проверьте журнал Ollama и фактическую загрузку GPU."
        )
    if 'json' in lower or 'routes' in lower or 'полилини' in lower:
        return (
            f"Ollama ответила, но формат ответа Qwen не удалось разобрать: {message[:180]}",
            "Проверьте версию Ollama и тег QWEN_MODEL; в диагностике graph.json сохранена причина ответа."
        )
    return (f"Ошибка Qwen/Ollama: {message[:200]}", "Проверьте Ollama, доступность модели и журнал контейнера ollama.")


def _qwen_semantic_routes(image_path: str, original_width: int, original_height: int, checkpoint_dir: str | Path | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Trace pipe centre-lines tile-by-tile so a small model does not need to parse a full sheet at once."""
    url = os.getenv('OLLAMA_CHAT_URL', 'http://127.0.0.1:11434/api/chat').strip()
    model = os.getenv('QWEN_MODEL', 'qwen3-vl:4b-instruct').strip()
    raw_count = rejected_low_confidence = rejected_invalid = 0
    rejected_out_of_bounds_routes = 0
    tile_diagnostics: list[dict[str, Any]] = []
    try:
        max_edge = max(1024, int(os.getenv('QWEN_PIPE_MAX_IMAGE_EDGE', '1280')))
        timeout = max(20.0, min(180.0, float(os.getenv('QWEN_PIPE_TRACE_TIMEOUT', '105'))))
        max_output_tokens = max(384, min(2048, int(os.getenv('QWEN_PIPE_MAX_TOKENS', '1024'))))
        retry_budget_per_tile = max(0, min(2, int(os.getenv('QWEN_TILE_RETRY_BUDGET', '0'))))
        image_sha256 = _sha256_file(image_path)
        normalized = os.getenv('QWEN_PIPE_NORMALIZED_COORDS', '0') == '1'
        grid = max(1, min(2, int(os.getenv('QWEN_PIPE_TILE_GRID', '2'))))
        upscale = max(1.0, min(2.5, float(os.getenv('QWEN_PIPE_UPSCALE', '1.0'))))
        overlap = max(0.05, min(0.25, float(os.getenv('QWEN_PIPE_TILE_OVERLAP', '0.14'))))
        with Image.open(image_path) as source:
            original = ImageOps.exif_transpose(source).convert('RGB')
        original_width, original_height = original.size
        if original_width < 640 or original_height < 480:
            grid = 1
        min_confidence = float(os.getenv('QWEN_PIPE_MIN_CONFIDENCE', '35'))
        result: list[dict[str, Any]] = []
        total_tiles = grid * grid
        _progress('PIPE', f'Pipe tracing started: {total_tiles} tiles ({grid}x{grid}); retry_budget_per_tile={retry_budget_per_tile}')
        for row in range(grid):
            core_top = round(row * original_height / grid)
            core_bottom = round((row + 1) * original_height / grid)
            for col in range(grid):
                core_left = round(col * original_width / grid)
                core_right = round((col + 1) * original_width / grid)
                core_w, core_h = core_right - core_left, core_bottom - core_top
                pad_x, pad_y = round(core_w * overlap / 2), round(core_h * overlap / 2)
                left, top = max(0, core_left - pad_x), max(0, core_top - pad_y)
                right, bottom = min(original_width, core_right + pad_x), min(original_height, core_bottom + pad_y)
                crop = original.crop((left, top, right, bottom))
                requested_scale = min(upscale, max_edge / max(crop.size))
                crop_scale = requested_scale if requested_scale > 1.001 else 1.0
                if crop_scale > 1.001:
                    crop = crop.resize((max(1, round(crop.width * crop_scale)), max(1, round(crop.height * crop_scale))), Image.Resampling.LANCZOS)
                sent_scale = min(1.0, max_edge / max(crop.size))
                sent_width, sent_height = max(1, round(crop.width * sent_scale)), max(1, round(crop.height * sent_scale))
                tile_index = row * grid + col + 1
                prompt = (
                    'Найди на фрагменте длинные прямые штрихи, из которых нарисована основная трасса схемы. '
                    'Для каждого видимого прямого участка укажи два конца. Можно вернуть один уверенно видимый участок, даже если продолжение трубы неясно. '
                    'На повороте закончи один отрезок и начни другой. При разрыве штриха оставь разрыв. '
                    'Игнорируй надписи, короткие засечки, условные знаки и рамку листа. '
                    'Пустой routes допустим, если на фрагменте нет ни одного видимого участка трассы. '
                    f'Координаты — пиксели изображения {sent_width}x{sent_height}; начало (0,0) слева сверху. '
                    'Каждый routes[i].points содержит два конца одного видимого отрезка [[x1,y1],[x2,y2]]. '
                    'Сначала перечисли самые длинные видимые отрезки. Максимум 64 отрезка. '
                    f'ВАЖНО: каждая координата ОБЯЗАНА находиться внутри изображения: 0<=x<{sent_width}, 0<=y<{sent_height}. '
                    'Не используй координаты исходного листа, миллиметры, проценты или координаты больше размера фрагмента. '
                    'Если путь нельзя уверенно описать координатами внутри этих границ, не возвращай его. '
                    'Ответ — объект с массивом routes. Каждая запись содержит id, points и confidence от 0 до 100. '
                    'Верни только JSON без текста и без объяснений.'
                )
                if normalized:
                    prompt = prompt.replace(
                        f'Координаты — пиксели изображения {sent_width}x{sent_height}; начало (0,0) слева сверху.',
                        'Координаты нормализованы 0..1000 по каждой оси; начало (0,0) слева сверху.'
                    ).replace(
                        f'0<=x<{sent_width}, 0<=y<{sent_height}.',
                        '0<=x<=1000, 0<=y<=1000. Правый нижний угол (1000,1000).'
                    ).replace(
                        'Не используй координаты исходного листа, миллиметры, проценты или координаты больше размера фрагмента.',
                        'Не используй пиксели, координаты исходного листа, миллиметры или проценты.'
                    )
                diag: dict[str, Any] = {
                    'tile': tile_index, 'row': row + 1, 'column': col + 1,
                    'core': {'x': core_left, 'y': core_top, 'w': core_w, 'h': core_h},
                    'crop': {'x': left, 'y': top, 'w': right - left, 'h': bottom - top},
                    'sent_image': {'w': sent_width, 'h': sent_height},
                    'coordinate_contract': 'normalized-0-1000' if normalized else 'pixel coordinates strictly inside sent_image; out-of-bounds route is rejected',
                }
                checkpoint_settings = {
                    'prompt_version': 8,
                    'coordinate_contract': 'normalized-0-1000' if normalized else 'strict-sent-image-bounds-v1',
                    'model': model, 'grid': grid,
                    'core': [core_left, core_top, core_right, core_bottom],
                    'crop': [left, top, right, bottom], 'upscale': upscale,
                    'overlap': overlap, 'max_edge': max_edge,
                    'max_output_tokens': max_output_tokens, 'min_confidence': min_confidence,
                }
                checkpoint_signature = _tile_checkpoint_signature(image_sha256, 'pipe', tile_index, checkpoint_settings)
                cached = _load_tile_checkpoint(checkpoint_dir, 'pipe', tile_index, checkpoint_signature)
                if cached is not None and cached['items']:
                    cached_routes = cached['items']
                    result.extend(cached_routes)
                    diag = dict(cached['diagnostics'])
                    diag.update({'tile': tile_index, 'tile_status': 'ok', 'resumed_from_checkpoint': True})
                    diag['accepted_routes'] = len(cached_routes)
                    tile_diagnostics.append(diag)
                    raw_count += int(diag.get('raw_routes', 0) or 0)
                    _progress('PIPE', f'Tile {tile_index}/{total_tiles} restored from checkpoint; routes={len(cached_routes)}')
                    continue
                reserve_seconds = max(120.0, min(240.0, float(os.getenv('QWEN_PIPE_EXPORT_RESERVE_SECONDS', '180'))))
                if not _analysis_has_qwen_budget(timeout, retry_budget_per_tile, reserve_seconds):
                    diag.update({
                        'tile_status': 'deferred',
                        'error': 'Отложено: оставлено время для построения графа и экспорта частичного результата.',
                        'attempts': 0,
                        'deferred_for_job_deadline': True,
                    })
                    tile_diagnostics.append(diag)
                    _progress('PIPE', f'Tile {tile_index}/{total_tiles} deferred to preserve time for graph export')
                    continue
                tile_retry_state = {'remaining': retry_budget_per_tile}
                route_item_start = len(result)
                tile_raw_before = raw_count
                tile_low_before = rejected_low_confidence
                tile_invalid_before = rejected_invalid
                tile_oob_before = rejected_out_of_bounds_routes
                tile_oob_examples: list[dict[str, Any]] = []
                tile_oob_count = 0
                _progress('PIPE', f'Tile {tile_index}/{total_tiles} started')
                try:
                    parsed, resize_scale, sent_size = _qwen_call_with_retry(
                        crop, prompt, url=url, model=model, timeout=timeout,
                        max_edge=max_edge, num_predict=max_output_tokens, diagnostics=diag,
                        format_schema=PIPE_RESPONSE_SCHEMA, retry_state=tile_retry_state,
                        stage='PIPE', tile_index=tile_index
                    )
                    sent_width, sent_height = int(sent_size[0]), int(sent_size[1])
                    diag['sent_image'] = {'w': sent_width, 'h': sent_height}
                    raw_routes = parsed.get('routes', parsed.get('pipes', parsed.get('pipe_routes', parsed.get('polylines', parsed.get('paths', parsed.get('traces', []))))))
                    if not isinstance(raw_routes, list):
                        if isinstance(raw_routes, dict):
                            raw_routes = list(raw_routes.values())
                        else:
                            raise ValueError('Qwen вернул JSON, но поле routes имеет неверный тип.')
                    if raw_routes and all((isinstance(pt, (list, tuple)) and len(pt) >= 2 and all(isinstance(v, (int, float)) for v in pt[:2])) or (isinstance(pt, dict) and 'x' in pt and 'y' in pt) for pt in raw_routes):
                        raw_routes = [{'id': 'P1', 'points': raw_routes}]
                    raw_count += len(raw_routes)
                    diag['raw_routes'] = len(raw_routes)
                    diag['possibly_capped_at_schema_limit'] = len(raw_routes) >= 64
                    accepted_before = len(result)
                    scale_x = (right - left - 1) / max(1, sent_width - 1)
                    scale_y = (bottom - top - 1) / max(1, sent_height - 1)
                    if not normalized:
                        scale_x = scale_y = 1 / (crop_scale * resize_scale)
                    core_rect = (float(core_left), float(core_top), float(core_right), float(core_bottom))
                    for raw_index, raw in enumerate(raw_routes[:64], 1):
                        if isinstance(raw, list):
                            raw = {'points': raw}
                        if not isinstance(raw, dict):
                            rejected_invalid += 1
                            continue
                        points_raw = raw.get('points') or raw.get('vertices') or raw.get('polyline') or raw.get('coordinates')
                        if not isinstance(points_raw, list) or len(points_raw) < 2:
                            rejected_invalid += 1
                            continue
                        confidence_supplied = 'confidence' in raw or 'score' in raw
                        try:
                            confidence = float(raw.get('confidence', raw.get('score', 60 if not confidence_supplied else 0)))
                        except (TypeError, ValueError):
                            confidence = 60.0 if not confidence_supplied else 0.0
                        if 0 <= confidence <= 1:
                            confidence *= 100
                        # Qwen is explicitly asked for coordinates in the exact image
                        # dimensions sent to Ollama. Never clamp wildly invalid model
                        # coordinates to the page edge: doing so turns hallucinated
                        # points such as y=4800 on a 480px tile into fake border pipes.
                        local_points: list[list[float]] = []
                        route_coordinate_error: str | None = None
                        route_min_x = route_min_y = float('inf')
                        route_max_x = route_max_y = float('-inf')
                        for point_index, pt in enumerate(points_raw[:64], 1):
                            try:
                                if isinstance(pt, dict):
                                    px, py = float(pt.get('x')), float(pt.get('y'))
                                elif isinstance(pt, (list, tuple)) and len(pt) >= 2:
                                    px, py = float(pt[0]), float(pt[1])
                                else:
                                    route_coordinate_error = 'invalid-point-shape'
                                    break
                            except (TypeError, ValueError):
                                route_coordinate_error = 'non-numeric-point'
                                break
                            if not math.isfinite(px) or not math.isfinite(py):
                                route_coordinate_error = 'non-finite-coordinate'
                                break
                            route_min_x, route_max_x = min(route_min_x, px), max(route_max_x, px)
                            route_min_y, route_max_y = min(route_min_y, py), max(route_max_y, py)
                            # Allow only tiny rounding noise (2px). Meaningful
                            # out-of-frame coordinates invalidate the entire route.
                            if normalized:
                                if not (0 <= px <= 1000 and 0 <= py <= 1000):
                                    route_coordinate_error = 'coordinate-out-of-sent-image-bounds'
                                    break
                                px, py = px * (sent_width - 1) / 1000, py * (sent_height - 1) / 1000
                            elif px < -2.0 or py < -2.0 or px > sent_width + 2.0 or py > sent_height + 2.0:
                                route_coordinate_error = 'coordinate-out-of-sent-image-bounds'
                                break
                            px = max(0.0, min(float(sent_width - 1), px))
                            py = max(0.0, min(float(sent_height - 1), py))
                            if not local_points or math.dist(local_points[-1], [px, py]) >= 2.0:
                                local_points.append([px, py])
                        if route_coordinate_error:
                            rejected_invalid += 1
                            if route_coordinate_error == 'coordinate-out-of-sent-image-bounds':
                                rejected_out_of_bounds_routes += 1
                                tile_oob_count += 1
                                if len(tile_oob_examples) < 5:
                                    tile_oob_examples.append({
                                        'route': str(raw.get('id') or raw_index)[:32],
                                        'point_index': point_index,
                                        'x_range': [round(route_min_x, 1), round(route_max_x, 1)] if math.isfinite(route_min_x) else None,
                                        'y_range': [round(route_min_y, 1), round(route_max_y, 1)] if math.isfinite(route_min_y) else None,
                                        'expected_bounds': {'x': [0, 1000 if normalized else sent_width - 1],
                                                            'y': [0, 1000 if normalized else sent_height - 1]},
                                    })
                            continue
                        if len(local_points) < 2:
                            rejected_invalid += 1
                            continue
                        mapped: list[list[float]] = []
                        for px, py in local_points:
                            gx, gy = left + px * scale_x, top + py * scale_y
                            # The local bounds check above should guarantee page
                            # bounds too. Keep a defensive check; only tolerate
                            # one-pixel arithmetic noise instead of edge-clamping.
                            if gx < -1.0 or gy < -1.0 or gx > original_width or gy > original_height:
                                route_coordinate_error = 'mapped-coordinate-out-of-page-bounds'
                                break
                            gx = max(0.0, min(float(original_width - 1), gx))
                            gy = max(0.0, min(float(original_height - 1), gy))
                            if not mapped or math.dist(mapped[-1], [gx, gy]) >= 2.0:
                                mapped.append([gx, gy])
                        if route_coordinate_error or len(mapped) < 2:
                            rejected_invalid += 1
                            continue
                        # The model sees overlap for context; export only this tile's non-overlap core.
                        fragments = _clip_polyline_to_rect(mapped, core_rect)
                        if not fragments:
                            rejected_invalid += 1
                            continue
                        if confidence < min_confidence:
                            rejected_low_confidence += 1
                            continue
                        for fragment_no, points in enumerate(fragments, 1):
                            length = sum(math.dist(points[i], points[i + 1]) for i in range(len(points) - 1))
                            if len(points) < 2 or length < max(12.0, min(original_width, original_height) * 0.01):
                                rejected_invalid += 1
                                continue
                            result.append({
                                'id': f'T{tile_index}-{str(raw.get("id") or raw_index)[:16]}-{fragment_no}',
                                'points': [[round(p[0], 1), round(p[1], 1)] for p in points],
                                'confidence': round(max(0.0, min(100.0, confidence)), 1),
                                'confidence_assumed': not confidence_supplied,
                                'needs_review': confidence < 60,
                                'source': 'qwen3-vl-semantic-tiled', 'tile': tile_index, 'include': True,
                            })
                    tile_routes = result[route_item_start:]
                    diag['accepted_routes'] = len(tile_routes)
                    diag['rejected_out_of_bounds_routes'] = tile_oob_count
                    if tile_oob_examples:
                        diag['out_of_bounds_route_examples'] = tile_oob_examples
                    diag['tile_status'] = 'ok'
                    if tile_routes:
                        _save_tile_checkpoint(checkpoint_dir, 'pipe', tile_index, checkpoint_signature, tile_routes, diag)
                except Exception as error:
                    del result[route_item_start:]
                    raw_count = tile_raw_before
                    rejected_low_confidence = tile_low_before
                    rejected_invalid = tile_invalid_before
                    rejected_out_of_bounds_routes = tile_oob_before
                    diag['tile_status'] = 'error'
                    diag['error'] = (str(error).strip() or error.__class__.__name__)[:180]
                    diag['attempts'] = int(diag.get('attempts', 1) or 1)
                tile_diagnostics.append(diag)
                if diag.get('tile_status') == 'ok':
                    _progress('PIPE', f'Tile {tile_index}/{total_tiles} completed; routes={diag.get("accepted_routes", 0)}; raw_routes={diag.get("raw_routes", 0)}')
                    if tile_oob_count:
                        _progress('PIPE', f'Tile {tile_index}: rejected {tile_oob_count} route(s) with coordinates outside sent image {sent_width}x{sent_height}')
                else:
                    _progress('PIPE', f'Tile {tile_index}/{total_tiles} failed: {diag.get("error", "unknown error")}')

        successful_tiles = sum(1 for item in tile_diagnostics if item.get('tile_status') == 'ok')
        failed_tiles = [int(item.get('tile', 0)) for item in tile_diagnostics if item.get('tile_status') != 'ok']
        complete = successful_tiles == total_tiles
        status = {
            'available': successful_tiles > 0, 'complete': complete, 'model': model,
            'routes': len(result), 'raw_routes': raw_count,
            'rejected_low_confidence': rejected_low_confidence, 'rejected_invalid': rejected_invalid,
            'rejected_out_of_bounds_routes': rejected_out_of_bounds_routes,
            'tiles': total_tiles, 'successful_tiles': successful_tiles, 'failed_tiles': failed_tiles,
            'truncated_tiles': sum(1 for item in tile_diagnostics if item.get('truncated')),
            'tile_diagnostics': tile_diagnostics,
            'error': None, 'hint': None,
            'image_size': {'width': original_width, 'height': original_height},
            'strategy': 'strictly bounded overlapping semantic tiles clipped to non-overlapping cores',
            'coordinate_contract': 'all Qwen points must be inside each tile sent to Ollama; invalid routes are rejected, never clamped to page borders',
            'incomplete_reason': (f'Не обработаны PIPE-плитки: {failed_tiles}' if failed_tiles else None),
        }
        if not result:
            if successful_tiles == 0 and tile_diagnostics:
                first_error = next((item.get('error') for item in tile_diagnostics if item.get('error')), 'Не удалось получить ответ от Ollama.')
                message, hint = _semantic_error_hint(RuntimeError(first_error), model)
                status['error'] = message[:260]
                status['hint'] = hint[:260]
            elif raw_count == 0 and successful_tiles:
                status['error'] = f'Qwen успешно обработала {successful_tiles}/{len(tile_diagnostics)} фрагментов, но вернула пустой список маршрутов.'
                status['hint'] = 'Промпт теперь запрашивает отдельные прямые отрезки, а не сложные полилинии. Если routes снова пусты, Qwen не распознаёт геометрию даже на уровне сегментов: нужно менять модель/визуальную предобработку, а не порог confidence.'
            elif rejected_out_of_bounds_routes:
                status['error'] = f'Qwen вернул {raw_count} маршрутов; {rejected_out_of_bounds_routes} отброшены из-за координат за пределами изображений фрагментов.'
                status['hint'] = 'Это предотвращает превращение невозможных координат (например, y=4800 на фрагменте высотой 480 px) в линии по краям страницы. Проверьте out_of_bounds_route_examples в semanticTrace.tile_diagnostics.'
            elif rejected_low_confidence:
                status['error'] = f'Qwen вернул маршруты, но все ниже порога уверенности {min_confidence:g}%. '
                status['hint'] = 'Проверьте координаты и confidence каждого фрагмента.'
            else:
                status['error'] = f'Qwen вернул {raw_count} элементов, но они не прошли проверку координат, границ фрагмента или длины.'
                status['hint'] = 'Откройте semanticTrace.tile_diagnostics и проверьте координаты каждого фрагмента.'
        return result, status
    except Exception as error:
        message, hint = _semantic_error_hint(error, model)
        return [], {
            'available': False, 'complete': False, 'model': model, 'routes': 0, 'raw_routes': raw_count,
            'rejected_low_confidence': rejected_low_confidence, 'rejected_invalid': rejected_invalid,
            'tiles': len(tile_diagnostics), 'successful_tiles': sum(1 for item in tile_diagnostics if item.get('tile_status') == 'ok'),
            'tile_diagnostics': tile_diagnostics,
            'error': message[:260], 'hint': hint[:260],
        }

def _boxes_overlap(a: dict[str, Any], b: dict[str, Any]) -> float:
    ax, ay, aw, ah = (float(a.get(k, 0)) for k in ('x', 'y', 'w', 'h'))
    bx, by, bw, bh = (float(b.get(k, 0)) for k in ('x', 'y', 'w', 'h'))
    ix = max(0.0, min(ax + aw, bx + bw) - max(ax, bx))
    iy = max(0.0, min(ay + ah, by + bh) - max(ay, by))
    intersection = ix * iy
    union = aw * ah + bw * bh - intersection
    return intersection / union if union > 0 else 0.0


def _read_rotated_dimensions(gray, pytesseract, output_type, existing, list_boxes):
    """Read inclined numeric dimensions and map their boxes to the source page."""
    height, width = gray.shape
    center = (width / 2, height / 2)
    candidates = []
    for angle in (-60, -35, 35, 60):
        transform = cv2.getRotationMatrix2D(center, angle, 1)
        cosine, sine = abs(transform[0, 0]), abs(transform[0, 1])
        out_w = math.ceil(width * cosine + height * sine)
        out_h = math.ceil(width * sine + height * cosine)
        transform[:, 2] += ((out_w - width) / 2, (out_h - height) / 2)
        rotated = cv2.warpAffine(gray, transform, (out_w, out_h), borderValue=255)
        try:
            data = pytesseract.image_to_data(
                Image.fromarray(rotated), lang='eng', config='--oem 1 --psm 11',
                output_type=output_type, timeout=5,
            )
        except RuntimeError:
            continue
        inverse = cv2.invertAffineTransform(transform)
        for i, raw in enumerate(data['text']):
            value = str(raw).strip()
            if not re.fullmatch(r'[1-9][0-9]{2,4}', value) or float(data['conf'][i]) < 70:
                continue
            x, y, w, h = (int(data[key][i]) for key in ('left', 'top', 'width', 'height'))
            if w < 10 or h < 6 or w < h * 1.3:
                continue
            corners = np.array([[x, y, 1], [x+w, y, 1], [x, y+h, 1], [x+w, y+h, 1]])
            mapped = corners @ inverse.T
            x0, y0 = mapped.min(axis=0)
            x1, y1 = mapped.max(axis=0)
            if x0 < 0 or y0 < 0 or x1 >= width or y1 >= height:
                continue
            cx, cy = (x0+x1)/2, (y0+y1)/2
            if any(b['x'] <= cx <= b['x'] + b['w'] and b['y'] <= cy <= b['y'] + b['h']
                   for b in list_boxes):
                continue
            box = {'x': x0, 'y': y0, 'w': x1-x0, 'h': y1-y0}
            candidates.append({
                'text': value, 'confidence': float(data['conf'][i]), 'bbox': box,
                'verified': False, 'include': False, 'geometry_exclude': False,
                'source': 'tesseract',
            })
    kept = []
    for item in sorted(candidates, key=lambda item: -item['confidence']):
        if any(_boxes_overlap(item['bbox'], old.get('bbox') or {}) >= 0.35
               for old in [*existing, *kept]):
            continue
        kept.append(item)
    return kept


def _retry_diameter_closeups(gray, pytesseract, items, qwen_status):
    """Retry numeric tokens that look like a diameter on an isolated crop."""
    if not qwen_status.get('available'):
        return 0
    timeout = 20.0
    url = os.getenv('OLLAMA_CHAT_URL', 'http://127.0.0.1:11434/api/chat').strip()
    model = qwen_status.get('model') or os.getenv('QWEN_MODEL', 'qwen3-vl:4b-instruct')
    height, width = gray.shape
    image = Image.fromarray(gray)
    candidates = [
        item for item in items
        if re.fullmatch(r'[0-9]{2,5}', item['text'])
        and item['confidence'] >= 55
        and 7 <= item['bbox']['h'] <= 44
    ]
    candidates.sort(key=lambda item: -item['confidence'])
    confirmed = calls = 0
    for item in candidates[:24]:
        if calls >= 4 or not _analysis_has_qwen_budget(timeout, 0, 20):
            break
        x, y, w, h = (item['bbox'][key] for key in ('x', 'y', 'w', 'h'))
        crop = image.crop((max(0, x - 5), max(0, y - 4), min(width, x + w + 5), min(height, y + h + 4)))
        crop = ImageOps.expand(crop.resize((crop.width * 8, crop.height * 8), Image.Resampling.BICUBIC),
                               border=20, fill=255)
        try:
            token = pytesseract.image_to_string(crop, lang='eng', config='--psm 8', timeout=3).strip()
        except RuntimeError:
            continue
        # Tesseract can split a handwritten diameter glyph into '@e'.
        # This is only a trigger for visual verification, not a diameter reading.
        match = re.fullmatch(r'(?:@e?|[Øø⌀]|DN)\s*([1-9][0-9]{0,3})', token, re.IGNORECASE)
        if not match:
            continue
        calls += 1
        try:
            result, _, _ = _qwen_call(
                crop.convert('RGB'),
                'Read only the single handwritten token in this crop. If an explicit diameter sign '
                '(slashed circle, DN or ДУ) precedes the digits, return {"text":"Ø25"} using the '
                'actual digits. Otherwise return {"text":""}. Do not infer a sign or a number.',
                url=url, model=model, timeout=timeout, max_edge=640, num_predict=128,
            )
        except (OSError, ValueError, RuntimeError) as error:
            _progress('OCR', f'Diameter close-up unavailable: {str(error)[:140]}')
            continue
        actual = re.fullmatch(r'(?:[Øø⌀]|DN|ДУ)\s*([1-9][0-9]{0,3})',
                              str(result.get('text') or '').strip(), re.IGNORECASE)
        if not actual or actual[1] != match[1]:
            continue
        item.update(text=f'Ø{actual[1]}', verified=True, include=True, ocr_agreed=True,
                    source='qwen-diameter-closeup')
        confirmed += 1
    return confirmed


def _vertical_diameter_ink_boxes(gray):
    """Propose upright glyphs near a long, nearly vertical ink stroke."""
    height, width = gray.shape
    support_ink = gray < 175
    slopes = np.array([-.16, -.08, 0, .08, .16])
    offsets = np.arange(-2, 3)
    found = []
    for threshold in (160, 185):
        _, labels, stats, _ = cv2.connectedComponentsWithStats(
            (gray < threshold).astype(np.uint8), connectivity=8,
        )
        for label_id, (x, y, w, h, area) in enumerate(stats[1:], 1):
            if not (7 <= w <= 20 and .6*w <= h <= 1.55*w and .25*w*h <= area <= .75*w*h):
                continue
            glyph = (labels[y:y+h, x:x+w] == label_id).astype(np.uint8)
            outside = np.pad(1-glyph, 1, constant_values=1)
            cv2.floodFill(outside, None, (0, 0), 0, flags=4)
            if not .06*w*h <= np.count_nonzero(outside) <= .42*w*h:
                continue
            ys = np.arange(max(0, y-32), min(height, y+32))
            if len(ys) < 48:
                continue
            nearby_x = np.arange(max(8, x-54), min(width-8, x+57))
            nearby_x = nearby_x[np.abs(nearby_x - (x+w/2)) >= 18]
            if not len(nearby_x):
                continue
            xs = np.rint(nearby_x[:, None, None] + slopes[None, :, None]*(ys-y)).astype(int)
            support = support_ink[ys[None, None, :, None], xs[..., None] + offsets].any(axis=-1)
            score = float(support.mean(axis=-1).max())
            if score >= .8:
                found.append((score, int(x), int(y), int(w), int(h)))

    kept = []
    for _, x, y, w, h in sorted(found, reverse=True):
        if any(math.dist((x+w/2, y+h/2), center) < 8 for center, _ in kept):
            continue
        box = {'x': max(0, x-7), 'y': max(0, y-3*h),
               'w': min(width, x+w+7)-max(0, x-7),
               'h': min(height, y+h+5)-max(0, y-3*h)}
        kept.append(((x+w/2, y+h/2), box))
    return [box for _, box in kept]


def _has_complete_vertical_diameter_ink(rotated):
    """Check a glyph-centered crop for a slash and two digit-sized ink groups."""
    pixels = np.asarray(rotated)
    glyph_h = rotated.height - 14
    glyph_w, remainder = divmod(rotated.width - 5, 4)
    if remainder or glyph_h < 7 or glyph_w < 9:
        return False

    xs = np.arange(5, 5 + glyph_w)
    slopes = np.arange(-.55, .56, .05)
    centers = 7 + glyph_h * np.arange(.36, .64, .04)
    ys = np.rint(centers[:, None, None] + slopes[None, :, None] * (xs - xs.mean())).astype(int)
    if ys.min() < 0 or ys.max() >= rotated.height:
        return False
    hits = pixels[ys, xs] < 185
    third = len(xs) // 3
    if not ((hits.mean(axis=-1) >= .9) & hits[..., third:-third].all(axis=-1)).any():
        return False

    _, _, stats, _ = cv2.connectedComponentsWithStats((pixels < 175).astype(np.uint8))
    groups = [
        x for x, y, w, h, area in stats[1:]
        if 5 + glyph_w - 3 <= x <= 5 + glyph_w * 2.7
        and x + w < rotated.width
        and 5 <= y <= 7 + glyph_h * .9 and y + h <= 7 + glyph_h * 1.65
        and .4 * glyph_h <= h <= 1.4 * glyph_h
        and .3 * glyph_h <= w <= 2 * glyph_h and area >= 10
    ]
    return len(groups) == 2 and max(groups) - min(groups) >= .5 * glyph_h


def _retry_vertical_diameter_labels(gray, items, qwen_status):
    """Retry narrow OCR boxes after rotating the annotation to horizontal."""
    if not qwen_status.get('available'):
        return 0
    diameter = re.compile(r'(?:[Øø⌀∅]|DN|ДУ)\s*([1-9][0-9]{0,3})', re.IGNORECASE)
    image = Image.fromarray(gray)
    candidates = []
    for item in items:
        if item.get('note_row') or item.get('verified'):
            continue
        box = item.get('bbox') or {}
        coords = [box.get(key) for key in ('x', 'y', 'w', 'h')]
        if not all(isinstance(value, (int, float)) and math.isfinite(value) for value in coords):
            continue
        x, y, w, h = coords
        if not (7 <= w <= 40 and 1.4*w <= h <= 90):
            continue
        token = str(item.get('text') or '').strip()
        marked = bool(re.match(r'^(?:[Øø⌀∅@]|DN|ДУ)', token, re.IGNORECASE))
        if not marked and not re.fullmatch(r'\?|[0-9]{2,4}', token):
            continue
        candidates.append((not marked, -float(item.get('confidence') or 0), item, (x, y, w, h)))

    ink_boxes = _vertical_diameter_ink_boxes(gray)
    occupied = [item.get('bbox') or {} for item in items
                if item.get('note_row') or (item.get('verified') and diameter.fullmatch(str(item.get('text') or '')))]
    for box in ink_boxes:
        if any(_boxes_overlap(box, other) >= .25 for other in occupied):
            continue
        item = {'bbox': box, 'confidence': 70.0}
        candidates.append((.5, 0, item, tuple(box[k] for k in ('x', 'y', 'w', 'h'))))

    url = os.getenv('OLLAMA_CHAT_URL', 'http://127.0.0.1:11434/api/chat').strip()
    model = qwen_status.get('model') or os.getenv('QWEN_MODEL', 'qwen3-vl:4b-instruct')
    timeout = 15
    calls = confirmed = contextual = 0
    context_candidates = []

    def record(item, digits, from_ink):
        nonlocal confirmed
        item.update(text=f'Ø{digits}', verified=True, include=True, ocr_agreed=True,
                    source='qwen-vertical-diameter')
        if from_ink:
            items.append(item)
        occupied.append(item['bbox'])
        confirmed += 1

    def read(crop, prompt, limit=12):
        nonlocal calls
        if calls >= limit or not _analysis_has_qwen_budget(timeout, 0, 20):
            return ''
        calls += 1
        try:
            result, _, _ = _qwen_call(crop.convert('RGB'), prompt, url=url, model=model,
                                      timeout=timeout, max_edge=640, num_predict=96)
            return str(result.get('text') or '').strip()
        except (OSError, ValueError, RuntimeError):
            return ''

    for priority, _, item, (x, y, w, h) in sorted(candidates, key=lambda row: row[:2])[:8]:
        if calls >= 12 or not _analysis_has_qwen_budget(timeout, 0, 20):
            break
        crop = image.crop((max(0, math.floor(x-3)), max(0, math.floor(y-3)),
                           min(image.width, math.ceil(x+w+3)), min(image.height, math.ceil(y+h+3))))
        if crop.width < 2 or crop.height < 2:
            continue
        for angle in ((270,) if priority == .5 else (270, 90)):
            rotated = crop.rotate(angle, expand=True)
            rotated = rotated.resize((rotated.width*4, rotated.height*4), Image.Resampling.BICUBIC)
            rotated = ImageOps.expand(rotated, border=16, fill=255)
            result = diameter.fullmatch(read(
                rotated,
                'Read only one handwritten diameter token that contains a visible diameter sign and digits. '
                'Return JSON with field "text". If the sign or any digit is unclear, use an empty string.',
            ))
            if not result:
                if priority == .5:
                    unpadded = image.crop((x, y, x + w, y + h)).rotate(270, expand=True)
                    if _has_complete_vertical_diameter_ink(unpadded):
                        context_candidates.append((item, unpadded))
                continue
            digits = read(
                ImageOps.autocontrast(rotated),
                'Read the digits immediately after the visible diameter sign. '
                'Return JSON with field "text" containing only those digits, or an empty string if unclear.',
            )
            if digits != result[1]:
                continue
            if any(_boxes_overlap(item['bbox'], other) >= .25 for other in occupied):
                break
            record(item, digits, priority == .5)
            break

    references = {}
    if context_candidates:
        for item in items:
            if not (item.get('verified') and item.get('include') and item.get('ocr_agreed')) or item.get('note_row'):
                continue
            match = diameter.fullmatch(str(item.get('text') or '').strip())
            box = item.get('bbox') or {}
            coords = [box.get(key) for key in ('x', 'y', 'w', 'h')]
            if not match or match[1] in references or not all(
                isinstance(value, (int, float)) and math.isfinite(value) for value in coords
            ):
                continue
            x, y, w, h = coords
            if min(w, h) < 6 or not (0 <= x < x+w <= image.width and 0 <= y < y+h <= image.height):
                continue
            sample = image.crop((x, y, x+w, y+h))
            if h >= 1.4*w:
                if item.get('source') != 'qwen-vertical-diameter':
                    continue
                sample = sample.rotate(270, expand=True)
            references[match[1]] = sample
            if len(references) == 2:
                break

    prompt = (
        'Read only the bottom image marked TARGET. The top images show handwriting examples from the same sheet. '
        'Do not copy their values. Return JSON with field "text". If TARGET has a visible diameter sign '
        'followed by legible digits, return the sign and digits. Otherwise return an empty string.'
    )
    if references:
        for item, crop in context_candidates[:2]:
            if any(_boxes_overlap(item['bbox'], other) >= .25 for other in occupied):
                continue
            readings = []
            for target in (crop, ImageOps.autocontrast(crop)):
                panel = Image.new('RGB', (410, 390), 'white')
                draw = ImageDraw.Draw(panel)
                rows = [(f'Reference: diameter {value}', sample) for value, sample in references.items()]
                for row, (caption, sample) in enumerate(rows + [('TARGET', target)]):
                    draw.text((10, row*130+6), caption, fill='black')
                    enlarged = sample.resize((sample.width*4, sample.height*4), Image.Resampling.BICUBIC)
                    panel.paste(ImageOps.contain(enlarged, (280, 100)).convert('RGB'), (12, row*130+24))
                match = diameter.fullmatch(read(panel, prompt, limit=16))
                if not match or len(match[1]) != 2:
                    break
                readings.append(match[1])
            if len(readings) == 2 and readings[0] == readings[1]:
                record(item, readings[0], True)
                contextual += 1

    _progress('OCR', f'Vertical diameters: ink_boxes={len(ink_boxes)}, candidates={len(candidates)}, '
                     f'calls={calls}, confirmed={confirmed}, context_candidates={len(context_candidates)}, '
                     f'context_confirmed={contextual}')
    return confirmed


def _slanted_diameter_ink_boxes(gray):
    """Find a tall slashed ring followed by two rising handwritten ink groups."""
    _, marks, stats, _ = cv2.connectedComponentsWithStats(
        (gray < 170).astype(np.uint8), connectivity=8,
    )
    parts = stats[1:]
    found = []
    for mark_id, (x, y, w, h, _) in enumerate(parts, 1):
        if not (10 <= w <= 27 and 20 <= h <= 44 and 1.42*w <= h <= 2.4*w):
            continue
        glyph = (marks[y:y+h, x:x+w] == mark_id).astype(np.uint8)
        outside = np.pad(1-glyph, 1, constant_values=1)
        cv2.floodFill(outside, None, (0, 0), 0, flags=4)
        if np.count_nonzero(outside) < .08*w*h:
            continue
        ys = np.arange(h)
        centers = np.arange(w//4, w-w//4)
        slopes = np.array([-.22, -.12, 0, .12, .22])
        xs = np.rint(centers[:, None, None] + slopes[None, :, None]*(ys-(h-1)/2)).astype(int)
        valid = ((xs >= 1) & (xs < w-1)).all(axis=-1)
        hits = glyph[ys[None, None, :, None],
                     np.clip(xs[..., None] + np.arange(-1, 2), 0, w-1)].any(axis=-1)
        if not (valid & (hits.mean(axis=-1) >= .8) &
                (hits[..., h//3:2*h//3].mean(axis=-1) >= .85)).any():
            continue

        dx = parts[:, 0] + parts[:, 2]/2 - (x+w/2)
        dy = parts[:, 1] + parts[:, 3]/2 - (y+h/2)
        candidates = np.flatnonzero(
            (parts[:, 2] >= max(6, .35*w)) & (parts[:, 2] <= 1.35*w) &
            (parts[:, 3] >= max(10, .30*h)) & (parts[:, 3] <= .95*h) &
            (dx >= .8*w) & (dx <= 3.35*w) & (dy >= -1.65*h) & (dy <= -.05*h)
        )
        pairs = [(first, second) for first in candidates for second in candidates
                 if dx[second]-dx[first] >= .6*w and abs(dy[second]/dx[second]-dy[first]/dx[first]) < .45]
        if not pairs:
            continue
        first, second = min(pairs, key=lambda pair: abs(dy[pair[1]]/dx[pair[1]]-dy[pair[0]]/dx[pair[0]]))
        x0 = max(0, min(x, parts[first, 0], parts[second, 0])-4)
        y0 = max(0, min(y, parts[first, 1], parts[second, 1])-4)
        x1 = min(gray.shape[1], max(x+w, *(parts[i, 0]+parts[i, 2] for i in (first, second)))+4)
        y1 = min(gray.shape[0], max(y+h, *(parts[i, 1]+parts[i, 3] for i in (first, second)))+4)
        box = dict(zip(('x', 'y', 'w', 'h'), map(int, (x0, y0, x1-x0, y1-y0))))
        angle = math.degrees(math.atan2(dy[second], dx[second]))
        found.append((box, angle))
    return found


def _retry_slanted_diameter_labels(gray, items, qwen_status):
    if not qwen_status.get('available'):
        return
    image = Image.fromarray(gray)
    diameter = re.compile(r'[Øø⌀∅ΦφФф]\s*([1-9][0-9]{0,2})')
    # Prioritize the most clearly slanted labels within the limited OCR budget.
    candidates = sorted(
        _slanted_diameter_ink_boxes(gray),
        key=lambda candidate: abs(candidate[1]),
        reverse=True,
    )
    occupied = [item.get('bbox') or {} for item in items if item.get('verified')
                and diameter.fullmatch(str(item.get('text') or '').strip())]
    note_boxes = [item.get('bbox') or {} for item in items if item.get('note_row')]
    url = os.getenv('OLLAMA_CHAT_URL', 'http://127.0.0.1:11434/api/chat').strip()
    model = qwen_status.get('model') or os.getenv('QWEN_MODEL', 'qwen3-vl:4b-instruct')
    timeout = 15
    max_calls = 9
    calls = confirmed = fallback_confirmed = 0
    retry_without_autocontrast = []
    diameter_prompt = (
        'Read one handwritten diameter annotation. Return JSON with field "text" containing the visible '
        'sign and digits, or an empty string if unclear. Do not infer digits.'
    )
    digits_prompt = (
        'Transcribe the two handwritten digits in this crop. Return JSON with field "text" containing '
        'only the digits. If either digit is unclear, return an empty string. Do not guess.'
    )

    def read_crop(crop, rotation, prompt):
        nonlocal calls
        view = ImageOps.expand(crop, border=10, fill='white')
        view = view.rotate(rotation, expand=True, fillcolor='white', resample=Image.Resampling.BICUBIC)
        view = view.resize((view.width*4, view.height*4), Image.Resampling.BICUBIC)
        calls += 1
        try:
            result, _, _ = _qwen_call(
                view.convert('RGB'), prompt,
                url=url, model=model, timeout=timeout, max_edge=640, num_predict=96,
            )
        except (OSError, ValueError, RuntimeError):
            return ''
        return str(result.get('text') or '').strip()

    def confirm(box, value):
        nonlocal confirmed
        items.append({
            'bbox': box, 'text': f'Ø{value}', 'confidence': 70.0,
            'verified': True, 'include': True, 'ocr_agreed': True,
            'source': 'qwen-slanted-diameter',
        })
        occupied.append(box)
        confirmed += 1

    for box, angle in candidates[:4]:
        x, y, w, h = (box[k] for k in ('x', 'y', 'w', 'h'))
        cx, cy = x+w/2, y+h/2
        if any(other.get('x', 0) <= cx < other.get('x', 0)+other.get('w', 0) and
               other.get('y', 0) <= cy < other.get('y', 0)+other.get('h', 0) for other in note_boxes):
            continue
        if any(_boxes_overlap(box, other) >= .25 for other in occupied):
            continue
        crop = image.crop((x, y, x+w, y+h))
        contrast_crop = ImageOps.autocontrast(crop)
        readings = []
        for rotation in (angle, angle-10, angle+8):
            if calls >= max_calls or not _analysis_has_qwen_budget(timeout, 0, 20):
                break
            match = diameter.fullmatch(read_crop(
                contrast_crop, rotation,
                'Read one handwritten diameter annotation. A circle crossed by a stroke may represent '
                'the diameter sign. Return JSON with field "text" containing the visible sign and digits, '
                'or an empty string if unclear. Do not infer digits.',
            ))
            if not match:
                continue
            readings.append(match[1])
            if len(set(readings)) > 1:
                break
            if len(readings) == 2:
                confirm(box, readings[0])
                break
        if not readings:
            retry_without_autocontrast.append((box, crop, angle))

    for box, crop, angle in retry_without_autocontrast:
        if calls+2 > max_calls or not _analysis_has_qwen_budget(2*timeout, 0, 20):
            break
        if any(_boxes_overlap(box, other) >= .25 for other in occupied):
            continue
        rotation = round(angle)-11
        match = diameter.fullmatch(read_crop(crop.convert('RGB'), rotation, diameter_prompt))
        if not match or len(match[1]) != 2:
            continue
        if not _analysis_has_qwen_budget(timeout, 0, 20):
            break
        # The detected label rises to the right of the diameter sign.
        digits = crop.crop((round(.31*crop.width), 0, crop.width, round(.71*crop.height)))
        if read_crop(digits.convert('RGB'), rotation, digits_prompt) == match[1]:
            confirm(box, match[1])
            fallback_confirmed += 1

    _progress('OCR', f'Slanted diameters: candidates={len(candidates)}, calls={calls}, '
                     f'confirmed={confirmed}, fallback_confirmed={fallback_confirmed}')


def _retry_length_rows_below_diameters(gray, items, qwen_status):
    """Recover a separate numeric line below a verified diameter for review."""
    diameters = [item for item in items if item.get('source') == 'qwen-diameter-closeup']
    if not diameters:
        return 0
    height, width = gray.shape
    image = Image.fromarray(gray)
    timeout = 20.0
    recovered = 0
    for diameter in diameters:
        if not _analysis_has_qwen_budget(timeout, 0, 20):
            break
        box = diameter['bbox']
        bottom = box['y'] + box['h']
        nearby = [
            item for item in items
            if item.get('source') == 'tesseract' and not item.get('verified')
            and re.fullmatch(r'[0-9bBsSoOzZIOl]{2,5}', item['text'])
            and not item['text'].isdigit()
            and 0 <= item['bbox']['y'] - bottom <= box['h']
            and item['bbox']['x'] < box['x'] + box['w']
            and item['bbox']['x'] + item['bbox']['w'] > box['x']
        ]
        if len(nearby) != 1:
            continue
        item = nearby[0]
        x, y, w, h = (item['bbox'][key] for key in ('x', 'y', 'w', 'h'))
        crop = image.crop((max(0, x - 5), max(bottom, y - 3),
                           min(width, x + w + 5), min(height, y + h + 3)))
        crop = ImageOps.expand(crop.resize((crop.width * 8, crop.height * 8), Image.Resampling.BICUBIC),
                               border=20, fill=255).convert('RGB')
        try:
            result, _, _ = _qwen_call(
                crop, 'Transcribe only the handwritten number in this crop. '
                'Return JSON with field "text" containing the exact digits, or an empty string '
                'if any digit is unclear or if the crop includes letters. Do not infer units.',
                url=os.getenv('OLLAMA_CHAT_URL', 'http://127.0.0.1:11434/api/chat').strip(),
                model=qwen_status.get('model') or os.getenv('QWEN_MODEL', 'qwen3-vl:4b-instruct'),
                timeout=timeout, max_edge=640, num_predict=128,
            )
        except (OSError, ValueError, RuntimeError) as error:
            _progress('OCR', f'Length close-up unavailable: {str(error)[:140]}')
            continue
        value = str(result.get('text') or '').strip()
        if re.fullmatch(r'[1-9][0-9]{1,4}', value):
            item.update(text=value, source='qwen-length-closeup', verified=False, include=False)
            recovered += 1
    return recovered


def ocr_annotations(
    image_path: str,
    gray: np.ndarray,
    checkpoint_dir: str | Path | None = None,
    *,
    diameter_gray: np.ndarray | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run local Qwen OCR first and Tesseract as a complementary local OCR channel.

    Cloud providers are deliberately not part of the normal reconstruction path.
    This keeps drawings on the customer's server and makes OCR behaviour repeatable.
    """
    h, w = gray.shape[:2]
    qwen_items: list[dict[str, Any]] = []
    qwen_status: dict[str, Any] = {
        'available': False, 'complete': False, 'skipped': False,
        'model': os.getenv('QWEN_MODEL', 'qwen3-vl:4b-instruct'),
        'provider': 'ollama-qwen', 'annotations': 0, 'tiles': 0,
        'successful_tiles': 0, 'failed_tiles': [],
    }

    _progress('OCR', f'Local Qwen3-VL OCR started: {qwen_status["model"]}')
    try:
        qwen_items, qwen_status = _qwen_annotations(
            image_path, w, h, checkpoint_dir=checkpoint_dir
        )
        qwen_status.setdefault('provider', 'ollama-qwen')
        _progress('OCR', f'Local Qwen3-VL OCR completed: annotations={len(qwen_items)}')
    except Exception as error:
        qwen_status.update({
            'available': False, 'complete': False, 'error': str(error)[:260],
            'tiles': max(1, int(qwen_status.get('tiles') or 1)),
            'successful_tiles': 0,
        })
        _progress('OCR', f'Local Qwen3-VL OCR failed; Tesseract will still run: {str(error)[:220]}')

    tesseract_items: list[dict[str, Any]] = []
    tesseract_error = None
    tesseract_languages: list[str] = []
    _progress('OCR', 'Local Tesseract OCR started (rus+eng)')
    try:
        import pytesseract
        from pytesseract import Output
        tesseract_languages = list(pytesseract.get_languages(config=''))
        if not {'rus', 'eng'}.issubset(set(tesseract_languages)):
            raise RuntimeError('Не установлены языки Tesseract rus и eng.')
        data = pytesseract.image_to_data(
            Image.fromarray(gray), lang='rus+eng', config='--oem 1 --psm 11', output_type=Output.DICT
        )
        for i, raw in enumerate(data.get('text', [])):
            text = re.sub(r'\s+', ' ', str(raw)).strip()
            try:
                confidence = float(data['conf'][i])
            except Exception:
                confidence = -1
            if not text or confidence < 20:
                continue
            x, y = int(data['left'][i]), int(data['top'][i])
            bw, bh = int(data['width'][i]), int(data['height'][i])
            if bw < 2 or bh < 2:
                continue
            box = {'x': x, 'y': y, 'w': bw, 'h': bh}
            cx, cy = x + bw / 2, y + bh / 2
            if any(_boxes_overlap(box, item['bbox']) >= 0.22 or (
                item.get('note_row') and item['bbox']['x'] <= cx <= item['bbox']['x'] + item['bbox']['w']
                and item['bbox']['y'] <= cy <= item['bbox']['y'] + item['bbox']['h']
            ) for item in qwen_items):
                continue
            # Scattered Tesseract tokens on a handwritten diagram are candidates,
            # even when the recognizer reports high confidence.
            if not any(character.isalnum() for character in text):
                continue
            tesseract_items.append({
                'id': f'T{len(tesseract_items) + 1}', 'text': text,
                'confidence': round(confidence, 1), 'bbox': box,
                'verified': False, 'include': False,
                'geometry_exclude': False,
                'source': 'tesseract',
            })
    except Exception as error:
        tesseract_error = str(error)[:180]
        _progress('OCR', f'Tesseract OCR unavailable: {tesseract_error}')

    if tesseract_error is None and min(gray.shape) >= 320 and int(gray.min()) < 220:
        list_boxes = [block['bbox'] for block in qwen_status.get('block_diagnostics', [])
                      if block.get('strategy') == 'numbered-left-margin-row-crops' and block.get('bbox')]
        try:
            tesseract_items.extend(_read_rotated_dimensions(
                gray, pytesseract, Output.DICT, qwen_items + tesseract_items, list_boxes,
            ))
        except Exception as error:
            _progress('OCR', f'Rotated dimension OCR unavailable: {str(error)[:180]}')

    if tesseract_error is None:
        count = _retry_diameter_closeups(gray, pytesseract, tesseract_items, qwen_status)
        if count:
            _progress('OCR', f'Diameter close-ups verified: {count}')
            lengths = _retry_length_rows_below_diameters(gray, tesseract_items, qwen_status)
            if lengths:
                _progress('OCR', f'Length close-ups recovered for review: {lengths}')

    _progress('OCR', f'Tesseract OCR completed: annotations={len(tesseract_items)}')
    items = qwen_items + tesseract_items
    # Keep the original grayscale tones for faint, narrow diameter strokes.
    source_gray = diameter_gray if diameter_gray is not None else gray
    _retry_vertical_diameter_labels(source_gray, items, qwen_status)
    _retry_slanted_diameter_labels(source_gray, items, qwen_status)
    for index, item in enumerate(items, 1):
        item['id'] = f'A{index}'
        recognized = str(item.get('text', ''))
        uncertain = '?' in recognized or re.search(r'\\[A-Za-z]+|[<>]', recognized)
        if uncertain or (item.get('source') == 'qwen3-vl-block' and not item.get('ocr_agreed')):
            item['verified'] = False
            item['include'] = False
    status = {
        'provider': 'local-qwen+tesseract',
        'qwen': qwen_status,
        'moss': {
            'available': False, 'complete': False, 'disabled': True,
            'provider': 'moss', 'annotations': 0, 'tiles': 0,
            'skip_reason': 'Cloud OCR отключён: используется локальный режим Qwen + Tesseract.',
        },
        'openrouter': {
            'available': False, 'complete': False, 'disabled': True,
            'provider': 'openrouter', 'annotations': 0, 'tiles': 0,
            'skip_reason': 'Cloud OCR отключён: используется локальный режим Qwen + Tesseract.',
        },
        'tesseract': {
            'available': tesseract_error is None,
            'complete': tesseract_error is None,
            'annotations': len(tesseract_items), 'languages': tesseract_languages,
            'error': tesseract_error,
        },
    }
    return items, status


def angle_deg(seg: tuple[float,float,float,float]) -> float:
    x1,y1,x2,y2 = seg
    return math.degrees(math.atan2(y2-y1, x2-x1)) % 180


def seg_length(seg: tuple[float,float,float,float]) -> float:
    return math.hypot(seg[2]-seg[0], seg[3]-seg[1])


def _sample_line_support(ink_dilated: np.ndarray, x1: float, y1: float, x2: float, y2: float) -> float:
    h, w = ink_dilated.shape[:2]
    length = math.hypot(x2 - x1, y2 - y1)
    n = max(3, int(length / 2.0))
    xs = np.clip(np.rint(np.linspace(x1, x2, n)).astype(int), 0, w - 1)
    ys = np.clip(np.rint(np.linspace(y1, y2, n)).astype(int), 0, h - 1)
    return float(np.mean(ink_dilated[ys, xs] > 0))


def _same_ink_band(a: dict[str, Any], b: dict[str, Any], ink: np.ndarray,
                   origin: tuple[float, float], direction: tuple[float, float],
                   normal: tuple[float, float], overlap_interval: tuple[float, float]) -> bool:
    """True when both detections lie inside one continuous thick pen stroke."""
    ax, ay = origin
    ux, uy = direction
    nx, ny = normal
    lo, hi = overlap_interval
    if hi - lo < 8:
        return False
    # Perpendicular coordinate of B varies slightly when LSD/Hough disagree on angle.
    bx0 = (b['x1'] - ax) * nx + (b['y1'] - ay) * ny
    bx1 = (b['x2'] - ax) * nx + (b['y2'] - ay) * ny
    bp0 = (b['x1'] - ax) * ux + (b['y1'] - ay) * uy
    bp1 = (b['x2'] - ax) * ux + (b['y2'] - ay) * uy
    if abs(bp1 - bp0) < 1e-6:
        return False
    h, w = ink.shape[:2]
    samples = np.linspace(lo + 1, hi - 1, max(7, min(31, int((hi - lo) / 8))))
    valid_sections = 0
    for along in samples:
        fraction = max(0.0, min(1.0, (along - bp0) / (bp1 - bp0)))
        b_perp = bx0 + (bx1 - bx0) * fraction
        cross = np.linspace(0.0, b_perp, max(2, int(abs(b_perp)) + 1))
        xs = np.clip(np.rint(ax + ux * along + nx * cross).astype(int), 0, w - 1)
        ys = np.clip(np.rint(ay + uy * along + ny * cross).astype(int), 0, h - 1)
        occupied = ink[ys, xs] > 0
        # Detectors may sit one pixel outside either edge of the same thick
        # stroke. Ignore only those outer blanks; any blank *between* ink runs
        # is a real separation and protects two nearby parallel lines.
        hits = np.flatnonzero(occupied)
        if hits.size:
            first, last = int(hits[0]), int(hits[-1])
            if not np.any(~occupied[first:last + 1]):
                valid_sections += 1
    return valid_sections / max(1, len(samples)) >= 0.78


def _merge_aligned_duplicate(a: dict[str, Any], b: dict[str, Any], ink: np.ndarray,
                             ink_dilated: np.ndarray, continuity_gap: float,
                             offset_tolerance: float = 2.8) -> dict[str, Any] | None:
    """Merge repeated LSD/Hough detections without collapsing separate parallel lines."""
    angle_delta = abs(((a['angle'] - b['angle'] + 90) % 180) - 90)
    length_a = float(a.get('length') or math.hypot(a['x2'] - a['x1'], a['y2'] - a['y1']))
    length_b = float(b.get('length') or math.hypot(b['x2'] - b['x1'], b['y2'] - b['y1']))
    if length_a < 1 or length_b < 1:
        return None
    # Differentiate ordinary duplicate vectors from a short, noisy detector
    # fragment which follows the same continuous, thicker ink stroke.
    short_fragment = min(length_a, length_b) / max(length_a, length_b) < 0.35
    # Allow ordinary detector pairs a wider preliminary angle window.
    # A mismatch above 3 degrees is still rejected below unless the source
    # pixels prove that both paths belong to one continuous ink band.
    if angle_delta > (15.0 if short_fragment else 20.0):
        return None

    ax, ay = a['x1'], a['y1']
    dx, dy = a['x2'] - ax, a['y2'] - ay
    ux, uy = dx / length_a, dy / length_a
    nx, ny = -uy, ux
    amid_x, amid_y = (a['x1'] + a['x2']) / 2, (a['y1'] + a['y2']) / 2
    bmid_x, bmid_y = (b['x1'] + b['x2']) / 2, (b['y1'] + b['y2']) / 2
    offset = (bmid_x - amid_x) * nx + (bmid_y - amid_y) * ny

    def project(x: float, y: float) -> float:
        return (x - ax) * ux + (y - ay) * uy

    ai = sorted((project(a['x1'], a['y1']), project(a['x2'], a['y2'])))
    bi = sorted((project(b['x1'], b['y1']), project(b['x2'], b['y2'])))
    overlap_lo, overlap_hi = max(ai[0], bi[0]), min(ai[1], bi[1])
    overlap = max(0.0, overlap_hi - overlap_lo)
    short_length = min(length_a, length_b)
    overlap_ratio = overlap / max(short_length, 1.0)
    gap = max(0.0, max(ai[0], bi[0]) - min(ai[1], bi[1]))

    band_match = False
    if overlap >= max(8.0, short_length * 0.18):
        band_match = _same_ink_band(a, b, ink, (ax, ay), (ux, uy), (nx, ny), (overlap_lo, overlap_hi))
    # A small geometric offset alone is not enough: verify that the two
    # detector paths sit inside one uninterrupted pen stroke. This protects
    # close parallel lines separated by even a narrow white gap.
    if abs(offset) > min(1.2, offset_tolerance) and not band_match:
        return None
    if angle_delta > 3.0 and not band_match:
        return None

    connected = overlap_ratio >= 0.18
    if not connected and 0 < gap <= continuity_gap and abs(offset) <= offset_tolerance:
        left_end = ai[1] if ai[1] < bi[0] else bi[1]
        right_start = bi[0] if ai[1] < bi[0] else ai[0]
        mid_perp = offset * min(length_a, length_b) / max(min(length_a, length_b), 1.0)
        gx1, gy1 = ax + ux * left_end + nx * mid_perp, ay + uy * left_end + ny * mid_perp
        gx2, gy2 = ax + ux * right_start + nx * mid_perp, ay + uy * right_start + ny * mid_perp
        connected = _sample_line_support(ink_dilated, gx1, gy1, gx2, gy2) >= 0.42
    if not connected:
        return None

    lo, hi = min(ai[0], bi[0]), max(ai[1], bi[1])
    centre_offset = (offset * length_b) / (length_a + length_b)
    x1, y1 = ax + ux * lo + nx * centre_offset, ay + uy * lo + ny * centre_offset
    x2, y2 = ax + ux * hi + nx * centre_offset, ay + uy * hi + ny * centre_offset
    preferred = max((a, b), key=lambda item: (item.get('support', 0), item.get('source') == 'LSD'))
    merged = dict(preferred)
    merged.update({
        'x1': float(x1), 'y1': float(y1), 'x2': float(x2), 'y2': float(y2),
        'length': float(math.hypot(x2 - x1, y2 - y1)),
        'support': max(float(a.get('support', 0)), float(b.get('support', 0))),
        'angle': angle_deg((x1, y1, x2, y2)),
        'source': preferred.get('source', 'LSD'),
        'detectors': sorted(set((a.get('detectors') or [a.get('source')]) + (b.get('detectors') or [b.get('source')]))),
        'ocr_overlap': max(float(a.get('ocr_overlap', 0)), float(b.get('ocr_overlap', 0))),
        'suggested_role': 'text_or_dimension' if max(float(a.get('ocr_overlap', 0)), float(b.get('ocr_overlap', 0))) >= 0.16 and not (a.get('text_crossing') or b.get('text_crossing')) else 'line_candidate',
        'text_crossing': bool(a.get('text_crossing') or b.get('text_crossing')),
    })
    return merged


def _expanded_text_box(box: dict[str, Any]) -> tuple[float, float, float, float]:
    """Expand OCR boxes enough to cover handwriting ascenders, descenders and tails."""
    x, y, bw, bh = (float(box.get(key, 0)) for key in ('x', 'y', 'w', 'h'))
    pad_x = max(3.0, min(22.0, bw * 0.20))
    pad_y = max(3.0, min(18.0, bh * 0.50))
    return x - pad_x, y - pad_y, x + bw + pad_x, y + bh + pad_y


def _segment_text_box_metrics(seg: tuple[float, float, float, float], box: dict[str, Any],
                              ink_dilated: np.ndarray) -> tuple[float, bool]:
    """Measure segment overlap with a padded text box and detect a real through-line.

    A route crossing a label is preserved only when the source ink continues
    collinearly on both sides. A glyph/letter stroke that merely protrudes from
    an OCR box normally has support on one side only and is rejected.
    """
    x, y, bw, bh = (float(box.get(key, 0)) for key in ('x', 'y', 'w', 'h'))
    if bw <= 0 or bh <= 0:
        return 0.0, False
    left, top, right, bottom = _expanded_text_box(box)
    x1, y1, x2, y2 = map(float, seg)
    length = math.hypot(x2 - x1, y2 - y1)
    if length < 1:
        return 0.0, False

    count = max(11, min(121, int(length / 1.5) + 1))
    ts = np.linspace(0.0, 1.0, count)
    xs = x1 + (x2 - x1) * ts
    ys = y1 + (y2 - y1) * ts
    inside = (xs >= left) & (xs <= right) & (ys >= top) & (ys <= bottom)
    coverage = float(np.mean(inside))
    if coverage < 0.10:
        return coverage, False

    ux, uy = (x2 - x1) / length, (y2 - y1) / length
    corners = [(left, top), (right, top), (right, bottom), (left, bottom)]
    projections = [(cx - x1) * ux + (cy - y1) * uy for cx, cy in corners]
    lo, hi = min(projections), max(projections)
    h, w = ink_dilated.shape[:2]
    distances = np.linspace(2.0, max(7.0, min(20.0, math.hypot(bw, bh) * 0.32)), 9)

    def side_support(sign: float) -> float:
        hits = 0
        for distance in distances:
            along = (lo - distance) if sign < 0 else (hi + distance)
            px, py = x1 + ux * along, y1 + uy * along
            ix, iy = int(round(px)), int(round(py))
            supported = False
            # A compact 3x3 neighbourhood tolerates pen width without picking
            # up unrelated neighbouring handwriting strokes.
            for oy in range(-1, 2):
                for ox in range(-1, 2):
                    qx, qy = ix + ox, iy + oy
                    if 0 <= qx < w and 0 <= qy < h and ink_dilated[qy, qx] > 0:
                        supported = True
                        break
                if supported:
                    break
            hits += int(supported)
        return hits / len(distances)

    left_support = side_support(-1.0)
    right_support = side_support(1.0)
    through = (
        length >= max(42.0, math.hypot(bw, bh) * 1.45)
        and coverage >= 0.16
        and left_support >= 0.66
        and right_support >= 0.66
    )
    return coverage, through


def _segment_text_mask_metrics(seg: tuple[float, float, float, float], text_mask: np.ndarray,
                               ink_dilated: np.ndarray) -> tuple[float, bool]:
    """Measure overlap with the union of all OCR regions and detect a true through-line.

    This catches a handwritten word split into several OCR boxes. A candidate
    crossing the masked union is retained only when source ink is visible on
    both sides of the complete masked span; a glyph stroke normally has no such
    bilateral continuation.
    """
    x1, y1, x2, y2 = map(float, seg)
    length = math.hypot(x2 - x1, y2 - y1)
    if length < 1 or text_mask.size == 0:
        return 0.0, False
    count = max(11, min(401, int(length / 1.25) + 1))
    ts = np.linspace(0.0, 1.0, count)
    xs = np.clip(np.rint(x1 + (x2 - x1) * ts).astype(int), 0, text_mask.shape[1] - 1)
    ys = np.clip(np.rint(y1 + (y2 - y1) * ts).astype(int), 0, text_mask.shape[0] - 1)
    inside = text_mask[ys, xs] > 0
    coverage = float(np.mean(inside))
    if coverage < 0.08:
        return coverage, False
    indices = np.flatnonzero(inside)
    if not len(indices):
        return coverage, False
    first_s = float(ts[indices[0]] * length)
    last_s = float(ts[indices[-1]] * length)
    masked_span = max(0.0, last_s - first_s)
    if first_s < 3.0 or (length - last_s) < 3.0 or length < max(36.0, masked_span + 12.0):
        return coverage, False

    ux, uy = (x2 - x1) / length, (y2 - y1) / length
    h, w = ink_dilated.shape[:2]
    distances = np.linspace(1.0, min(8.0, max(3.0, masked_span * 0.12)), 7)

    def support_at_boundary(boundary_s: float, sign: float) -> float:
        hits = 0
        for distance in distances:
            along = boundary_s + sign * distance
            px, py = x1 + ux * along, y1 + uy * along
            ix, iy = int(round(px)), int(round(py))
            supported = False
            for oy in range(-1, 2):
                for ox in range(-1, 2):
                    qx, qy = ix + ox, iy + oy
                    if 0 <= qx < w and 0 <= qy < h and ink_dilated[qy, qx] > 0:
                        supported = True
                        break
                if supported:
                    break
            hits += int(supported)
        return hits / len(distances)

    left_support = support_at_boundary(first_s, -1.0)
    right_support = support_at_boundary(last_s, 1.0)
    through = left_support >= 0.67 and right_support >= 0.67
    return coverage, through


def _segment_inside_text_box(seg: tuple[float, float, float, float], box: dict[str, Any],
                             ink_dilated: np.ndarray) -> bool:
    """True for a text stroke; false for a pipe demonstrably continuing through text."""
    coverage, through = _segment_text_box_metrics(seg, box, ink_dilated)
    return coverage >= 0.16 and not through


def _confirmed_text_boxes(annotations: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Build a conservative geometry mask from source-aware OCR evidence.

    The previous policy masked every Tesseract candidate, including low-score
    noise. On the user's saved job that removed 64.1% of all source ink and cut
    the primary graph from 531 edges (verified-only comparison) to 172. Keep
    dense note-row boxes because they were found by a dedicated block detector;
    keep Qwen tile boxes from confidence 25 upward. Unverified Tesseract
    candidates remain available for review and do not mask source linework.
    """
    boxes: list[dict[str, Any]] = []
    for item in annotations or []:
        box = item.get('bbox')
        if not isinstance(box, dict) or not all(key in box for key in ('x', 'y', 'w', 'h')):
            continue
        try:
            width = float(box.get('w', 0) or 0)
            height = float(box.get('h', 0) or 0)
            confidence = float(item.get('confidence', 0) or 0)
        except (TypeError, ValueError):
            continue
        if width < 2 or height < 2:
            continue
        source = str(item.get('source') or '')
        if source == 'qwen3-vl-block':
            eligible = True  # Dedicated numbered-note row: preserve its ink as text.
        elif source == 'qwen3-vl':
            eligible = bool(item.get('verified')) or confidence >= 25.0
        elif source in {'tesseract', 'tesseract-tile'}:
            eligible = bool(item.get('verified'))
        elif source in {'openrouter-vision-ocr', 'moss-vl-ocr'}:
            eligible = bool(item.get('verified')) or confidence >= 40.0
        else:
            # Backward compatibility for explicitly supplied/manual masks.
            eligible = bool(item.get('geometry_exclude') or item.get('verified') or confidence >= 55.0)
        if eligible:
            boxes.append(box)
    return boxes


def _text_region_mask(shape: tuple[int, int], annotations: list[dict[str, Any]] | None) -> np.ndarray:
    """Raster mask of expanded OCR regions; retained as an inspectable diagnostic."""
    height, width = shape
    mask = np.zeros((height, width), dtype=np.uint8)
    for box in _confirmed_text_boxes(annotations):
        left, top, right, bottom = _expanded_text_box(box)
        x1 = max(0, int(math.floor(left)))
        y1 = max(0, int(math.floor(top)))
        x2 = min(width - 1, int(math.ceil(right)))
        y2 = min(height - 1, int(math.ceil(bottom)))
        if x2 >= x1 and y2 >= y1:
            cv2.rectangle(mask, (x1, y1), (x2, y2), 255, -1)
    return mask


def _semantic_route_text_mask(shape: tuple[int, int],
                              annotations: list[dict[str, Any]] | None) -> np.ndarray:
    """Add weak Tesseract boxes only to Qwen-route validation.

    The general OCR mask stays conservative so uncertain OCR cannot erase
    OpenCV linework. Semantic proposals need the extra guard because ink
    support alone cannot distinguish a pipe from strokes in a handwritten list.
    """
    height, width = shape
    mask = _text_region_mask(shape, annotations)

    for item in annotations or []:
        if str(item.get('source') or '') not in {'tesseract', 'tesseract-tile'}:
            continue
        if item.get('verified') is True:
            continue

        box = item.get('bbox')
        if not isinstance(box, dict):
            continue
        try:
            if float(box.get('w', 0) or 0) < 2 or float(box.get('h', 0) or 0) < 2:
                continue
            left, top, right, bottom = _expanded_text_box(box)
        except (TypeError, ValueError, KeyError):
            continue

        x1 = max(0, int(math.floor(left)))
        y1 = max(0, int(math.floor(top)))
        x2 = min(width - 1, int(math.ceil(right)))
        y2 = min(height - 1, int(math.ceil(bottom)))
        if x2 >= x1 and y2 >= y1:
            cv2.rectangle(mask, (x1, y1), (x2, y2), 255, -1)

    return mask


def _blue_callout_ring_boxes(bgr):
    """Vote for a circular outline even when the blue ink has small gaps."""
    height, width = bgr.shape[:2]
    blue, green, red = bgr.astype(np.int16).transpose(2, 0, 1)
    mask = ((blue-red >= 7) & (blue-green >= 2) & (red < 246)).astype(np.uint8)
    unit = max(.65, min(1.6, min(height, width) / 1238))
    tolerance = max(1, round(3 * unit))
    band = cv2.dilate(mask, np.ones((2*tolerance+1, 2*tolerance+1), np.uint8))
    angles = np.linspace(0, math.tau, 24, endpoint=False)
    proposals = []
    for radius in sorted({round(r*unit) for r in (10, 14, 18, 22, 26, 30)}):
        if 2*radius >= min(height, width):
            continue
        votes = np.zeros((height-2*radius, width-2*radius), dtype=np.uint8)
        for angle in angles:
            dx = radius + round(radius * math.cos(angle))
            dy = radius + round(radius * math.sin(angle))
            votes += band[dy:dy+votes.shape[0], dx:dx+votes.shape[1]]
        for _ in range(12):
            iy, ix = np.unravel_index(votes.argmax(), votes.shape)
            score = int(votes[iy, ix])
            if score < 19:
                break
            proposals.append((int(ix), int(iy), 2*radius, 2*radius, score/24))
            votes[max(0,iy-radius):iy+radius+1, max(0,ix-radius):ix+radius+1] = 0

    boxes = []
    for box in sorted(proposals, key=lambda b: (b[4], b[2]), reverse=True):
        x, y, w, h, _ = box
        center = (x+w/2, y+h/2)
        if any(math.dist(center, (bx+bw/2, by+bh/2)) <= max(w, bw)*.45
               for bx, by, bw, bh, _ in boxes):
            continue
        boxes.append(box)
    return boxes


def _callout_ring_boxes(bgr):
    """Find compact enclosed marks using contours of the scan ink."""
    height, width = bgr.shape[:2]
    ink = (bgr.min(axis=2) < 178).astype(np.uint8)
    closed = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    contours, hierarchy = cv2.findContours(closed, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    boxes = _blue_callout_ring_boxes(bgr)
    if hierarchy is None:
        return boxes
    limit = min(74, min(height, width) * .09)
    for contour, relation in zip(contours, hierarchy[0]):
        if relation[3] < 0:
            continue
        x, y, w, h = cv2.boundingRect(contour)
        if not (16 <= w <= limit and 16 <= h <= limit and .64 <= w/h <= 1.55):
            continue
        compactness = cv2.contourArea(contour) / (w*h)
        if .57 <= compactness <= .91:
            center = (x+w/2, y+h/2)
            if all(math.dist(center, (bx+bw/2, by+bh/2)) > max(w, bw)*.4
                   for bx, by, bw, bh, _ in boxes):
                boxes.append((x, y, w, h, compactness))
    return boxes


def _ring_leader_target(box, edges):
    """Follow an observed outward segment to an independently detected pipe."""
    x, y, w, h, _ = box
    center = (x+w/2, y+h/2)
    radius = max(w, h)/2
    pipes = []
    leaders = []
    blue_strokes = []
    for edge in edges:
        points = edge.get('geometry')
        if not points or len(points) != 2 or edge.get('ink_support', 0) < .9:
            continue
        a, b = points
        length = math.dist(a, b)
        if edge.get('cad_include') and length >= 25:
            pipes.append((edge['id'], a, b))
        if not 10 <= length <= radius * 4:
            continue
        is_blue_leader = edge.get('inkColor') == 'blue' and edge.get('cad_include') is False
        if is_blue_leader:
            blue_strokes.append((edge['id'], a, b))
        near, far = sorted(points, key=lambda point: math.dist(center, point))
        near_dist, far_dist = math.dist(center, near), math.dist(center, far)
        if .7*radius <= near_dist <= 1.45*radius and far_dist >= near_dist + .85*length:
            leaders.append((edge['id'], near, far, is_blue_leader))
    targets = []
    for leader_id, near, far, _ in leaders:
        direction = np.subtract(far, near)
        for pipe_id, a, b in pipes:
            if leader_id == pipe_id or _point_to_segment_distance(far, a, b) > 4:
                continue
            pipe_direction = np.subtract(b, a)
            cosine = abs(np.dot(direction, pipe_direction)) / (math.dist(near, far)*math.dist(a, b))
            if cosine < .94:
                targets.append(far)
    if targets:
        return targets[0] if all(math.dist(targets[0], target) <= 3 for target in targets) else None

    # A handwritten leader can turn before reaching a pipe end. Accept one
    # documented turn only, with both pieces present as blue non-pipe strokes.
    for leader_id, _, far, is_blue_leader in leaders:
        if not is_blue_leader:
            continue
        for stroke_id, a, b in blue_strokes:
            if stroke_id == leader_id or _point_to_segment_distance(far, a, b) > 2.5:
                continue
            for endpoint in (a, b):
                if math.dist(endpoint, far) < 5 or math.dist(center, endpoint) < math.dist(center, far) - radius * .25:
                    continue
                for _, start, end in pipes:
                    terminal = min((start, end), key=lambda point: math.dist(endpoint, point))
                    if math.dist(endpoint, terminal) <= 3:
                        targets.append(terminal)
    if targets and all(math.dist(targets[0], target) <= 3 for target in targets):
        return targets[0]
    return None


def _read_numbered_callouts(bgr, qwen_status, edges=(), diagnostics=None):
    if not qwen_status.get('available'):
        return []
    height, width = bgr.shape[:2]
    boxes = _callout_ring_boxes(bgr)
    proposals = [(box, _ring_leader_target(box, edges)) for box in boxes]
    proposals.sort(key=lambda item: (-item[0][4], item[1] is None, -item[0][2]*item[0][3]))
    markers, candidates = [], []
    for box, target in proposals[:6]:
        if not _analysis_has_qwen_budget(25.0, 0, 15):
            _progress('CAD', 'Remaining callout rings skipped: job time budget')
            break
        x, y, w, h, _ = box
        padding = max(5, round(max(w, h)*.2))
        left, top = max(0, x-padding), max(0, y-padding)
        right, bottom = min(width, x+w+padding), min(height, y+h+padding)
        crop = Image.fromarray(bgr[top:bottom, left:right, ::-1])
        crop = crop.resize((crop.width*6, crop.height*6), Image.Resampling.BICUBIC)
        try:
            result, _, _ = _qwen_call(
                crop,
                'Прочитай только цифру или число внутри рукописного круга. '
                'Верни JSON {"number":"цифры"}. Если числа нет или оно не читается, верни {"number":""}.',
                url=os.getenv('OLLAMA_CHAT_URL', 'http://127.0.0.1:11434/api/chat').strip(),
                model=qwen_status.get('model') or os.getenv('QWEN_MODEL', 'qwen3-vl:4b-instruct'),
                timeout=25.0, max_edge=640, num_predict=128,
            )
        except (OSError, ValueError, RuntimeError) as error:
            _progress('CAD', f'Callout number crop unavailable: {str(error)[:140]}')
            continue
        number = str(result.get('number', '')).strip()
        if not re.fullmatch(r'[1-9][0-9]{0,2}', number):
            continue
        marker = {'number': number, 'position': [x+w/2, y+h/2]}
        markers.append(marker)
        if target is not None:
            candidates.append({**marker, 'target': target})
    if diagnostics is not None:
        diagnostics.update(rings=len(boxes), markers=markers)
    _progress('CAD', f'Callout rings: detected={len(boxes)}, numbers={len(markers)}, linked={len(candidates)}')
    return candidates


def _ink_supported_route_gaps(bgr, edges):
    """Check the space between trimmed ends at an existing graph node."""
    height, width = bgr.shape[:2]
    ink = bgr.min(axis=2) < 150
    incident = {}
    for edge in edges:
        if not edge.get('cad_include') or edge.get('ink_support', 0) < .9:
            continue
        points = edge.get('raw_geometry') if edge.get('auto_joined_gap') else edge.get('geometry')
        if not points or len(points) < 2:
            continue
        for node, start, inside in ((edge.get('from'), points[0], points[1]),
                                    (edge.get('to'), points[-1], points[-2])):
            if node is not None and math.dist(start, inside) >= 20:
                incident.setdefault(node, []).append((edge['id'], start, inside, bool(edge.get('auto_joined_gap') and not edge.get('text_crossing'))))
    gaps = []
    for ends in incident.values():
        candidates = []
        for pair in ((a, b) for i, a in enumerate(ends) for b in ends[i+1:]):
            (first, a, inner_a, raw_first), (second, b, inner_b, raw_second) = pair
            span = np.subtract(b, a)
            length = math.hypot(*span)
            long_vertical = (18 < length <= 48 and raw_first and raw_second
                             and abs(span[0]) <= abs(span[1]) * .15)
            if first == second or (not 4 <= length <= 18 and not long_vertical):
                continue
            direction = span / length
            if (np.dot(np.subtract(a, inner_a), direction) < .96 * math.dist(a, inner_a)
                    or np.dot(np.subtract(inner_b, b), direction) < .96 * math.dist(b, inner_b)):
                continue
            samples = np.rint(np.linspace(a, b, math.ceil(length) + 1)).astype(int)
            if not all(2 <= x < width - 2 and 2 <= y < height - 2 for x, y in samples):
                continue
            support = [ink[y-2:y+3, x-2:x+3].any() for x, y in samples]
            if np.mean(support) < .88 or any(not any(support[i:i+2]) for i in range(len(support)-1)):
                continue
            if long_vertical and (
                np.mean(support) < .98 or
                abs(a[0] - inner_a[0]) > abs(a[1] - inner_a[1]) * .15 or
                abs(b[0] - inner_b[0]) > abs(b[1] - inner_b[1]) * .15
            ):
                continue
            candidate = {'edgeIds': [first, second], 'points': [a, b]}
            if long_vertical:
                candidate['kind'] = 'vertical-raw-continuation'
            candidates.append(candidate)
        if len(candidates) == 1:
            gaps.extend(candidates)
    return gaps


def _ink_supported_route_detours(bgr, edges, gaps):
    """Find a raster-supported bend replacing the unsupported start of a long straight edge."""
    if not gaps:
        return []
    ink = bgr.min(axis=2) < 150
    height, width = ink.shape
    scale = min(height, width) / 906
    radius = max(1, round(2 * scale))
    short_edges, long_edges, by_id = [], [], {}
    for edge in edges:
        raw = edge.get('raw_geometry') or edge.get('geometry')
        if not raw or len(raw) != 2 or edge.get('text_crossing') or edge.get('ocr_overlap', 0) > 0:
            continue
        a, b = np.asarray(raw, dtype=float)
        length = math.dist(a, b)
        by_id[edge['id']] = (a, b)
        if edge.get('cad_reason') == 'isolated-stroke-review' and edge.get('ink_support', 0) >= .98:
            if 25 * scale <= length <= 65 * scale:
                short_edges.append((edge['id'], a, b))
        if edge.get('cad_include') and edge.get('auto_joined_gap') and length >= 140 * scale:
            long_edges.append((edge['id'], a, b))

    def support(a, b):
        samples = np.rint(np.linspace(a, b, math.ceil(math.dist(a, b)) + 1)).astype(int)
        return sum(ink[max(0, y-radius):y+radius+1, max(0, x-radius):x+radius+1].any()
                   for x, y in samples) / len(samples)

    proposals = []
    for gap in gaps:
        if gap.get('kind') == 'vertical-raw-continuation':
            continue
        tail = by_id.get(gap['edgeIds'][1])
        if tail is None:
            continue
        a, b = sorted(tail, key=lambda p: math.dist(p, gap['points'][1]))
        direction = (b-a) / math.dist(a,b)
        candidates = []
        for short_id, x, y in short_edges:
            c, d = sorted((x, y), key=lambda p: math.dist(p, b))
            bridge = math.dist(b, c)
            if not 22 * scale <= bridge <= 60 * scale or (c-b) @ direction < .96 * bridge:
                continue
            if support(b, c) < .98 or support(c, d) < .98:
                continue
            for line_id, x, y in long_edges:
                if line_id in gap['edgeIds']:
                    continue
                lo, hi = sorted((x, y), key=lambda p: float(p @ (d-c)))
                v = hi-lo
                length = math.dist(lo, hi)
                if math.dist(lo, b) > 60 * scale or v @ (d-c) < .96 * length * math.dist(c, d):
                    continue
                offset = float((d-lo) @ v / (length*length))
                joint = lo + offset*v
                if not .25 < offset < .7 or math.dist(joint, d) > 2 * scale:
                    continue
                if support(d, hi) < .98 or support(lo, joint) > .7:
                    continue
                candidates.append({
                    'gapEdgeIds': gap['edgeIds'], 'shortEdgeId': short_id,
                    'replacedEdgeId': line_id,
                    'points': [p.round(2).tolist() for p in (b, c, d, hi)],
                })
        if len(candidates) == 1:
            proposals.extend(candidates)
    return [proposal for proposal in proposals if sum(
        item['replacedEdgeId'] == proposal['replacedEdgeId'] for item in proposals
    ) == 1]


def _ink_supported_detour_dimension_spans(bgr, edges, gaps, detours):
    """Propose dimension endpoints at transverse marks on a recovered bend."""
    if not detours:
        return []
    height, width = bgr.shape[:2]
    scale = min(height, width) / 906
    solid = bgr.min(axis=2) < 150
    ink = solid.copy()
    ink[1:, :] |= solid[:-1, :]
    ink[:-1, :] |= solid[1:, :]
    ink[:, 1:] |= solid[:, :-1]
    ink[:, :-1] |= solid[:, 1:]
    by_pair = {tuple(gap['edgeIds']): gap for gap in gaps}
    angles = np.radians(np.arange(40, 141, 5))
    distances = np.arange(4, 13) * scale
    fragments = []
    for edge in edges:
        if (edge.get('cad_reason') != 'isolated-stroke-review' or edge.get('ink_support', 0) < .9
                or edge.get('text_crossing') or edge.get('ocr_overlap', 0) > 0):
            continue
        raw = edge.get('raw_geometry') or edge.get('geometry')
        if raw and len(raw) == 2 and 8*scale <= math.dist(*raw) <= 30*scale:
            fragments.append(np.asarray(raw, dtype=float))

    def hits(start, end):
        direction = end-start
        length = math.hypot(*direction)
        if length < 1:
            return []
        direction /= length
        normal = np.array([-direction[1], direction[0]])
        offsets = (np.cos(angles)[:, None]*direction + np.sin(angles)[:, None]*normal)
        arms = offsets[:, None, :] * distances[None, :, None]
        out = []
        for t in np.arange(0, length+scale*.25, scale):
            center = start + t*direction
            probes = center + np.arange(-4, 5)[:, None]*normal*scale
            coords = np.rint(
                probes[:, None, None, None, :] + np.array([-1, 1])[None, None, :, None, None] *
                arms[None, :, None, :, :]
            ).astype(int)
            xs, ys = coords[..., 0], coords[..., 1]
            inside = (xs >= 0) & (xs < width) & (ys >= 0) & (ys < height)
            sampled = ink[ys.clip(0, height-1), xs.clip(0, width-1)] & inside
            score = float(sampled.mean(axis=-1).min(axis=-1).max())
            out.append((score, center, direction))
        return out

    def unique_mark(candidates):
        if not candidates:
            return None
        best = max(candidates, key=lambda mark: mark[0])
        if any(math.dist(best[1], mark[1]) > 7*scale for mark in candidates):
            return None
        return best[1]

    spans = []
    for detour in detours:
        gap = by_pair.get(tuple(detour['gapEdgeIds']))
        if gap is None:
            continue
        low = unique_mark([mark for mark in hits(*np.asarray(gap['points'], dtype=float)) if mark[0] >= .78])
        if low is None:
            continue
        _, c, d, end = np.asarray(detour['points'], dtype=float)
        before = d + (c-d)*(12*scale/math.dist(c,d))
        after = d + (end-d)*(12*scale/math.dist(d,end))
        candidates = []
        for score, center, direction in hits(before, d) + hits(d, after):
            if score < 2/3:
                continue
            for p, q in fragments:
                v = q-p
                offset = float((center-p) @ v / (v @ v))
                if (.15 <= offset <= .85 and abs(v @ direction) <= .65*math.hypot(*v)
                        and math.dist(center, p+offset*v) <= 5*scale):
                    candidates.append((score, center, direction))
                    break
        high = unique_mark(candidates)
        if high is not None and math.dist(low, high) >= 45*scale:
            spans.append({'gapEdgeIds': detour['gapEdgeIds'],
                          'a': low.round(2).tolist(), 'b': high.round(2).tolist()})
    return spans


def _recover_detour_length_proposals(bgr, spans, annotations, document_model, qwen_status):
    """Offer an OCR-confirmed number for a raster span, pending operator review."""
    if not spans or not qwen_status.get('available'):
        return
    gray = Image.fromarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY))
    scale = min(gray.size) / 906
    dimensions = document_model.setdefault('dimensions', [])
    url = os.getenv('OLLAMA_CHAT_URL', 'http://127.0.0.1:11434/api/chat')
    model = qwen_status.get('model') or os.getenv('QWEN_MODEL', 'qwen3-vl:4b-instruct')
    prompt = ('Copy the handwritten digits in the center in their physical order, left to right. '
              'Return JSON with field text containing only the digits. '
              'If unclear, return an empty string. Do not guess.')
    used = set()
    for span in spans[:3]:
        a, b = np.asarray([span['a'], span['b']], dtype=float)
        length = math.dist(a, b)
        if length < 45*scale:
            continue
        direction = (b-a)/length
        if not (.4 <= direction[0] <= .85 and direction[1] < -.45):
            continue
        normal = np.array([-direction[1], direction[0]])
        fragments = []
        for annotation in annotations:
            if annotation.get('source') not in ('tesseract', 'tesseract-tile') or annotation.get('note_row'):
                continue
            box = annotation.get('bbox') or {}
            x, y, w, h = (box.get(key) for key in ('x', 'y', 'w', 'h'))
            if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (x,y,w,h)):
                continue
            if not (12*scale <= w <= 32*scale and 8*scale <= h <= 24*scale):
                continue
            raw = str(annotation.get('text') or '').strip()
            if not re.fullmatch(r'[A-Za-zА-Яа-яЁё]{1,3}', raw):
                continue
            delta = np.array([x+w/2, y+h/2])-a
            if .19 <= delta @ direction / length <= .67 and -27*scale <= delta @ normal <= -8*scale:
                fragments.append((annotation, x,y,w,h))
        if len(fragments) != 1:
            continue
        annotation, x,y,w,h = fragments[0]
        anchor_id = str(annotation.get('id') or '')
        if not anchor_id or anchor_id in used:
            continue
        if not _analysis_has_qwen_budget(60, 0, 10):
            break
        crop_box = (round(x-4*scale), round(y-22*scale), round(x+w+3*scale), round(y+h-scale))
        if crop_box[0] < 0 or crop_box[1] < 0 or crop_box[2] > gray.width or crop_box[3] > gray.height:
            continue
        crop = ImageOps.autocontrast(gray.crop(crop_box))
        skew = int(round(math.degrees(math.atan2(direction[1], direction[0]))/5)*5)
        readings = []
        for angle in (skew+10, skew):
            view = ImageOps.expand(crop, border=6, fill=255).rotate(
                angle, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=255).convert('RGB')
            view = view.resize((view.width*6, view.height*6), Image.Resampling.BICUBIC)
            try:
                result, _, _ = _qwen_call(view, prompt, url=url, model=model,
                                          timeout=30, max_edge=640, num_predict=96)
            except (OSError, ValueError, RuntimeError):
                break
            readings.append(str(result.get('text') or '').strip())
        if len(readings) != 2 or readings[0] != readings[1] or not re.fullmatch(r'[1-9]\d{3}', readings[0]):
            continue
        value = readings[0]
        x0,y0,x1,y1 = crop_box
        dimensions.append({
            'id': f'D_detour_length_{x0}_{y0}', 'kind': 'length', 'state': 'review',
            'rawText': value, 'value': int(value), 'unit': 'mm',
            'bbox': {'x': x0, 'y': y0, 'w': x1-x0, 'h': y1-y0},
            'sourceAnnotationId': anchor_id, 'source': 'qwen-detour-length-proposal',
            'candidateSpan': {'a': span['a'], 'b': span['b']},
        })
        used.add(anchor_id)
    _progress('OCR', f'Detour dimension proposals: spans={len(spans)}, confirmed_readings={len(used)}')


def _recover_blue_terminal_dimensions(bgr, edges, annotations, document_model):
    """Recover a diagonal span from a visible blue tick to the end of its ink."""
    blue, green, red = bgr.astype(np.int16).transpose(2, 0, 1)
    ink = (blue - red > 12) & (blue - green > 4)
    height, width = ink.shape
    annotation_by_id = {item.get('id'): item for item in annotations}

    def hit(x, y, radius):
        x, y = round(x), round(y)
        return bool(
            radius <= x < width - radius and radius <= y < height - radius
            and ink[y-radius:y+radius+1, x-radius:x+radius+1].any()
        )

    for dimension in document_model.get('dimensions', []):
        label = annotation_by_id.get(dimension.get('sourceAnnotationId'), {})
        if (dimension.get('kind') != 'length' or dimension.get('state') != 'review'
                or dimension.get('targetId') or not label.get('verified')
                or dimension.get('confidence', 0) < .75
                or not re.fullmatch(r'[1-9][0-9]{2,4}', str(dimension.get('rawText', '')))):
            continue
        box = label.get('bbox') or {}
        if not all(isinstance(box.get(key), (int, float)) for key in ('x', 'y', 'w', 'h')):
            continue
        w, h = box['w'], box['h']
        if not 16 <= w <= 180 or not .9 * w <= h <= 1.8 * w:
            continue
        center_x, center_y = box['x'] + w/2, box['y'] + h/2
        spans = []
        for edge in edges:
            if edge.get('inkColor') != 'blue' or edge.get('ink_support', 0) < .95:
                continue
            points = edge.get('geometry') or []
            if len(points) != 2:
                continue
            lower, start = sorted(points, key=lambda point: -point[1])
            x, y = start
            dx, dy = x - lower[0], lower[1] - y
            if (dx < .5 * w or not .65 * dx <= dy <= 1.5 * dx
                    or not .55*w <= center_x-x <= 1.15*w
                    or abs(center_y-y) > .25*h):
                continue
            # A transverse tick anchors the lower end of the dimension.
            if not all(hit(x + n*.7, y + n*.7, 1) for n in (-3, 3)):
                continue
            fits = []
            for slope in np.arange(dy/dx - .1, dy/dx + .42, .02):
                samples = [hit(x+step, y-step*slope, 1) for step in range(round(w*.95))]
                gaps = [step for step in range(round(w*.48), len(samples)-5)
                        if not any(samples[step:step+5])]
                if not gaps:
                    continue
                stop = gaps[0]
                if not .52*w <= stop <= .75*w or sum(samples[:stop]) < .97*stop:
                    continue
                fits.append((sum(hit(x+step, y-step*slope, 0) for step in range(stop)), stop, slope))
            if fits:
                # Close slopes can describe the same stroke. Spread in the
                # endpoints means the crop did not establish one clear span.
                best_support = max(score for score, _, _ in fits)
                ends = [(x+stop-1, y-(stop-1)*slope)
                        for score, stop, slope in fits if score >= best_support - 1]
                if max(math.dist(ends[0], end) for end in ends) <= 5:
                    spans.append([start, np.median(ends, axis=0).round(2).tolist()])
        if len(spans) == 1:
            dimension['rasterSpan'] = {'a': spans[0][0], 'b': spans[0][1]}


def _recover_linked_length_from_leader(bgr, annotations, document_model):
    """Use a short leader and continuous raster ink to recover an unplaced length."""
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    ink = cv2.erode(gray, np.ones((3, 3), dtype=np.uint8)) < 125
    height, width = ink.shape
    labels = {str(item.get('id')): item for item in annotations}
    dimensions = document_model.get('dimensions', [])
    recovered = []
    for dimension in dimensions:
        raw = str(dimension.get('rawText', ''))
        label = labels.get(str(dimension.get('sourceAnnotationId')), {})
        if (dimension.get('kind') != 'length' or dimension.get('state') != 'primary'
                or not dimension.get('targetId') or dimension.get('a') or dimension.get('b')
                or label.get('noteRow') or not re.fullmatch(r'[1-9][0-9]{2,4}', raw)
                or dimension.get('value') != int(raw)):
            continue
        box = dimension.get('bbox') or {}
        values = [box.get(key) for key in ('x', 'y', 'w', 'h')]
        if not all(isinstance(value, (int, float)) and math.isfinite(value) for value in values):
            continue
        x, y, w, h = map(round, values)
        if not (16 <= w <= 100 and 10 <= h <= 55 and w >= 1.4 * h):
            continue

        # A near-vertical leader must touch the ink of the span below the label.
        xs = np.arange(max(4, x - 3*w), min(width - 4, x + 3*w))
        if not len(xs):
            continue
        fits = []
        for leader_x in range(max(x, int(xs[0])), min(x+w, int(xs[-1])+1)):
            for leader_y in range(max(6, y+h), min(height, y+h+max(8, h//2)+1)):
                if ink[leader_y-6:leader_y, leader_x].sum() < 5:
                    continue
                center = leader_x - xs[0]
                for slope in np.arange(-.23, .231, .01):
                    ys = np.rint(leader_y + slope*(xs-leader_x)).astype(int)
                    valid = (ys >= 10) & (ys < height - 10)
                    row = valid & ink[np.clip(ys, 0, height-1), xs]
                    if not row[center]:
                        continue
                    a = b = center
                    while a > 0 and row[a-1]:
                        a -= 1
                    while b+1 < len(row) and row[b+1]:
                        b += 1
                    if a == 0 or b == len(row)-1 or b-a < w*1.6 or min(center-a, b-center) < w*.22:
                        continue
                    if not all(ink[ys[i]-10:ys[i]+11, xs[i]-4:xs[i]+5].sum() >= 17 for i in (a, b)):
                        continue
                    fits.append((b-a, (int(xs[a]), int(ys[a])), (int(xs[b]), int(ys[b]))))
        if not fits:
            continue
        length, a, b = max(fits)
        if any(math.dist(a, other_a) > 5 or math.dist(b, other_b) > 5
               for size, other_a, other_b in fits if size >= length - 3):
            continue
        if any(math.dist(a, old_a) <= 5 and math.dist(b, old_b) <= 5 for old_a, old_b in recovered):
            continue
        # Duplicate OCR boxes can disagree on the digits while only one box
        # aligns with the leader. Use a stronger reading only when it is unique.
        stronger_readings = {}
        if dimension.get('confidence', 0) < .72:
            for other in dimensions:
                other_text = str(other.get('rawText', ''))
                other_label = labels.get(str(other.get('sourceAnnotationId')), {})
                if (other is dimension or other.get('kind') != 'length'
                        or other.get('state') != 'primary'
                        or other.get('targetId') != dimension['targetId']
                        or other.get('a') or other.get('b') or other_label.get('noteRow')
                        or other.get('confidence', 0) < .72
                        or not re.fullmatch(r'[1-9][0-9]{2,4}', other_text)
                        or other.get('value') != int(other_text)):
                    continue
                other_box = other.get('bbox') or {}
                values = [other_box.get(key) for key in ('x', 'y', 'w', 'h')]
                if not all(isinstance(value, (int, float)) and math.isfinite(value) for value in values):
                    continue
                ox, oy, ow, oh = values
                if ow <= 0 or oh <= 0:
                    continue
                overlap_w = max(0, min(x+w, ox+ow) - max(x, ox))
                overlap_h = max(0, min(y+h, oy+oh) - max(y, oy))
                if (overlap_w * overlap_h >= .15 * min(w*h, ow*oh)
                        and overlap_h >= .6 * min(h, oh)):
                    source_id = other.get('sourceAnnotationId')
                    source_ids = stronger_readings.setdefault(other_text, set())
                    if source_id is not None:
                        source_ids.add(str(source_id))
        if len(stronger_readings) > 1:
            continue
        if stronger_readings:
            reading, source_ids = stronger_readings.popitem()
            dimension.update(rawText=reading, text=reading, value=int(reading))
            dimension['additionalSourceAnnotationIds'] = sorted(source_ids)
        recovered.append((a, b))
        dimension['state'] = 'review'
        dimension['rasterSpan'] = {'a': list(a), 'b': list(b)}


def _recover_diagonal_length_closeups(bgr, edges, annotations, document_model, qwen_status):
    """Retry a clipped diagonal length after finding one supported alternative edge."""
    if not qwen_status.get('available'):
        return
    chat_url = os.getenv('OLLAMA_CHAT_URL', 'http://127.0.0.1:11434/api/chat').strip()
    if not chat_url.endswith('/api/chat'):
        return
    url = chat_url[:-len('/api/chat')] + '/api/generate'
    model = qwen_status.get('model') or os.getenv('QWEN_MODEL', 'qwen3-vl:4b-instruct')
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    ink = cv2.erode(gray, np.ones((5, 5), dtype=np.uint8)) < 145
    height, width = gray.shape
    labels = {str(item.get('id')): item for item in annotations}
    segments = {}
    for edge in edges:
        geometry = edge.get('geometry') or []
        if len(geometry) != 2:
            continue
        a, b = sorted(geometry)
        if b[0] > a[0]:
            segments[str(edge.get('id'))] = (np.asarray(a), np.asarray(b))

    def support(points):
        xs, ys = np.rint(points).astype(int).T
        if not ((xs >= 0) & (xs < width) & (ys >= 0) & (ys < height)).all():
            return None
        return float(ink[ys, xs].mean())

    attempts = 0
    for dimension in document_model.get('dimensions', []):
        target_id = str(dimension.get('targetId'))
        label = labels.get(str(dimension.get('sourceAnnotationId')), {})
        raw = str(dimension.get('rawText', ''))
        if (dimension.get('kind') != 'length' or dimension.get('state') != 'primary'
                or dimension.get('a') or dimension.get('b') or dimension.get('rasterSpan')
                or target_id not in segments or label.get('noteRow')
                or (re.fullmatch(r'[1-9][0-9]{2,4}', raw) and dimension.get('value') == int(raw))):
            continue
        box = dimension.get('bbox') or {}
        values = [box.get(key) for key in ('x', 'y', 'w', 'h')]
        if not all(isinstance(value, (int, float)) and math.isfinite(value) for value in values):
            continue
        x, y, w, h = values
        if not (16 <= w <= 55 and .7*w <= h <= 1.5*w):
            continue
        center = np.array([x+w/2, y+h/2])
        start, end = segments[target_id]
        dx, dy = end-start
        if not .65*dx <= -dy <= 1.5*dx:
            continue
        original_support = support(np.linspace(start, end, 100))
        if original_support is None or original_support > .8:
            continue
        candidates = []
        for edge_id, (a, b) in segments.items():
            if edge_id == target_id or math.dist(a, start) > 4:
                continue
            delta = b-a
            length = math.hypot(*delta)
            if not (2.5*w <= length <= 7*w and .65*delta[0] <= -delta[1] <= 1.5*delta[0]):
                continue
            direction = delta/length
            offset = center-a
            along = float(np.dot(offset, direction))
            across = float(direction[0]*offset[1] - direction[1]*offset[0])
            if not (.05*length <= along <= .5*length and .35*w <= across <= 1.8*w):
                continue
            body = support(np.linspace(a, b, 100))
            terminal = support(b + np.arange(-8, 0)[:, None]*direction)
            beyond = support(b + np.arange(6, 24)[:, None]*direction)
            if body is not None and terminal is not None and beyond is not None:
                if body >= .94 and terminal >= .75 and beyond <= .15:
                    candidates.append((edge_id, a, b, direction))
        if len(candidates) != 1:
            continue
        if attempts >= 2 or not _analysis_has_qwen_budget(20, 0, 5):
            break
        attempts += 1
        edge_id, a, b, direction = candidates[0]
        angle = math.degrees(math.atan2(direction[1], direction[0]))
        scale = 3
        matrix = cv2.getRotationMatrix2D(tuple(center), angle, scale)
        matrix[:, 2] += np.array([.95*w, .55*h])*scale-center
        crop = cv2.warpAffine(bgr, matrix, (round(4*w*scale), round(1.2*h*scale)),
                              borderMode=cv2.BORDER_CONSTANT, borderValue=(255, 255, 255))
        ok, png = cv2.imencode('.png', crop)
        if not ok:
            continue
        payload = {
            'model': model, 'stream': False,
            'prompt': 'Прочитай одно рукописное число на изображении. Ответь только цифрами. Если число неразборчиво, ответь НЕЧИТАЕМО.',
            'images': [base64.b64encode(png.tobytes()).decode('ascii')],
            'options': {'temperature': 0},
        }
        try:
            request = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                             headers={'Content-Type': 'application/json'})
            with urllib.request.urlopen(request, timeout=20) as response:
                reading = str(json.load(response).get('response', '')).strip()
        except (OSError, ValueError):
            continue
        if not re.fullmatch(r'[1-9][0-9]{2,4}', reading):
            continue
        dimension.update(state='review', targetId=edge_id, rawText=reading, text=reading,
                         value=int(reading), rasterSpan={'a': a.tolist(), 'b': b.tolist()})


def _propose_missing_diagonal_lengths(bgr, edges, document_model, qwen_status):
    """Propose a missing caption near a diagonal run ending in a horizontal turn."""
    if not qwen_status.get('available'):
        return
    dimensions = document_model.get('dimensions', [])
    used_edges = set()
    for item in dimensions:
        if item.get('kind') != 'length' or not item.get('targetId'):
            continue
        reading = str(item.get('rawText', ''))
        credible_primary = (
            item.get('state') == 'primary'
            and re.fullmatch(r'[1-9][0-9]{2,4}', reading)
            and item.get('value') == int(reading)
        )
        if (item.get('state') == 'confirmed' or credible_primary
                or item.get('rasterSpan') or item.get('candidateSpan')
                or (item.get('a') and item.get('b'))):
            used_edges.add(str(item['targetId']))
    segments = []
    for edge in edges:
        geometry = edge.get('geometry') or []
        if len(geometry) == 2:
            a, b = map(lambda point: np.asarray(point, dtype=float), sorted(geometry))
            segments.append((str(edge.get('id')), a, b))

    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    ink = cv2.erode(gray, np.ones((5, 5), dtype=np.uint8)) < 145
    height, width = gray.shape
    candidates = []
    for edge_id, a, b in segments:
        dx, dy = b-a
        length = math.hypot(dx, dy)
        if edge_id in used_edges or not (120 <= length <= 320 and .65*dx <= -dy <= 1.15*dx):
            continue
        if not any(other_id != edge_id and math.dist(b, start) <= 5
                   and end[0]-start[0] >= 24 and abs(end[1]-start[1]) <= .2*(end[0]-start[0])
                   for other_id, start, end in segments):
            continue
        xs, ys = np.rint(np.linspace(a, b, 100)).astype(int).T
        if not ((xs >= 0) & (xs < width) & (ys >= 0) & (ys < height)).all():
            continue
        support = float(ink[ys, xs].mean())
        if support >= .75:
            candidates.append((support, length, edge_id, a, b))

    def ink_fraction(points):
        xs, ys = np.rint(points).astype(int).T
        if not ((xs >= 0) & (xs < width) & (ys >= 0) & (ys < height)).all():
            return None
        return float(ink[ys, xs].mean())

    attempts = 0
    confirmation_attempted = False
    for support, length, edge_id, a, b in sorted(candidates, key=lambda item: (-item[0], -item[1], item[2])):
        if attempts >= 3 or not _analysis_has_qwen_budget(20, 0, 5):
            break
        direction = (b-a)/length
        normal = np.array([-direction[1], direction[0]])
        origin = a + length*(.05*direction + .13*normal)
        strip_w, strip_h = round(.46*length), round(.15*length)
        transform = np.vstack((direction, normal))
        matrix = 3*np.column_stack((transform, -transform@origin))
        crop = cv2.warpAffine(bgr, matrix, (3*strip_w, 3*strip_h),
                              borderMode=cv2.BORDER_CONSTANT, borderValue=(255, 255, 255))
        if (cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) < 145).mean() < .008:
            continue
        attempts += 1
        try:
            result, _, _ = _qwen_call(
                Image.fromarray(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)),
                'Transcribe the single isolated handwritten integer of three to five digits. '
                'Ignore decimal numbers. Do not join separate marks or guess digits. '
                'Return JSON with field "text" containing the exact digits or an empty string.',
                url=os.getenv('OLLAMA_CHAT_URL', 'http://127.0.0.1:11434/api/chat').strip(),
                model=qwen_status.get('model') or os.getenv('QWEN_MODEL', 'qwen3-vl:4b-instruct'),
                timeout=20, max_edge=640, num_predict=128,
            )
        except (OSError, ValueError, RuntimeError):
            continue
        reading = str(result.get('text') or '').strip()
        if not re.fullmatch(r'[1-9][0-9]{2,4}', reading):
            continue
        center = origin + .5*(strip_w*direction + strip_h*normal)
        if any(str(item.get('rawText', '')) == reading and isinstance(item.get('bbox'), dict)
               and all(isinstance(item['bbox'].get(k), (int, float)) for k in ('x', 'y'))
               and math.dist(center, [item['bbox']['x'], item['bbox']['y']]) <= .25*length
               for item in dimensions):
            continue
        span = {'a': a.tolist(), 'b': b.tolist()}
        confirmation = {}
        if support >= .85 and not confirmation_attempted and _analysis_has_qwen_budget(20, 0, 5):
            inside_a = ink_fraction(a + np.arange(3, 11)[:, None]*direction)
            inside_b = ink_fraction(b - np.arange(3, 11)[:, None]*direction)
            outside_a = ink_fraction(a - np.arange(6, 23)[:, None]*direction)
            outside_b = ink_fraction(b + np.arange(6, 23)[:, None]*direction)
            if (None not in (inside_a, inside_b, outside_a, outside_b)
                    and min(inside_a, inside_b) >= .6 and max(outside_a, outside_b) <= .15):
                confirmation_attempted = True
                crop_gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
                _, high_contrast = cv2.threshold(crop_gray, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
                try:
                    check, _, _ = _qwen_call(
                        Image.fromarray(high_contrast).convert('RGB'),
                        'Read the single handwritten integer. Return JSON with field "text". '
                        'Use an empty string if any digit is unclear or if there is more than one number.',
                        url=os.getenv('OLLAMA_CHAT_URL', 'http://127.0.0.1:11434/api/chat').strip(),
                        model=qwen_status.get('model') or os.getenv('QWEN_MODEL', 'qwen3-vl:4b-instruct'),
                        timeout=20, max_edge=640, num_predict=128,
                    )
                    if str(check.get('text') or '').strip() == reading:
                        confirmation = {'rasterSpan': span}
                except (OSError, ValueError, RuntimeError):
                    pass
        dimensions.append({
            'id': f'proposal_length_{edge_id}', 'kind': 'length', 'state': 'review',
            'targetId': edge_id, 'rawText': reading, 'text': reading, 'value': int(reading),
            'verified': False, 'include': False, 'source': 'qwen-diagonal-length-proposal',
            'bbox': {'x': float(center[0]-10), 'y': float(center[1]-8), 'w': 20, 'h': 16},
            'candidateSpan': span,
            **confirmation,
        })


def _long_trunk_ocr_guides(routes, width):
    """Use overlapping ink runs as OCR guides without altering CAD geometry."""
    strokes = []
    min_span = width * .18
    for route in routes:
        pts = route.get('points', [])
        if len(pts) != 2 or (route.get('ink_support') or 0) < .98:
            continue
        a, b = sorted(pts)
        span = b[0] - a[0]
        if span >= width * .04 and abs(b[1] - a[1]) <= span * .12:
            strokes.append((tuple(a), tuple(b)))
    direct = [stroke for stroke in strokes if stroke[1][0] - stroke[0][0] >= min_span]
    chained = []
    for a, b in strokes:
        slope = (b[1] - a[1]) / (b[0] - a[0])
        aligned = sorted((p, q) for p, q in strokes if all(
            abs(y - (a[1] + (x-a[0])*slope)) <= width * .004
            for x, y in (p, q)
        ))
        left, right = a, b
        for _ in aligned:
            previous = (left, right)
            for p, q in aligned:
                if min(right[0], q[0]) - max(left[0], p[0]) < width * .007:
                    continue
                if p[0] < left[0]:
                    left = p
                if q[0] > right[0]:
                    right = q
            if (left, right) == previous:
                break
        if (right[0] - left[0] >= min_span and (left, right) != (a, b)
                and (left, right) not in direct and (left, right) not in chained):
            chained.append((left, right))
    return direct, chained


def _long_trunk_length_boxes(gray, routes):
    _, _, stats, _ = cv2.connectedComponentsWithStats(
        (np.asarray(gray) < 155).astype(np.uint8), connectivity=8)
    width, height = gray.size
    glyphs = []
    for x, y, w, h, area in stats[1:]:
        if (height * .007 <= h <= height * .023 and
                .35 * h <= w <= 2.2 * h and area >= .09 * w * h):
            glyphs.append(tuple(map(int, (x, y, w, h))))
    direct, chained = _long_trunk_ocr_guides(routes, width)
    boxes = {}
    for priority, ((ax, ay), (bx, by)) in [
        *((0, guide) for guide in direct),
        *((1, guide) for guide in chained),
    ]:
        span = bx - ax
        for seed in glyphs:
            x, y, w, h = seed
            if not ax <= x <= bx or not height * .022 <= ay + (x-ax)*(by-ay)/span - (y+h) <= height * .06:
                continue
            row = sorted(g for g in glyphs if x <= g[0] < min(bx, x + height*.12)
                         and abs(g[1]+g[3]/2 - (y+h/2)) <= height*.01)
            run = [seed]
            for g in row:
                prev = run[-1]
                gap = g[0] - (prev[0]+prev[2])
                if g[0] <= prev[0] or gap < -2:
                    continue
                if gap > height*.012:
                    break
                run.append(g)
            if len(run) != 5:
                continue
            left, top = x, min(g[1] for g in run)
            right, bottom = max(g[0]+g[2] for g in run), max(g[1]+g[3] for g in run)
            if right-left >= 3*(bottom-top):
                box = (max(0, left-5), max(0, top-5), min(width, right+5), min(height, bottom+5))
                boxes.setdefault(box, priority)
    return sorted(boxes, key=lambda b: (boxes[b], b[1], b[0]))

def _recover_long_trunk_lengths(bgr, routes, annotations, document_model, qwen_status):
    """Recover a long dimension label for review without assigning its endpoints."""
    if not qwen_status.get('available'):
        return
    gray = Image.fromarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY))
    boxes = _long_trunk_length_boxes(gray, routes)
    dimensions = document_model.setdefault('dimensions', [])
    labels = document_model.setdefault('labels', [])
    existing = [item.get('bbox') for item in annotations
                if item.get('bbox') and (item.get('note_row') or
                    re.fullmatch(r'[1-9][0-9]{4}', str(item.get('text') or '').strip()))]
    existing.extend(item['bbox'] for item in dimensions if item.get('bbox') and
                    re.fullmatch(r'[1-9][0-9]{4}', str(item.get('rawText') or '').strip()))
    existing.extend(block['bbox'] for block in (qwen_status.get('block_diagnostics') or [])
                    if block.get('bbox') and block.get('strategy') == 'numbered-left-margin-row-crops')
    prompt = ('Read one handwritten dimension. Return JSON with field "text" containing '
              'only visible digits, or an empty string if unclear. Do not guess.')
    url = os.getenv('OLLAMA_CHAT_URL', 'http://127.0.0.1:11434/api/chat')
    model = qwen_status.get('model') or os.getenv('QWEN_MODEL', 'qwen3-vl:4b-instruct')
    attempts = accepted = 0
    for x0, y0, x1, y1 in boxes:
        box = {'x': x0, 'y': y0, 'w': x1-x0, 'h': y1-y0}
        if any(_boxes_overlap(box, other) >= .35 for other in existing):
            continue
        if attempts >= 3 or not _analysis_has_qwen_budget(30, 0, 20):
            break
        attempts += 1
        crop = gray.crop((x0, y0, x1, y1))
        readings = []
        for view in (crop, ImageOps.autocontrast(crop)):
            if not _analysis_has_qwen_budget(15, 0, 10):
                break
            view = ImageOps.expand(view, border=10, fill=255).convert('RGB')
            view = view.resize((view.width*4, view.height*4), Image.Resampling.BICUBIC)
            try:
                result, _, _ = _qwen_call(view, prompt, url=url, model=model,
                                         timeout=15, max_edge=640, num_predict=96)
            except (OSError, ValueError, RuntimeError):
                break
            reading = str(result.get('text') or '').strip()
            if not re.fullmatch(r'[1-9][0-9]{4}', reading):
                break
            readings.append(reading)
        if len(readings) != 2 or readings[0] != readings[1]:
            continue
        value = readings[0]
        source = 'qwen-long-trunk-length'
        annotation_id = f'A_trunk_length_{x0}_{y0}'
        dimension_id = f'D_trunk_length_{x0}_{y0}'
        annotations.append({'id': annotation_id, 'text': value, 'bbox': box, 'source': source,
                            'verified': True, 'ocr_agreed': True, 'include': False, 'confidence': 70.0})
        labels.append({'id': annotation_id, 'text': value, 'bbox': box, 'source': source,
                       'state': 'review', 'role': 'dimension_value', 'targetId': dimension_id,
                       'ocrAgreed': True, 'confidence': .7})
        dimensions.append({'id': dimension_id, 'kind': 'length', 'state': 'review', 'bbox': box,
                           'value': int(value), 'rawText': value, 'text': value, 'targetId': None,
                           'sourceAnnotationId': annotation_id, 'source': source, 'confidence': .7})
        existing.append(box)
        accepted += 1
    _progress('OCR', f'Long trunk dimensions: candidates={len(boxes)}, attempts={attempts}, confirmed={accepted}')


def _diagonal_ink_length_crops(gray, routes):
    """Locate four-digit labels beside a long diagonal with independent ink support."""
    scale = min(gray.size) / 1305
    strokes = []
    for route in routes:
        pts = route.get('points', [])
        if len(pts) != 2 or (route.get('ink_support') or 0) < .98 or route.get('branch_candidate') is True:
            continue
        a, b = map(np.array, sorted(pts))
        dx, dy = b-a
        length = math.hypot(dx, dy)
        if length >= 58*scale and dx*.45 <= abs(dy) <= dx*1.8:
            strokes.append((a, b, length))
    claimed = set()
    for origin, end, length in sorted(strokes, key=lambda s: -s[2]):
        if length < 200*scale:
            break
        direction = (end-origin)/length
        normal = np.array([-direction[1], direction[0]])
        aligned = [
            (float((a-origin)@direction), float((b-origin)@direction))
            for a, b, _ in strokes
            if max(abs((a-origin)@normal), abs((b-origin)@normal)) <= 4*scale
        ]
        aligned.sort()
        continuations = [span for span in aligned if span[0] > length + 4*scale]
        if len(continuations) != 2:
            continue
        first, second = continuations
        if first[0]-length > 22*scale or second[0] > first[1]:
            continue
        end_offset = max(first[1], second[1])
        span = int(math.ceil(end_offset))
        terminals = [b for a, b, _ in strokes
                     if abs((b-origin)@direction - end_offset) < 1e-6
                     and max(abs((a-origin)@normal), abs((b-origin)@normal)) <= 4*scale]
        terminal = terminals[0]
        guide = (origin, direction, normal, terminal, (length+first[0])/2)
        strip_origin = origin - normal * (40*scale)
        a, c = direction
        b, d = normal
        x, y = strip_origin
        strip = gray.transform((span, max(1, round(33*scale))), Image.Transform.AFFINE,
            (a, b, x, c, d, y), Image.Resampling.BICUBIC, fillcolor=255)
        _, _, stats, _ = cv2.connectedComponentsWithStats(
            (np.asarray(strip) < 175).astype(np.uint8), connectivity=8)
        glyphs = sorted((int(x), int(y), int(w), int(h)) for x,y,w,h,area in stats[1:]
                        if 11*scale <= h <= 23*scale and 4*scale <= w <= 24*scale
                        and y+h/2 <= strip.height*.75 and area >= .1*w*h)
        groups = []
        for glyph in glyphs:
            if not groups or glyph[0] > groups[-1][-1][0]+groups[-1][-1][2]+14*scale:
                groups.append([])
            groups[-1].append(glyph)
        for group in groups:
            if len(group) != 4:
                continue
            left = max(0, round(group[0][0]-5*scale))
            right = min(strip.width, round(group[-1][0]+group[-1][2]+5*scale))
            top = max(0, round(min(g[1] for g in group)-4*scale))
            bottom = min(strip.height, round(max(g[1]+g[3] for g in group)+4*scale))
            corners = [strip_origin + direction*u + normal*v for u,v in
                       ((left,top),(right,top),(left,bottom),(right,bottom))]
            x0,y0 = np.floor(np.min(corners, axis=0)).astype(int)
            x1,y1 = np.ceil(np.max(corners, axis=0)).astype(int)
            if x0 < 0 or y0 < 0 or x1 > gray.width or y1 > gray.height:
                continue
            box = dict(zip(('x','y','w','h'), map(int,(x0,y0,x1-x0,y1-y0))))
            key = (box['x'],box['y'])
            if key in claimed:
                continue
            claimed.add(key)
            split = (group[1][0]+group[1][2]+group[2][0])//2-left
            yield box, strip.crop((left,top,right,bottom)), split, guide, (left,right)


def _diagonal_boundary_symbol(gray, center, direction, normal, scale):
    """Suggest a joint by comparing transverse strokes with the pipe axis."""
    half_width, half_height = 32, 23
    along, across = direction * scale, normal * scale
    origin = center - along * half_width - across * half_height
    crop = gray.transform((2 * half_width, 2 * half_height), Image.Transform.AFFINE,
        (along[0], across[0], origin[0], along[1], across[1], origin[1]),
        Image.Resampling.BICUBIC, fillcolor=255)

    def classify(threshold):
        ink = np.asarray(crop) < threshold
        axis = ink[half_height - 3:half_height + 4].any(axis=0)
        if axis[:15].mean() < .7 or axis[-15:].mean() < .7:
            return None
        lines = cv2.HoughLinesP(ink.astype(np.uint8) * 255, 1, np.pi / 180, 8,
                                minLineLength=8, maxLineGap=3)
        if lines is None:
            return None
        lines = lines.reshape(-1, 4)
        middle = np.flatnonzero(~axis[half_width - 3:half_width + 4])
        if middle.size:
            gaps = np.flatnonzero(np.diff(np.r_[True, axis, True]) != 0).reshape(-1, 2)
            for left, right in gaps:
                if not (left <= half_width + 3 and right >= half_width - 3
                        and 5 <= right - left <= 23):
                    continue
                bars = []
                for x1, y1, x2, y2 in lines:
                    dy = int(y2 - y1)
                    if min(y1, y2) > half_height - 6 or max(y1, y2) < half_height + 6:
                        continue
                    slope = int(x2 - x1) / dy
                    if abs(slope) <= 1:
                        bars.append((x1 + (half_height - y1) * slope, slope))
                if any(abs(a - left) <= 4 and abs(b - right) <= 4 and b - a >= 6
                       and abs(sa - sb) <= .35
                       for a, sa in bars for b, sb in bars):
                    return 'flanged_joint'
            return None

        if axis[15:-15].mean() < .9:
            return None
        # The legend shows one short stroke parallel to the pipe on each side.
        rails = []
        for x1, y1, x2, y2 in lines:
            dx = abs(int(x2 - x1))
            offset = (y1 + y2) / 2 - half_height
            x = (x1 + x2) / 2 - half_width
            if 9 <= dx <= 22 and abs(y2 - y1) <= dx * .25 and 6 <= abs(offset) <= 14 and abs(x) <= 16:
                rails.append((x, offset, dx))
        if any(5 <= abs(a - b) <= 22 and abs(ya + yb) <= 5 and abs(la - lb) <= 6
               for a, ya, la in rails if ya < 0 for b, yb, lb in rails if yb > 0):
            return 'threaded_joint'
        return None

    first = classify(165)
    return first if first and first == classify(190) else None


def _diagonal_ink_dimension_spans(gray, guide, detections):
    """Split a diagonal into three spans if both cross-marks are visible."""
    if len(detections) != 3:
        return
    scale = min(gray.size) / 1305
    origin, direction, normal, terminal, gap = guide
    length = int(math.ceil((terminal-origin)@direction))
    margin = max(1, round(35*scale))
    x, y = origin - normal*margin
    a, c = direction
    b, d = normal
    strip = gray.transform((length, 2*margin), Image.Transform.AFFINE,
        (a,b,x,c,d,y), Image.Resampling.BICUBIC, fillcolor=255)
    ink = np.asarray(strip) < 170

    def cross_mark(left, right):
        # Both sides of the axis must carry ink in the space between labels.
        lo = max(0, left)
        hi = min(length, right)
        if hi-lo < 18*scale:
            return None
        centers = []
        for lo_y, hi_y in ((-16,-3), (4,17)):
            profile = ink[margin+round(lo_y*scale):margin+round(hi_y*scale), lo:hi].sum(axis=0)
            hits = np.flatnonzero(profile >= max(2, round(3*scale)))
            if len(hits) < 4*scale or hits[-1]-hits[0] > 28*scale:
                return None
            if hits[0] < 2*scale or hi-lo-1-hits[-1] < 2*scale:
                return None
            centers.append(lo + float(np.average(hits, weights=profile[hits])))
        if abs(centers[0]-centers[1]) > 17*scale:
            return None
        return sum(centers)/2

    detections.sort(key=lambda hit: hit[0])
    bounds = [cross_mark(first[1], second[0]) for first, second in zip(detections,detections[1:])]
    if any(bound is None for bound in bounds) or abs(bounds[1]-gap) > 10*scale:
        return
    points = [origin, *(origin + direction*t for t in bounds), terminal]
    if any(math.dist(a,b) < 45*scale for a,b in zip(points,points[1:])):
        return
    limit = np.array(gray.size)
    if any(np.any(p < 0) or np.any(p >= limit) for p in points):
        return
    for index, ((_, _, dimension), a, b) in enumerate(zip(detections, points, points[1:])):
        dimension['rasterSpan'] = {'a': a.round(2).tolist(), 'b': b.round(2).tolist()}
        if index < len(bounds):
            symbol = _diagonal_boundary_symbol(gray, b, direction, normal, scale)
            if symbol:
                dimension['rasterEndSymbol'] = symbol


def _recover_diagonal_ink_lengths(bgr, routes, annotations, document_model, qwen_status):
    if not qwen_status.get('available'):
        return
    gray = Image.fromarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY))
    crops = list(_diagonal_ink_length_crops(gray, routes))
    dimensions = document_model.setdefault('dimensions', [])
    labels = document_model.setdefault('labels', [])
    existing = [item['bbox'] for item in annotations if item.get('bbox') and
                (item.get('note_row') or re.fullmatch(r'\d{3,5}', str(item.get('text') or '').strip()))]
    existing.extend(item['bbox'] for item in dimensions if item.get('kind') == 'length' and item.get('bbox'))
    existing.extend(block['bbox'] for block in (qwen_status.get('block_diagnostics') or [])
                    if block.get('bbox') and block.get('strategy') == 'numbered-left-margin-row-crops')
    prompt = ('Transcribe every visible handwritten digit from left to right. '
              'Treat the result as text and preserve leading and trailing zeros. '
              'Return JSON with field "text" containing only the digits. '
              'If unclear, return an empty string. Do not guess.')
    url = os.getenv('OLLAMA_CHAT_URL', 'http://127.0.0.1:11434/api/chat')
    model = qwen_status.get('model') or os.getenv('QWEN_MODEL', 'qwen3-vl:4b-instruct')
    attempts = accepted = calls = 0

    def read(crop):
        nonlocal calls
        if calls >= 10 or not _analysis_has_qwen_budget(15, 0, 10):
            return ''
        crop = ImageOps.expand(crop, border=10, fill=255).convert('RGB')
        crop = crop.resize((crop.width*4, crop.height*4), Image.Resampling.BICUBIC)
        calls += 1
        try:
            result, _, _ = _qwen_call(crop, prompt, url=url, model=model,
                                     timeout=15, max_edge=640, num_predict=96)
        except (OSError, ValueError, RuntimeError):
            return ''
        return str(result.get('text') or '').strip()

    by_guide = {}
    for box, crop, split, guide, (left_edge, right_edge) in crops:
        if any(_boxes_overlap(box, other) >= .35 for other in existing):
            continue
        if attempts >= 3 or not _analysis_has_qwen_budget(30, 0, 20):
            break
        attempts += 1
        primary, alternate = read(crop), read(ImageOps.autocontrast(crop))
        valid = {value for value in (primary, alternate) if re.fullmatch(r'[1-9][0-9]{3}', value)}
        if len(valid) != 1:
            continue
        value = next(iter(valid))
        if primary != alternate:
            left = read(crop.crop((0,0,split,crop.height)))
            right = read(crop.crop((split,0,crop.width,crop.height)))
            if len(left) != 2 or len(right) != 2 or left+right != value:
                continue
        source = 'qwen-diagonal-ink-length'
        suffix = f"{box['x']}_{box['y']}"
        annotation_id, dimension_id = f'A_diagonal_ink_{suffix}', f'D_diagonal_ink_{suffix}'
        annotations.append({'id': annotation_id, 'text': value, 'bbox': box, 'source': source,
                            'verified': True, 'ocr_agreed': True, 'include': False, 'confidence': 70.0})
        labels.append({'id': annotation_id, 'text': value, 'bbox': box, 'source': source,
                       'state': 'review', 'role': 'dimension_value', 'targetId': dimension_id,
                       'ocrAgreed': True, 'confidence': .7})
        dimension = {'id': dimension_id, 'kind': 'length', 'state': 'review', 'bbox': box,
                     'value': int(value), 'rawText': value, 'text': value, 'targetId': None,
                     'sourceAnnotationId': annotation_id, 'source': source, 'confidence': .7}
        dimensions.append(dimension)
        by_guide.setdefault(id(guide), (guide, []))[1].append((left_edge, right_edge, dimension))
        existing.append(box)
        accepted += 1
    confirmed_spans = 0
    for guide, detections in by_guide.values():
        _diagonal_ink_dimension_spans(gray, guide, detections)
        confirmed_spans += sum('rasterSpan' in item[2] for item in detections)
    _progress('OCR', f'Diagonal ink dimensions: candidates={len(crops)}, attempts={attempts}, '
                     f'confirmed={accepted}, spans={confirmed_spans}')


def _long_blue_ink_routes(bgr: np.ndarray, text_boxes: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Find long straight blue and neutral ink strokes without changing topology."""
    blue, green, red = cv2.split(bgr.astype(np.int16))
    ink = ((blue - red > 12) & (blue - green > 4)).astype(np.uint8) * 255
    blue_routes = _long_ink_runs(ink, text_boxes)
    # Reserve room for graphite and black pen if blue handwriting fills
    # the candidate budget. Neutral strokes still require review.
    brightest = np.maximum(np.maximum(blue, green), red)
    darkest = np.minimum(np.minimum(blue, green), red)
    neutral_color = brightest - darkest <= 16
    neutral = ((brightest < 215) & neutral_color).astype(np.uint8) * 255
    neutral_routes = [
        {**route, 'review_only': True}
        for route in _long_ink_runs(neutral.copy(), text_boxes)
        if not any(
            all(_point_to_segment_distance(point, *existing['points']) <= 3 for point in route['points'])
            for existing in blue_routes
        )
    ]
    blue_limit = 30 - min(12, len(neutral_routes))
    routes = blue_routes[:blue_limit]
    routes.extend(neutral_routes[:30 - len(routes)])
    # Compare faint graphite against nearby paper, including uneven scans.
    # This mask is used only for review candidates anchored to an existing stroke.
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    window = max(7, round(min(gray.shape) * 0.015)) | 1
    paper = cv2.morphologyEx(gray, cv2.MORPH_CLOSE, np.ones((window, window), np.uint8))
    contrast = cv2.subtract(paper, gray)
    low_chroma = brightest - darkest <= 22
    faint = ((contrast >= 12) & low_chroma).astype(np.uint8) * 255
    branch_ink = cv2.bitwise_or(neutral, faint)
    junction_search_radius = max(3, round(min(gray.shape) * 0.01))
    # A faint vertical stroke can start below a junction obscured by a mark.
    # Search nearby, without extending the candidate to reach the junction.
    vertical_ink = ((contrast >= 8) & low_chroma).astype(np.uint8) * 255
    vertical_proposals = _long_ink_runs(vertical_ink, text_boxes, branch_candidates=True, vertical_only=True)
    # At high scan resolutions a second detection scale reduces fragmentation
    # from uneven strokes. Recheck its proposals against the full-size mask.
    if min(gray.shape) > 900:
        factor = 900 / min(gray.shape)
        reduced = cv2.resize(bgr, None, fx=factor, fy=factor, interpolation=cv2.INTER_AREA)
        reduced_gray = cv2.cvtColor(reduced, cv2.COLOR_BGR2GRAY)
        reduced_window = max(7, round(min(reduced_gray.shape) * 0.015)) | 1
        reduced_paper = cv2.morphologyEx(
            reduced_gray, cv2.MORPH_CLOSE, np.ones((reduced_window, reduced_window), np.uint8),
        )
        reduced_ink = (
            (cv2.subtract(reduced_paper, reduced_gray) >= 8) & (np.ptp(reduced, axis=2) <= 22)
        ).astype(np.uint8) * 255
        reduced_boxes = [
            {key: round(box[key] * factor) for key in ('x', 'y', 'w', 'h')}
            for box in text_boxes or []
        ]
        proposals = _long_ink_runs(
            reduced_ink, reduced_boxes, branch_candidates=True, vertical_only=True,
        )
        full_size_lines = [
            [round(coordinate / factor) for point in route['points'] for coordinate in point]
            for route in proposals
        ]
        vertical_proposals.extend(_long_ink_runs(
            vertical_ink, text_boxes, branch_candidates=True, vertical_only=True,
            proposed_lines=full_size_lines,
        ))
        vertical_proposals.sort(key=lambda route: -math.dist(*route['points']))
    other_proposals = _long_ink_runs(branch_ink, text_boxes, branch_candidates=True)
    branches = []
    for route, radius in [
        *((route, junction_search_radius * 2.2) for route in vertical_proposals),
        *((route, junction_search_radius) for route in other_proposals),
    ]:
        start, end = route['points']
        if any(
            all(_point_to_segment_distance(point, *existing['points']) <= 3 for point in (start, end))
            for existing in [*routes, *branches]
        ):
            continue
        if not any(
            min(_point_to_segment_distance(point, *parent['points']) for point in (start, end)) <= radius
            and max(_point_to_segment_distance(point, *parent['points']) for point in (start, end))
                >= math.dist(start, end) * 0.4
            for parent in routes
        ):
            continue
        branches.append({**route, 'review_only': True, 'branch_candidate': True})
        if len(branches) >= 12:
            break
    # Line-segment detection also picks up shorter strokes at the ends of
    # branches. Keep these as separate review candidates, without snapping.
    if not branches:
        return routes
    detector = cv2.createLineSegmentDetector()
    height, width = gray.shape
    radius = max(48, round(min(gray.shape) * 0.1))
    detail_lines = []
    for branch in branches:
        for x, y in branch['points']:
            left, top = max(0, x - radius), max(0, y - radius)
            right, bottom = min(width, x + radius), min(height, y + radius)
            detected = detector.detect(gray[top:bottom, left:right])[0]
            if detected is not None:
                lines = np.rint(detected.reshape(-1, 4)).astype(int)
                detail_lines.extend((lines + [left, top, left, top]).tolist())
    details = _long_ink_runs(
        (contrast >= 6).astype(np.uint8) * 255, text_boxes, branch_candidates=True,
        proposed_lines=detail_lines, short_details=True,
    )
    continued = []
    anchors = branches
    for _ in range(3):
        next_anchors = []
        for detail in details:
            points = detail['points']
            if not any(
                (math.dist(point, endpoint) <= junction_search_radius
                 or _point_to_segment_distance(endpoint, *points) <= 5)
                and math.dist(other, opposite) > math.dist(endpoint, opposite) + 12
                and math.dist(other, endpoint) < math.dist(other, opposite)
                for anchor in anchors
                for endpoint, opposite in (anchor['points'], anchor['points'][::-1])
                for point, other in (points, points[::-1])
            ):
                continue
            if any(
                all(_point_to_segment_distance(point, *existing['points']) <= 5 for point in points)
                for existing in [*routes, *branches, *continued, *next_anchors]
            ):
                continue
            next_anchors.append({**detail, 'review_only': True, 'branch_candidate': True})
            if len(continued) + len(next_anchors) >= 16:
                return routes + branches + continued + next_anchors
        continued.extend(next_anchors)
        anchors = next_anchors
    return routes + branches + continued


def _long_ink_runs(
    ink: np.ndarray, text_boxes: list[dict[str, Any]] | None, *, branch_candidates: bool = False, vertical_only: bool = False,
    proposed_lines: list[list[int]] | None = None, short_details: bool = False,
) -> list[dict[str, Any]]:
    height, width = ink.shape
    scale = min(height, width)
    for box in text_boxes or []:
        x, y, box_width, box_height = (int(box[key]) for key in ('x', 'y', 'w', 'h'))
        left, top = max(0, x), max(0, y)
        right, bottom = min(width, x + box_width), min(height, y + box_height)
        if right > left and bottom > top:
            ink[top:bottom, left:right] = 0
    proposal_ink = ink
    if vertical_only and proposed_lines is None:
        # Keep locally vertical strokes as proposals. The original mask still
        # determines how much of each proposal can be drawn.
        widened = cv2.dilate(ink, np.ones((1, 3), np.uint8))
        proposal_ink = cv2.morphologyEx(
            widened, cv2.MORPH_OPEN, np.ones((max(9, round(scale * 0.012)), 1), np.uint8),
        )
    lines = np.asarray(proposed_lines) if proposed_lines is not None else cv2.HoughLinesP(
        proposal_ink, 1, np.pi / 180,
        threshold=max(18, round(scale * 0.034)) if branch_candidates else max(30, round(scale * 0.07)),
        minLineLength=max(24, round(scale * 0.043)) if branch_candidates else max(65, round(scale * 0.11)),
        maxLineGap=3 if branch_candidates else max(4, round(scale * 0.021)),
    )
    if lines is None:
        return []
    halo = cv2.dilate(ink, np.ones((3, 3), np.uint8))
    routes = []
    minimum_fragment = max(24, round(scale * 0.043)) if branch_candidates else max(18, round(scale * 0.022))
    if short_details:
        minimum_fragment = max(18, round(scale * 0.02))
    for x0, y0, x1, y1 in sorted(lines.reshape(-1, 4), key=lambda line: -math.dist(line[:2], line[2:])):
        if vertical_only and abs(x1 - x0) > abs(y1 - y0) * 0.2:
            continue
        samples = math.ceil(math.dist((x0, y0), (x1, y1))) + 1
        xs = np.rint(np.linspace(x0, x1, samples)).astype(int).clip(0, width - 1)
        ys = np.rint(np.linspace(y0, y1, samples)).astype(int).clip(0, height - 1)
        supported = np.flatnonzero(halo[ys, xs])
        # Hough proposes an axis. Publish only runs with ink along that axis.
        breaks = np.flatnonzero(np.diff(supported) > 2) + 1
        for run in np.split(supported, breaks):
            if run.size < minimum_fragment:
                continue
            first, last = int(run[0]), int(run[-1])
            start, end = [int(xs[first]), int(ys[first])], [int(xs[last]), int(ys[last])]
            if math.dist(start, end) < minimum_fragment:
                continue
            support = run.size / (last - first + 1)
            if support < 0.9 or any(
                all(_point_to_segment_distance(point, *route['points']) <= 3 for point in (start, end))
                for route in routes
            ):
                continue
            routes.append({'points': [start, end], 'ink_support': round(support, 3)})
            if len(routes) >= (600 if short_details else 120 if branch_candidates else 30):
                return routes
    return routes


def extract_segments(gray: np.ndarray, ink: np.ndarray, annotations: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    h, w = gray.shape[:2]
    min_dim = min(w, h)
    # A slightly higher minimum prevents tiny letter fragments and dimension
    # ticks from dominating the line graph; long pipe continuations remain.
    min_lsd_len = max(13.0, min_dim * 0.014)
    min_hough_len = max(14, int(min_dim * 0.015))
    continuity_gap = max(4.0, min_dim * 0.004)

    lsd_img = cv2.GaussianBlur(gray, (3, 3), 0.65)
    detector = cv2.createLineSegmentDetector(cv2.LSD_REFINE_STD)
    lines = detector.detect(lsd_img)[0]
    raw: list[tuple[float, float, float, float, str, float]] = []
    if lines is not None:
        for row in lines.reshape(-1, 4):
            x1, y1, x2, y2 = map(float, row)
            length = seg_length((x1, y1, x2, y2))
            if length >= min_lsd_len:
                raw.append((x1, y1, x2, y2, 'LSD', length))

    hp = cv2.HoughLinesP(
        ink, 1, np.pi / 180,
        threshold=max(16, int(min_dim * 0.020)),
        minLineLength=min_hough_len,
        maxLineGap=max(4, int(min_dim * 0.007)),
    )
    if hp is not None:
        for row in hp.reshape(-1, 4):
            x1, y1, x2, y2 = map(float, row)
            length = seg_length((x1, y1, x2, y2))
            if length >= min_hough_len:
                raw.append((x1, y1, x2, y2, 'HOUGH', length))

    # A 5x5 halo tolerates centreline offsets and faint pen strokes. Text
    # regions are still protected by the expanded OCR mask and bilateral test.
    ink_dilated = cv2.dilate(ink, np.ones((5, 5), np.uint8), iterations=1)
    text_mask = _text_region_mask((h, w), annotations)
    candidates: list[dict[str, Any]] = []
    for x1, y1, x2, y2, source, length in raw:
        seg = (x1, y1, x2, y2)
        overlap, through_text = _segment_text_mask_metrics(seg, text_mask, ink_dilated)
        # The union mask catches words split across several OCR boxes while
        # avoiding repeated per-box raster scans for every detected segment.
        # Text/dimension strokes that intersect OCR regions are review-only.
        # Preserve only a line with clear source-ink continuation on both sides.
        if overlap >= 0.08 and not through_text:
            continue

        support = _sample_line_support(ink_dilated, x1, y1, x2, y2)
        if support < 0.15:
            continue
        candidates.append({
            'x1': x1, 'y1': y1, 'x2': x2, 'y2': y2, 'source': source,
            'length': length, 'support': support, 'angle': angle_deg(seg),
            'ocr_overlap': round(overlap, 3),
            'text_crossing': bool(through_text),
            'suggested_role': 'text_or_dimension' if overlap >= 0.16 and not through_text else 'line_candidate',
        })

    # Merge duplicate detections from LSD/Hough, but do not merge parallel
    # neighbour strokes that can represent separate pipe borders.
    candidates.sort(key=lambda item: (item['support'], item['length'], item['source'] == 'LSD'), reverse=True)
    kept: list[dict[str, Any]] = []
    for candidate in candidates:
        merged = False
        for index, existing in enumerate(kept):
            combined = _merge_aligned_duplicate(existing, candidate, ink, ink_dilated, continuity_gap)
            if combined is not None:
                kept[index] = combined
                merged = True
                break
        if not merged:
            kept.append(candidate)
    kept.sort(key=lambda item: item['length'], reverse=True)
    return kept[:2400]

def endpoint_clusters(segments: list[dict[str, Any]], radius: float = 4.5,
                      ink: np.ndarray | None = None, text_mask: np.ndarray | None = None):
    """Build a route graph, snap close ends and bridge only strict collinear gaps.

    Intersections in the middle of strokes are never unioned. A small gap is
    joined only when both endpoints are open, their tangents oppose each other,
    the offset is tiny, and neither stroke is OCR/text-like.
    """
    endpoints = []
    for index, segment in enumerate(segments):
        endpoints.append((index, 0, float(segment['x1']), float(segment['y1'])))
        endpoints.append((index, 1, float(segment['x2']), float(segment['y2'])))

    parent = list(range(len(endpoints)))
    rank = [0] * len(endpoints)

    def find(value):
        while parent[value] != value:
            parent[value] = parent[parent[value]]
            value = parent[value]
        return value

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra == rb:
            return False
        if rank[ra] < rank[rb]:
            ra, rb = rb, ra
        parent[rb] = ra
        if rank[ra] == rank[rb]:
            rank[ra] += 1
        return True

    # First join genuinely touching/near-touching endpoints (legacy tolerance).
    cell = max(1, int(radius))
    buckets: dict[tuple[int, int], list[int]] = {}
    for index, (_seg_index, _side, x, y) in enumerate(endpoints):
        key = (int(x // cell), int(y // cell))
        for bx in range(key[0] - 1, key[0] + 2):
            for by in range(key[1] - 1, key[1] + 2):
                for other in buckets.get((bx, by), []):
                    _si, _ss, ox, oy = endpoints[other]
                    if math.hypot(x - ox, y - oy) <= radius:
                        union(index, other)
        buckets.setdefault(key, []).append(index)

    # Then join tiny broken line ends only if there is strong collinear evidence.
    # With source pixels available, allow a slightly larger detector gap, but
    # only the same strict tangent + undilated-ink continuity checks can join it.
    # Without source pixels keep the old, shorter geometry-only limit.
    gap_radius = (
        max(radius + 1.0, min(48.0, radius * 10.5))
        if ink is not None else
        max(radius + 1.0, min(12.0, radius * 2.5))
    )
    ink_for_gap = cv2.dilate(ink, np.ones((5, 5), np.uint8), iterations=1) if ink is not None else None
    gap_cell = max(1, int(math.ceil(gap_radius)))
    gap_buckets: dict[tuple[int, int], list[int]] = {}
    auto_gap_pairs: list[tuple[int, int]] = []
    # Each endpoint's tangent and ink support are invariant during this pass.
    # Cache both valid vectors and rejected endpoints to avoid repeated sampling
    # when several nearby endpoints are considered as possible partners.
    inward_vector_cache: dict[int, np.ndarray | None] = {}

    def inward_vector(endpoint_index: int) -> np.ndarray | None:
        if endpoint_index in inward_vector_cache:
            return inward_vector_cache[endpoint_index]
        seg_index, side, _x, _y = endpoints[endpoint_index]
        seg = segments[seg_index]
        if seg.get('text_crossing') and ink_for_gap is None:
            inward_vector_cache[endpoint_index] = None
            return None
        if float(seg.get('ocr_overlap', 0.0)) >= 0.35:
            inward_vector_cache[endpoint_index] = None
            return None
        if ink_for_gap is not None:
            support = _sample_line_support(ink_for_gap, float(seg['x1']), float(seg['y1']),
                                           float(seg['x2']), float(seg['y2']))
            if support < 0.20:
                inward_vector_cache[endpoint_index] = None
                return None
        a = np.array([float(seg['x1']), float(seg['y1'])], dtype=float)
        b = np.array([float(seg['x2']), float(seg['y2'])], dtype=float)
        vector = (b - a) if side == 0 else (a - b)
        norm = float(np.linalg.norm(vector))
        if norm < 8.0:
            inward_vector_cache[endpoint_index] = None
            return None
        unit_vector = vector / norm
        inward_vector_cache[endpoint_index] = unit_vector
        return unit_vector

    for index, (_seg_index, _side, x, y) in enumerate(endpoints):
        key = (int(x // gap_cell), int(y // gap_cell))
        va = inward_vector(index)
        if va is not None:
            for bx in range(key[0] - 1, key[0] + 2):
                for by in range(key[1] - 1, key[1] + 2):
                    for other in gap_buckets.get((bx, by), []):
                        other_seg, _other_side, ox, oy = endpoints[other]
                        seg_index = endpoints[index][0]
                        if other_seg == seg_index or find(index) == find(other):
                            continue
                        distance = math.hypot(x - ox, y - oy)
                        if distance <= radius or distance > gap_radius:
                            continue
                        vb = inward_vector(other)
                        if vb is None:
                            continue
                        dot = float(np.dot(va, vb))
                        gap = np.array([ox - x, oy - y], dtype=float)
                        gap_norm = float(np.linalg.norm(gap))
                        if gap_norm < 1e-6:
                            continue
                        gap_unit = gap / gap_norm
                        # Reject incompatible tangent pairs before sampling the
                        # source image. This is only a short-circuit: all original
                        # geometric thresholds remain unchanged.
                        cross_a = abs(float(va[0] * gap_unit[1] - va[1] * gap_unit[0]))
                        if dot > -0.965 or float(np.dot(va, gap_unit)) > -0.92 or cross_a > 0.22:
                            continue
                        if ink_for_gap is not None:
                            # Test the actual undilated pen pixels inside the gap. Using the
                            # dilated mask here lets the two segment endpoints
                            # overlap and falsely looks like continuous ink.
                            gap_distance = gap_norm
                            gap_margin = min(3.0, gap_distance * 0.22)
                            gap_dx = (ox - x) / max(gap_distance, 1e-6)
                            gap_dy = (oy - y) / max(gap_distance, 1e-6)
                            # Sample only the inner gap; endpoint caps alone
                            # must never prove a missing pipe connection.
                            gap_support = _sample_line_support(
                                ink,
                                x + gap_dx * gap_margin,
                                y + gap_dy * gap_margin,
                                ox - gap_dx * gap_margin,
                                oy - gap_dy * gap_margin,
                            )
                            if gap_support < 0.24:
                                continue
                            if text_mask is not None:
                                gap_overlap, gap_through = _segment_text_mask_metrics((x, y, ox, oy), text_mask, ink_for_gap)
                                if gap_overlap >= 0.08 and not gap_through:
                                    continue
                        if union(index, other):
                            auto_gap_pairs.append((index, other))
        gap_buckets.setdefault(key, []).append(index)

    auto_joined_endpoint_ids = {value for pair in auto_gap_pairs for value in pair}
    groups: dict[int, list[tuple[int, int, float, float]]] = {}
    for index, endpoint in enumerate(endpoints):
        groups.setdefault(find(index), []).append(endpoint)

    nodes = []
    endpoint_to_node = {}
    root_auto = {find(value) for value in auto_joined_endpoint_ids}
    for group_index, (root, items) in enumerate(groups.items()):
        x = float(np.mean([item[2] for item in items]))
        y = float(np.mean([item[3] for item in items]))
        node_id = f'N{group_index + 1}'
        nodes.append({
            'id': node_id, 'x': round(x, 2), 'y': round(y, 2),
            'degree': len(items), 'review': len(items) == 1,
            'auto_joined_collinear': root in root_auto,
        })
        for item in items:
            endpoint_to_node[(item[0], item[1])] = node_id

    edges = []
    node_by_id = {node['id']: node for node in nodes}
    for index, segment in enumerate(segments):
        node_a = endpoint_to_node[(index, 0)]
        node_b = endpoint_to_node[(index, 1)]
        if node_a == node_b:
            continue
        snapped = [
            [node_by_id[node_a]['x'], node_by_id[node_a]['y']],
            [node_by_id[node_b]['x'], node_by_id[node_b]['y']],
        ]
        raw_geometry = [
            [round(float(segment['x1']), 2), round(float(segment['y1']), 2)],
            [round(float(segment['x2']), 2), round(float(segment['y2']), 2)],
        ]
        auto_join = bool(node_by_id[node_a]['auto_joined_collinear'] or node_by_id[node_b]['auto_joined_collinear'])
        edges.append({
            'id': f'E{len(edges) + 1}', 'from': node_a, 'to': node_b,
            'source': 'candidate',
            'confidence': round(min(0.99, 0.45 + 0.45 * float(segment.get('support', 0.0)) + min(float(segment.get('length', 0.0)) / 800, 0.12)), 2),
            'ink_support': round(float(segment.get('support', 0.0)), 3),
            'geometry': snapped, 'raw_geometry': raw_geometry,
            'review': True, 'detector': segment.get('source', 'LSD'),
            'source_segment_index': index,
            'ocr_overlap': float(segment.get('ocr_overlap', 0.0)),
            'text_crossing': bool(segment.get('text_crossing', False)),
            'suggested_role': segment.get('suggested_role', 'line_candidate'),
            'auto_joined_gap': auto_join,
            'continuation_candidate': auto_join,
        })

    adjacency: dict[str, list[int]] = {}
    for index, edge in enumerate(edges):
        adjacency.setdefault(edge['from'], []).append(index)
        adjacency.setdefault(edge['to'], []).append(index)

    seen: set[int] = set()
    component_summaries = []
    for seed in range(len(edges)):
        if seed in seen:
            continue
        stack = [seed]
        indices = []
        node_ids = set()
        while stack:
            edge_index = stack.pop()
            if edge_index in seen:
                continue
            seen.add(edge_index)
            indices.append(edge_index)
            edge = edges[edge_index]
            for node_id in (edge['from'], edge['to']):
                node_ids.add(node_id)
                stack.extend(item for item in adjacency.get(node_id, []) if item not in seen)

        comp_edges = [edges[index] for index in indices]
        points = [point for edge in comp_edges for point in edge['geometry']]
        xs = [point[0] for point in points]
        ys = [point[1] for point in points]
        dx = max(xs) - min(xs) if xs else 0.0
        dy = max(ys) - min(ys) if ys else 0.0
        extent = max(dx, dy)
        total = sum(math.dist(*edge['geometry']) for edge in comp_edges)
        edge_lengths = [math.dist(*edge['geometry']) for edge in comp_edges]
        longest = max(edge_lengths, default=0.0)
        average_length = float(np.mean(edge_lengths)) if edge_lengths else 0.0
        elongation = max(dx, dy) / max(1.0, min(dx, dy))
        edge_density = total / max(extent, 1.0)
        max_degree = max((len(adjacency.get(node_id, [])) for node_id in node_ids), default=0)
        branch_nodes = sum(1 for node_id in node_ids if len(adjacency.get(node_id, [])) >= 3)
        sharp_turns = 0
        for node_id in node_ids:
            incident = adjacency.get(node_id, [])
            if len(incident) != 2:
                continue
            vectors = []
            node = node_by_id[node_id]
            for edge_index in incident:
                geometry = edges[edge_index]['geometry']
                other = geometry[1] if edges[edge_index]['from'] == node_id else geometry[0]
                vector = np.array([other[0] - node['x'], other[1] - node['y']], dtype=float)
                norm = float(np.linalg.norm(vector))
                if norm > 1e-6:
                    vectors.append(vector / norm)
            if len(vectors) == 2:
                dot = max(-1.0, min(1.0, float(np.dot(vectors[0], vectors[1]))))
                # A straight continuation has opposite outward vectors (dot~-1).
                if dot > -0.82:
                    sharp_turns += 1
        turn_density = sharp_turns * 100.0 / max(total, 1.0)
        short_edge_ratio = sum(1 for length in edge_lengths if length < 18.0) / max(len(edge_lengths), 1)
        # A proven straight-through segment is not treated as OCR clutter. Any
        # unexplained overlap remains a text/annotation warning.
        overlap_weight = sum(
            edge_lengths[index] * float(edge.get('ocr_overlap', 0.0))
            for index, edge in enumerate(comp_edges) if not edge.get('text_crossing')
        )
        unexplained_ocr_overlap = overlap_weight / max(total, 1.0)
        text_crossing_length = sum(
            edge_lengths[index] for index, edge in enumerate(comp_edges) if edge.get('text_crossing')
        )
        text_crossing_ratio = text_crossing_length / max(total, 1.0)
        mean_ink_support = float(np.mean([
            float(edge.get('ink_support', 0.0) or 0.0) for edge in comp_edges
        ])) if comp_edges else 0.0
        max_edge_ocr_overlap = max(
            (float(edge.get('ocr_overlap', 0.0) or 0.0) for edge in comp_edges),
            default=0.0,
        )

        # Text can sometimes form long, connected strokes. Use graph shape and
        # text-box overlap together; bounding-box elongation alone is not proof
        # that a component is a pipe.
        text_crossing_suspect = (
            text_crossing_ratio >= 0.42
            and (turn_density >= 1.2 or edge_density >= 1.65 or max_degree >= 3)
        )
        coherent_route = (
            len(comp_edges) >= 2 and extent >= 48.0 and total >= 54.0
            and average_length >= 12.0 and max_degree <= 5
            and edge_density <= 4.10 and turn_density <= 4.6
            and unexplained_ocr_overlap < 0.17
            and not text_crossing_suspect
        )
        branch_route = (
            len(comp_edges) >= 3 and branch_nodes >= 1 and total >= 68.0
            and average_length >= 10.0 and max_degree <= 5
            and edge_density <= 4.35 and turn_density <= 5.0
            and unexplained_ocr_overlap < 0.16
            and not text_crossing_suspect
        )
        # Many hand-drawn pipe routes are broken into several short detector
        # edges. Accept a modestly connected route when its geometry is
        # elongated, moderately sparse, and not inside OCR regions.
        connected_line_candidate = (
            len(comp_edges) >= 2 and extent >= 34.0 and total >= 38.0
            and average_length >= 7.0 and max_degree <= 5
            and edge_density <= 5.2 and turn_density <= 7.0
            and unexplained_ocr_overlap < 0.14
            and text_crossing_ratio < 0.28
        )
        elbow_route_candidate = (
            len(comp_edges) >= 3 and extent >= 26.0 and total >= 42.0
            and average_length >= 7.0 and max_degree <= 5
            and branch_nodes <= 4 and edge_density <= 5.4
            and turn_density <= 7.2
            and unexplained_ocr_overlap < 0.12
            and text_crossing_ratio < 0.24
        )
        # A real pipe network can contain several T-junctions or a manifold,
        # so a strict max-degree<=5 rule rejects some otherwise coherent routes.
        # Admit only substantial, multi-edge, source-ink-supported networks with
        # low OCR overlap and restrained turn density. This is not based on ink
        # support alone: isolated dimensions and page borders cannot satisfy the
        # topology/branch-count requirements.
        topology_network_candidate = (
            len(comp_edges) >= 8 and extent >= 28.0 and total >= 135.0
            and average_length >= 12.0 and 2 <= branch_nodes <= 7
            and max_degree <= 8 and edge_density <= 5.6
            and turn_density <= 1.35 and mean_ink_support >= 0.40
            and unexplained_ocr_overlap < 0.10
            and max_edge_ocr_overlap < 0.18
            and text_crossing_ratio < 0.12
            and not text_crossing_suspect
        )
        text_like = (
            unexplained_ocr_overlap >= 0.16
            or (text_crossing_suspect and not branch_route)
            or (
                len(comp_edges) >= 3 and average_length < 15.0
                and short_edge_ratio >= 0.55 and turn_density >= 1.5
            )
        )
        # A dense symbol veto is relaxed only for a connected/elbow route that
        # also has multiple branches, enough total geometry, low turning and
        # very low OCR overlap. This avoids promoting compact text/glyph clusters
        # merely because they happened to pass a loose connected-route test.
        dense_route_exemption = (
            (connected_line_candidate or elbow_route_candidate)
            and len(comp_edges) >= 6 and total >= 90.0
            and branch_nodes >= 1 and average_length >= 12.0
            and turn_density <= 1.25 and max_edge_ocr_overlap < 0.08
            and text_crossing_ratio < 0.12
        )
        dense_symbol_cluster = (
            len(comp_edges) >= 4 and average_length < 20.0
            and edge_density >= 1.85
            and (max_degree >= 4 or turn_density >= 2.0)
            and not (dense_route_exemption or topology_network_candidate)
        )

        if text_like:
            role = 'text_or_annotation'
        elif dense_symbol_cluster:
            # Keep dense handwritten/symbol groups out of the clean pipe layer.
            role = 'ambiguous'
        elif (coherent_route or branch_route or connected_line_candidate
              or elbow_route_candidate or topology_network_candidate):
            role = 'line_structure'
        else:
            role = 'ambiguous'

        component_id = f'C{len(component_summaries) + 1}'
        for edge in comp_edges:
            edge['component_id'] = component_id
            edge['component_role'] = role
            edge['topology_network_candidate'] = bool(topology_network_candidate)
            edge['dense_route_exemption'] = bool(dense_route_exemption)
        component_summaries.append({
            'id': component_id, 'role': role, 'edge_count': len(comp_edges),
            'total_length': round(total, 1),
            'bbox': {'x': round(min(xs), 1) if xs else 0, 'y': round(min(ys), 1) if ys else 0,
                     'w': round(dx, 1), 'h': round(dy, 1)},
            'ocr_overlap_ratio': round(unexplained_ocr_overlap, 3),
            'text_crossing_ratio': round(text_crossing_ratio, 3),
            'average_edge_length': round(average_length, 1),
            'max_node_degree': max_degree, 'branch_nodes': branch_nodes,
            'edge_density': round(edge_density, 2), 'turn_density': round(turn_density, 2),
            'elongation': round(elongation, 2),
            'mean_ink_support': round(mean_ink_support, 3),
            'max_edge_ocr_overlap': round(max_edge_ocr_overlap, 3),
            'short_edge_ratio': round(short_edge_ratio, 3),
            'coherent_route': coherent_route, 'branch_route': branch_route,
            'connected_line_candidate': connected_line_candidate,
            'elbow_route_candidate': elbow_route_candidate,
            'topology_network_candidate': topology_network_candidate,
            'dense_route_exemption': dense_route_exemption,
            'text_crossing_suspect': text_crossing_suspect,
        })

    # Promote only small, non-text, coaxial fragments that point into a robust
    # primary component. This is deliberately stricter than the old 28 px rule.
    line_open_ends = []
    for edge in edges:
        if edge.get('component_role') != 'line_structure':
            continue
        geometry = edge.get('geometry') or []
        if len(geometry) < 2:
            continue
        for node_id, endpoint, inner in (
            (edge['from'], geometry[0], geometry[-1]),
            (edge['to'], geometry[-1], geometry[0]),
        ):
            node = node_by_id.get(node_id)
            if not node or node.get('degree') != 1:
                continue
            vector = np.array([inner[0] - endpoint[0], inner[1] - endpoint[1]], dtype=float)
            norm = float(np.linalg.norm(vector))
            if norm > 1:
                line_open_ends.append((np.array(endpoint, dtype=float), vector / norm))

    edges_by_component: dict[str, list[dict[str, Any]]] = {}
    for edge in edges:
        edges_by_component.setdefault(edge.get('component_id', ''), []).append(edge)
    summary_by_id = {item['id']: item for item in component_summaries}
    for component_id, comp_edges in edges_by_component.items():
        summary = summary_by_id.get(component_id)
        if not summary or summary.get('role') != 'ambiguous' or len(comp_edges) > 2:
            continue
        if any(float(edge.get('ocr_overlap', 0.0)) >= 0.12 or edge.get('text_crossing') for edge in comp_edges):
            continue
        promoted = False
        for edge in comp_edges:
            geometry = edge.get('geometry') or []
            if len(geometry) < 2 or not 8 <= math.dist(*geometry) <= 36:
                continue
            for endpoint, inner in ((geometry[0], geometry[-1]), (geometry[-1], geometry[0])):
                node_id = edge['from'] if endpoint == geometry[0] else edge['to']
                node = node_by_id.get(node_id)
                if not node or node.get('degree') != 1:
                    continue
                vector = np.array([inner[0] - endpoint[0], inner[1] - endpoint[1]], dtype=float)
                norm = float(np.linalg.norm(vector))
                if norm < 1:
                    continue
                vector /= norm
                for line_endpoint, line_vector in line_open_ends:
                    distance = float(np.linalg.norm(np.array(endpoint, dtype=float) - line_endpoint))
                    if distance <= 12.0 and float(np.dot(vector, line_vector)) <= -0.965:
                        promoted = True
                        break
                if promoted:
                    break
            if promoted:
                break
        if promoted:
            for edge in comp_edges:
                edge['component_role'] = 'line_structure'
                edge['continuation_candidate'] = True
            summary['role'] = 'line_structure'
            summary['continuation_candidate'] = True

    return nodes, edges, component_summaries

def _demote_blue_note_edges(edges, bgr):
    """Keep blue strokes in dense handwritten blocks available for review."""
    height, width = bgr.shape[:2]
    blue, green, red = cv2.split(bgr.astype(np.int16))
    handwriting = (blue - red >= 25) & (blue - green >= 3)
    if not handwriting.any():
        return 0
    mask_image = Image.fromarray(np.where(handwriting, 0, 255).astype(np.uint8)).convert('RGB')
    blocks = _candidate_handwritten_text_blocks([], width, height, max_blocks=8, image=mask_image)
    blocks = [box for box in blocks if box['row_peaks'] >= 6]
    demoted = 0
    for edge in edges:
        if not edge.get('cad_include') or edge.get('source') == 'manual' or edge.get('inkColor') != 'blue':
            continue
        points = edge.get('geometry') or []
        if len(points) < 2:
            continue
        if any(
            all(box['x'] <= x <= box['x'] + box['w'] and box['y'] <= y <= box['y'] + box['h']
                for x, y in points)
            for box in blocks
        ):
            edge['cad_include'] = False
            edge['cad_reason'] = 'blue-note-block-review'
            demoted += 1
    return demoted


def _exclude_note_region_edges(edges, ocr_status, annotations, image_size):
    """Keep strokes wholly inside recognized notes out of the pipe layer."""
    width, height = image_size
    blocks = (ocr_status.get('qwen') or {}).get('block_diagnostics') or []
    note_boxes = [
        block['bbox'] for block in blocks
        if block.get('strategy') == 'numbered-left-margin-row-crops' and block.get('bbox')
    ]
    note_boxes.extend(
        item['bbox'] for item in annotations
        if item.get('bbox') and (item.get('note_row') is True or item.get('noteRow') is True)
        and 0 < item['bbox'].get('h', 0) <= height * 0.06
    )
    header_boxes = [
        item['bbox'] for item in annotations
        if item.get('bbox') and item['bbox']['x'] > width * 0.8
        and item['bbox']['y'] < height * 0.075
        and re.search(r'[A-Za-zА-Яа-яЁё]', item.get('text') or '')
    ]
    removed = 0
    for edge in edges:
        if not edge.get('cad_include') or edge.get('source') == 'manual':
            continue
        points = edge.get('geometry') or []
        if len(points) < 2:
            continue
        in_note = any(
            all(box['x'] <= x <= box['x'] + box['w'] and box['y'] <= y <= box['y'] + box['h']
                for x, y in points)
            for box in note_boxes
        )
        in_header = (
            all(x > width * 0.8 and 0 <= y < height * 0.075 for x, y in points)
            and any(
                any(box['x'] - 36 <= x <= box['x'] + box['w'] + 36
                    and box['y'] - 24 <= y <= box['y'] + box['h'] + 24 for x, y in points)
                for box in header_boxes
            )
        )
        if in_note or in_header:
            edge['cad_include'] = False
            edge['cad_reason'] = 'note-region-review'
            removed += 1
    return removed


def select_primary_cad_edges(nodes: list[dict[str, Any]], edges: list[dict[str, Any]],
                             min_dimension: int, image_size: tuple[int, int] | None = None,
                             *, ink: np.ndarray | None = None, text_mask: np.ndarray | None = None,
                             ocr_status=None, annotations=(), bgr: np.ndarray | None = None) -> dict[str, Any]:
    """Select coherent route paths for the clean CAD sheet.

    The detector graph deliberately keeps every reviewable segment.  The clean
    export, however, must not turn every valve mark, arrow, letter stroke or
    dimension tick into a pipe.  We therefore classify maximal paths between
    graph junctions/terminals, rather than promoting an entire connected
    component because one edge in it is long.

    A short path is retained when it is a near-collinear continuation through a
    junction.  Short terminal stubs at junctions and isolated marks are left on
    the review layer.  No endpoints are moved and no junctions are auto-joined.
    """
    adjacency: dict[str, list[int]] = {}
    node_by_id = {str(node.get('id')): node for node in nodes}
    for index, edge in enumerate(edges):
        a, b = str(edge.get('from', '')), str(edge.get('to', ''))
        if not a or not b or a == b:
            edge['cad_include'] = False
            edge['cad_reason'] = 'invalid-edge'
            continue
        adjacency.setdefault(a, []).append(index)
        adjacency.setdefault(b, []).append(index)

    component_sizes: dict[str, int] = {}
    for edge in edges:
        cid = str(edge.get('component_id') or '')
        component_sizes[cid] = component_sizes.get(cid, 0) + 1

    min_path = max(14.0, float(min_dimension) * 0.016)
    junction_stub = max(min_path, float(min_dimension) * 0.032)
    cycle_min = max(34.0, float(min_dimension) * 0.042)
    visited: set[int] = set()
    paths: list[dict[str, Any]] = []

    def other_node(edge_index: int, node_id: str) -> str:
        edge = edges[edge_index]
        return str(edge.get('to') if str(edge.get('from')) == node_id else edge.get('from'))

    def edge_length(edge: dict[str, Any]) -> float:
        geometry = edge.get('geometry') or []
        if len(geometry) < 2:
            return 0.0
        return sum(math.dist(geometry[i], geometry[i + 1]) for i in range(len(geometry) - 1))

    def trace(start_node: str, first_index: int) -> dict[str, Any]:
        current = start_node
        edge_index = first_index
        path_edges: list[int] = []
        total = 0.0
        closed = False
        terminal = start_node
        while edge_index not in visited:
            visited.add(edge_index)
            edge = edges[edge_index]
            path_edges.append(edge_index)
            total += edge_length(edge)
            nxt = other_node(edge_index, current)
            terminal = nxt
            if nxt == start_node:
                closed = True
                break
            incident = adjacency.get(nxt, [])
            if len(incident) != 2:
                break
            next_options = [idx for idx in incident if idx not in visited]
            if not next_options:
                break
            current, edge_index = nxt, next_options[0]
        return {
            'edges': path_edges, 'start': start_node, 'end': terminal,
            'length': total, 'closed': closed,
        }

    # Begin at terminals and junctions.  Degree-two nodes are transparent and
    # therefore do not break a route into detector-sized fragments.
    for node_id, incident in adjacency.items():
        if len(incident) == 2:
            continue
        for edge_index in incident:
            if edge_index not in visited:
                paths.append(trace(node_id, edge_index))

    # Remaining all-degree-two components are closed loops.
    for edge_index, edge in enumerate(edges):
        if edge_index not in visited:
            paths.append(trace(str(edge.get('from')), edge_index))

    def outward_vector(node_id: str, edge_index: int) -> tuple[float, float] | None:
        edge = edges[edge_index]
        geometry = edge.get('geometry') or []
        if len(geometry) < 2:
            return None
        if str(edge.get('from')) == node_id:
            a, b = geometry[0], geometry[1]
        else:
            a, b = geometry[-1], geometry[-2]
        vector = (float(b[0]) - float(a[0]), float(b[1]) - float(a[1]))
        length = math.hypot(*vector)
        return (vector[0] / length, vector[1] / length) if length > 1e-6 else None

    def has_opposite_continuation(path: dict[str, Any], node_id: str, path_edge: int) -> bool:
        """Does a short path continue nearly straight through this junction?"""
        current = outward_vector(node_id, path_edge)
        if current is None:
            return False
        for candidate_index in adjacency.get(node_id, []):
            if candidate_index == path_edge:
                continue
            candidate = outward_vector(node_id, candidate_index)
            if candidate is None:
                continue
            # Vectors both point out from the junction; opposite means a
            # straight-through route (within about 27 degrees).
            if current[0] * candidate[0] + current[1] * candidate[1] <= -0.89:
                return True
        return False

    for path in paths:
        path_edges = path['edges']
        if not path_edges:
            continue
        start, end = path['start'], path['end']
        start_degree = len(adjacency.get(start, []))
        end_degree = len(adjacency.get(end, []))
        total = float(path['length'])
        is_cycle = bool(path['closed'] or start == end)
        component_ids = {str(edges[index].get('component_id') or '') for index in path_edges}
        component_size = max((component_sizes.get(cid, 0) for cid in component_ids), default=len(path_edges))
        single_edge_isolated = len(path_edges) == 1 and component_size == 1 and start_degree == 1 and end_degree == 1
        path_roles = {str(edges[index].get('component_role') or 'line_structure') for index in path_edges}
        has_text_role = 'text_or_annotation' in path_roles
        has_ambiguous_role = 'ambiguous' in path_roles

        continuation = False
        if start_degree >= 3:
            continuation = continuation or has_opposite_continuation(path, start, path_edges[0])
        if end_degree >= 3:
            continuation = continuation or has_opposite_continuation(path, end, path_edges[-1])

        if has_text_role:
            keep = False
            reason = 'text-or-annotation'
        elif has_ambiguous_role and not single_edge_isolated:
            # A component may be ambiguous only because a hand-drawn pipe was
            # fragmented by LSD/Hough. Promote it when the individual path is
            # still a connected multi-edge route with adequate ink support and
            # little OCR overlap. Dense text/symbol clusters remain review-only.
            path_edges_data = [edges[index] for index in path_edges]
            path_points = [point for edge in path_edges_data for point in (edge.get('geometry') or [])]
            path_x = [point[0] for point in path_points]
            path_y = [point[1] for point in path_points]
            path_extent = max(max(path_x) - min(path_x), max(path_y) - min(path_y)) if path_points else 0.0
            path_support = float(np.mean([edge.get('ink_support', 0.0) for edge in path_edges_data])) if path_edges_data else 0.0
            path_overlap = max((float(edge.get('ocr_overlap', 0.0)) for edge in path_edges_data), default=0.0)
            path_turns = 0
            for left_edge, right_edge in zip(path_edges_data, path_edges_data[1:]):
                ga, gb = left_edge.get('geometry') or [], right_edge.get('geometry') or []
                if len(ga) >= 2 and len(gb) >= 2:
                    va = np.array(ga[-1], dtype=float) - np.array(ga[0], dtype=float)
                    vb = np.array(gb[-1], dtype=float) - np.array(gb[0], dtype=float)
                    na, nb = np.linalg.norm(va), np.linalg.norm(vb)
                    if na > 0 and nb > 0 and abs(float(np.dot(va/na, vb/nb))) < 0.90:
                        path_turns += 1
            ambiguous_route_candidate = (
                len(path_edges) >= 2 and total >= max(24.0, float(min_dimension) * 0.027)
                and path_extent >= max(18.0, float(min_dimension) * 0.020)
                and path_support >= 0.27 and path_overlap < 0.16
                and path_turns <= 7 and max(start_degree, end_degree) <= 5
            )
            keep = ambiguous_route_candidate
            reason = 'ambiguous-but-connected-route' if keep else 'ambiguous-component'

        elif is_cycle:
            keep = total >= cycle_min
            reason = 'closed-route' if keep else 'short-closed-mark'
        elif single_edge_isolated:
            # A solitary long stroke is indistinguishable from a dimension line,
            # arrow shaft or handwritten flourish without topology evidence.
            # Preserve it for review rather than manufacturing a pipe.
            keep = False
            reason = 'isolated-stroke-review'
        elif (start_degree >= 3 and end_degree == 1) or (end_degree >= 3 and start_degree == 1):
            # Short real branches often terminate at a fitting or continue as
            # a faint hand-drawn line. Admit them only when attached to a
            # multi-edge component already classified as pipe-like and their
            # own source ink is strong; isolated valve/arrow ticks remain review.
            edge_support = min((float(edges[index].get('ink_support', 0.0)) for index in path_edges), default=0.0)
            edge_overlap = max((float(edges[index].get('ocr_overlap', 0.0)) for index in path_edges), default=1.0)
            has_text_crossing = any(edges[index].get('text_crossing') for index in path_edges)
            supported_branch = (
                total >= max(14.0, float(min_dimension) * 0.016)
                and component_size >= 3
                and path_roles == {'line_structure'}
                and edge_support >= 0.30
                and edge_overlap < 0.10
                and not has_text_crossing
            )
            keep = total >= junction_stub or (continuation and total >= min_path) or supported_branch
            reason = ('supported-short-branch' if supported_branch and total < junction_stub
                      else ('branch-route' if keep else 'short-symbol-stub'))
        else:
            keep = total >= min_path
            reason = 'coherent-route' if keep else 'short-fragment'

        if continuation and total >= min_path and not has_text_role and (not has_ambiguous_role or keep):
            keep = True
            reason = 'collinear-continuation'

        # The earlier endpoint heuristic can explicitly identify a short
        # detached, coaxial continuation across a small scan gap. Preserve it.
        if any(edges[index].get('continuation_candidate') for index in path_edges) and total >= 8.0 and not has_text_role and (not has_ambiguous_role or keep):
            keep = True
            reason = 'collinear-continuation'

        for index in path_edges:
            edges[index]['cad_include'] = bool(keep)
            edges[index]['cad_reason'] = reason

    # A long isolated detection can be a real trunk split at fittings/OCR
    # masks. Recover only ink-backed strokes with nearby primary geometry at
    # BOTH ends and a straight continuation at at least one end. This changes
    # selection only: gaps and node identities remain untouched for review.
    selected_edges = [edge for edge in edges if edge.get('cad_include')]
    gap_limit = max(4.0, min(12.0, float(min_dimension) * 0.014))
    for edge in edges:
        if edge.get('cad_reason') != 'isolated-stroke-review':
            continue
        geometry = edge.get('geometry') or []
        if len(geometry) < 2 or float(edge.get('ink_support', 0)) < 0.90:
            continue
        if float(edge.get('ocr_overlap', 0)) >= 0.20:
            continue
        first, last = geometry[0], geometry[-1]
        length = math.dist(first, last)
        if length < max(80.0, float(min_dimension) * 0.12):
            continue
        supported_ends = 0
        aligned = False
        for point, inside in ((first, geometry[1]), (last, geometry[-2])):
            dx, dy = inside[0] - point[0], inside[1] - point[1]
            norm = math.hypot(dx, dy)
            neighbors = []
            for candidate in selected_edges:
                route = candidate.get('geometry') or []
                if len(route) < 2:
                    continue
                for tip, next_point in ((route[0], route[1]), (route[-1], route[-2])):
                    if math.dist(point, tip) > gap_limit:
                        continue
                    neighbors.append(candidate)
                    vx, vy = next_point[0] - tip[0], next_point[1] - tip[1]
                    other_norm = math.hypot(vx, vy)
                    if norm > 0 and other_norm > 0 and (dx * vx + dy * vy) / (norm * other_norm) <= -0.94:
                        aligned = True
            supported_ends += bool(neighbors)
        if supported_ends == 2 and aligned:
            edge['cad_include'] = True
            edge['cad_reason'] = 'supported-trunk-fragment'

    # Scanner/photo borders are not gas pipes. Keep them reviewable, but do
    # not let even a connected long border become primary network geometry.
    if image_size is not None:
        image_width, image_height = image_size
        margin = max(2.0, min(image_width, image_height) * 0.004)
        for edge in edges:
            points = edge.get('geometry') or []
            if len(points) < 2:
                continue
            xs = [float(point[0]) for point in points]
            ys = [float(point[1]) for point in points]
            along_vertical_border = (
                (max(xs) <= margin or min(xs) >= image_width - 1 - margin)
                and max(ys) - min(ys) >= max(20.0, image_height * 0.03)
            )
            along_horizontal_border = (
                (max(ys) <= margin or min(ys) >= image_height - 1 - margin)
                and max(xs) - min(xs) >= max(20.0, image_width * 0.03)
            )
            if along_vertical_border or along_horizontal_border:
                edge['cad_include'] = False
                edge['cad_reason'] = 'image-border-review'

    recovered = 0
    if ink is not None:
        geometry_ink = filter_paper_rules(edges, ink)
        recovered = recover_vertical_connections(nodes, edges, geometry_ink, text_mask)

    # Defensive default for malformed/disconnected records.
    for edge in edges:
        edge.setdefault('cad_include', False)
        edge.setdefault('cad_reason', 'unclassified')

    excluded_notes = _exclude_note_region_edges(edges, ocr_status, annotations, image_size) if ocr_status and image_size else 0
    blue_note_edges = _demote_blue_note_edges(edges, bgr) if bgr is not None else 0
    excluded_notes += review_ocr_note_strokes(edges, annotations)
    recovered_diagonals = recover_raster_diagonal(edges, bgr, ocr_status or {}) if bgr is not None else 0
    recovered_tee_runs = recover_raster_tee_runs(edges, bgr) if bgr is not None else 0
    selected = sum(1 for edge in edges if edge.get('cad_include'))
    reason_counts: dict[str, int] = {}
    for edge in edges:
        reason = str(edge.get('cad_reason', 'unclassified'))
        reason_counts[reason] = reason_counts.get(reason, 0) + 1
    return {
        'cad_primary_edges': selected,
        'cad_excluded_note_edges': excluded_notes,
        'cad_blue_note_review_edges': blue_note_edges,
        'cad_review_edges': len(edges) - selected,
        'cad_recovered_vertical_connections': recovered,
        'cad_recovered_raster_diagonals': recovered_diagonals,
        'cad_recovered_raster_tee_runs': recovered_tee_runs,
        'cad_primary_paths': recovered + sum(1 for path in paths if path['edges'] and all(edges[i].get('cad_include') for i in path['edges'])),
        'cad_selection_reasons': reason_counts,
        'cad_min_path_px': int(round(min_path)),
        'cad_min_junction_branch_px': int(round(junction_stub)),
    }


def detect_crossings(segments: list[dict[str,Any]], max_crossings=250):
    crossings=[]
    def cross(a,b):
        x1,y1,x2,y2=a['x1'],a['y1'],a['x2'],a['y2']; x3,y3,x4,y4=b['x1'],b['y1'],b['x2'],b['y2']
        den=(x1-x2)*(y3-y4)-(y1-y2)*(x3-x4)
        if abs(den)<1e-6:return None
        t=((x1-x3)*(y3-y4)-(y1-y3)*(x3-x4))/den
        u=-((x1-x2)*(y1-y3)-(y1-y2)*(x1-x3))/den
        if 0.03<t<0.97 and 0.03<u<0.97:
            return (x1+t*(x2-x1), y1+t*(y2-y1))
        return None
    # spatially broad but bounded pair list
    for i,a in enumerate(segments):
        if len(crossings)>=max_crossings: break
        for j in range(i+1,min(len(segments),i+100)):
            b=segments[j]
            if abs(((a['angle']-b['angle']+90)%180)-90)<18: continue
            p=cross(a,b)
            if p: crossings.append({"id":f"X{len(crossings)+1}","x":round(p[0],1),"y":round(p[1],1),
                                    "segments":[i+1,j+1],"status":"needs_review",
                                    "message":"Пересечение не считается соединением автоматически"})
    return crossings


def _cad_edge_chains(edges: list[dict[str, Any]]) -> list[list[list[float]]]:
    """Join degree-two graph edges into clean editable CAD polylines."""
    selected = []
    for index, source in enumerate(edges):
        if not source.get('cad_include', source.get('component_role') == 'line_structure') or len(source.get('geometry') or []) < 2:
            continue
        edge = dict(source)
        edge.setdefault('id', f'__edge_{index}')
        edge.setdefault('from', f'__node_{index}_a')
        edge.setdefault('to', f'__node_{index}_b')
        selected.append(edge)
    adjacency: dict[str, list[dict[str, Any]]] = {}
    for edge in selected:
        adjacency.setdefault(edge['from'], []).append(edge)
        adjacency.setdefault(edge['to'], []).append(edge)
    visited: set[str] = set()
    chains: list[list[list[float]]] = []

    def trace(start_node: str, first_edge: dict[str, Any]) -> None:
        node = start_node
        edge = first_edge
        points: list[list[float]] = []
        while edge and edge['id'] not in visited:
            visited.add(edge['id'])
            geometry = edge['geometry']
            oriented = geometry if edge['from'] == node else list(reversed(geometry))
            if not points:
                points.extend([[float(point[0]), float(point[1])] for point in oriented])
            else:
                points.extend([[float(point[0]), float(point[1])] for point in oriented[1:]])
            next_node = edge['to'] if edge['from'] == node else edge['from']
            candidates = [item for item in adjacency.get(next_node, []) if item['id'] not in visited]
            if len(adjacency.get(next_node, [])) != 2 or not candidates:
                break
            node, edge = next_node, candidates[0]
        cleaned = _clean_cad_points(points)
        if len(cleaned) >= 2:
            chains.append(cleaned)

    for node, incident in adjacency.items():
        if len(incident) == 2:
            continue
        for edge in incident:
            if edge['id'] not in visited:
                trace(node, edge)
    for edge in selected:
        if edge['id'] not in visited:
            trace(edge['from'], edge)
    return chains


def _clean_cad_points(points: list[list[float]]) -> list[list[float]]:
    """Remove detector jitter and square only corners already close to orthogonal."""
    unique: list[list[float]] = []
    for point in points:
        item = [float(point[0]), float(point[1])]
        if not unique or math.dist(unique[-1], item) > 0.8:
            unique.append(item)
    if len(unique) < 3:
        return [[round(x, 1), round(y, 1)] for x, y in unique]

    def axis_kind(a: list[float], b: list[float]) -> str:
        dx, dy = b[0] - a[0], b[1] - a[1]
        length = math.hypot(dx, dy)
        if length < 8:
            return ''
        tolerance = max(1.0, length * 0.035)
        if abs(dy) <= tolerance:
            return 'H'
        if abs(dx) <= tolerance:
            return 'V'
        return ''

    for _ in range(2):
        for index in range(1, len(unique) - 1):
            incoming = axis_kind(unique[index - 1], unique[index])
            outgoing = axis_kind(unique[index], unique[index + 1])
            if incoming == 'H' and outgoing == 'V':
                unique[index] = [unique[index + 1][0], unique[index - 1][1]]
            elif incoming == 'V' and outgoing == 'H':
                unique[index] = [unique[index - 1][0], unique[index + 1][1]]
            elif incoming == 'H' and outgoing == 'H':
                unique[index][1] = (unique[index - 1][1] + unique[index + 1][1]) / 2.0
            elif incoming == 'V' and outgoing == 'V':
                unique[index][0] = (unique[index - 1][0] + unique[index + 1][0]) / 2.0

    simplified = [unique[0]]
    for index in range(1, len(unique) - 1):
        a, b, c = simplified[-1], unique[index], unique[index + 1]
        ab = (b[0] - a[0], b[1] - a[1])
        bc = (c[0] - b[0], c[1] - b[1])
        la, lb = math.hypot(*ab), math.hypot(*bc)
        cross = abs(ab[0] * bc[1] - ab[1] * bc[0])
        dot = ab[0] * bc[0] + ab[1] * bc[1]
        if not (la > 1 and lb > 1 and dot > 0 and cross / (la * lb) < 0.035):
            simplified.append(b)
    simplified.append(unique[-1])

    # Ramer-Douglas-Peucker: remove small hand-drawn / detector zig-zags while
    # preserving actual corners and branches. Tolerance is in source pixels.
    tolerance = max(2.4, min(1200.0, 850.0) * 0.006)

    def distance_to_segment(point, start, end):
        dx, dy = end[0] - start[0], end[1] - start[1]
        length_sq = dx * dx + dy * dy
        if length_sq < 1e-9:
            return math.dist(point, start)
        t = max(0.0, min(1.0, ((point[0] - start[0]) * dx + (point[1] - start[1]) * dy) / length_sq))
        projection = (start[0] + t * dx, start[1] + t * dy)
        return math.dist(point, projection)

    def rdp(values):
        if len(values) <= 2:
            return values
        max_distance, split = 0.0, 0
        for index in range(1, len(values) - 1):
            distance = distance_to_segment(values[index], values[0], values[-1])
            if distance > max_distance:
                max_distance, split = distance, index
        if max_distance <= tolerance:
            return [values[0], values[-1]]
        return rdp(values[:split + 1])[:-1] + rdp(values[split:])

    return [[round(x, 1), round(y, 1)] for x, y in rdp(simplified)]


def _sheet_layout(width: int, height: int) -> tuple[float, float, float]:
    pagew, pageh = 1200.0, 850.0
    draw_x, draw_y, draw_w, draw_h = 36.0, 88.0, 1128.0, 652.0
    scale = min(draw_w / max(width, 1), draw_h / max(height, 1))
    tx = draw_x + (draw_w - width * scale) / 2.0
    ty = draw_y + (draw_h - height * scale) / 2.0
    return scale, tx, ty


def _semantic_route_chains(semantic_routes: list[dict[str, Any]] | None) -> list[list[list[float]]]:
    """Validate semantic centre-lines before they are used as primary CAD geometry."""
    result: list[list[list[float]]] = []
    for route in semantic_routes or []:
        if not isinstance(route, dict) or not route.get('include', True):
            continue
        try:
            confidence = float(route.get('confidence', 0))
        except (TypeError, ValueError):
            continue
        if confidence < 35:
            continue
        raw_points = route.get('points')
        if not isinstance(raw_points, list) or len(raw_points) < 2:
            continue
        points: list[list[float]] = []
        for raw in raw_points[:160]:
            if not isinstance(raw, (list, tuple)) or len(raw) < 2:
                continue
            try:
                point = [float(raw[0]), float(raw[1])]
            except (TypeError, ValueError):
                continue
            if not all(math.isfinite(value) for value in point):
                continue
            if not points or math.dist(points[-1], point) >= 2.0:
                points.append(point)
        if len(points) >= 2 and sum(math.dist(points[i], points[i + 1]) for i in range(len(points) - 1)) >= 12:
            result.append(_clean_cad_points(points))
    return result



def _point_to_segment_distance(point: tuple[float, float], a: list[float], b: list[float]) -> float:
    px, py = point
    dx, dy = float(b[0]) - float(a[0]), float(b[1]) - float(a[1])
    length_sq = dx * dx + dy * dy
    if length_sq <= 1e-9:
        return math.hypot(px - float(a[0]), py - float(a[1]))
    t = max(0.0, min(1.0, ((px - float(a[0])) * dx + (py - float(a[1])) * dy) / length_sq))
    return math.hypot(px - (float(a[0]) + t * dx), py - (float(a[1]) + t * dy))


def validate_primary_semantic_routes(semantic_routes: list[dict[str, Any]] | None,
                                     ink: np.ndarray, text_mask: np.ndarray,
                                     primary_edges: list[dict[str, Any]],
                                     min_dimension: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Validate Qwen route segments independently against source ink and OCR masks.

    Earlier builds rejected an entire polyline when one of its segments touched
    an OCR box, and required 30% sampled-pixel coverage with a 7x7 halo. That
    discarded good pipe routes near faint pencil strokes and labels. This
    version validates each segment separately, uses a moderate 9x9 support halo,
    and drops only the text-crossing segment; other verified portions survive.
    """
    h, w = ink.shape[:2]
    ink_dilated = cv2.dilate(ink, np.ones((9, 9), np.uint8), iterations=1)
    graph_segments = []
    for edge in primary_edges:
        edge_points = edge.get('geometry') or []
        for a, b in zip(edge_points, edge_points[1:]):
            graph_segments.append((a, b))
    accepted: list[dict[str, Any]] = []
    reasons: dict[str, int] = {}
    route_diagnostics: list[dict[str, Any]] = []
    min_length = max(16.0, float(min_dimension) * 0.010)
    min_piece_length = max(9.0, float(min_dimension) * 0.006)

    def bump(reason: str) -> None:
        reasons[reason] = reasons.get(reason, 0) + 1

    def duplicate_ratio_for(points: list[list[float]]) -> float:
        samples: list[tuple[float, float]] = []
        for a, b in zip(points, points[1:]):
            length = math.dist(a, b)
            count = max(2, int(length / 4.0) + 1)
            samples.extend((a[0] + (b[0]-a[0])*t, a[1] + (b[1]-a[1])*t)
                           for t in np.linspace(0.0, 1.0, count))
        if not graph_segments or not samples:
            return 0.0
        hits = sum(1 for point in samples if any(
            _point_to_segment_distance(point, a, b) <= 5.5 for a, b in graph_segments
        ))
        return hits / len(samples)

    for index, route in enumerate(semantic_routes or []):
        diag: dict[str, Any] = {'id': str(route.get('id') or f'Q{index+1}') if isinstance(route, dict) else f'Q{index+1}'}
        if not isinstance(route, dict) or route.get('include') is False:
            bump('not-included')
            diag.update({'decision': 'reject', 'reason': 'not-included'})
            route_diagnostics.append(diag)
            continue
        try:
            confidence = float(route.get('confidence', 60))
        except (TypeError, ValueError):
            confidence = 0.0
        if confidence < 35:
            bump('low-confidence')
            diag.update({'decision': 'reject', 'reason': 'low-confidence'})
            route_diagnostics.append(diag)
            continue
        raw_points = route.get('points')
        if not isinstance(raw_points, list) or len(raw_points) < 2:
            bump('invalid-points')
            diag.update({'decision': 'reject', 'reason': 'invalid-points'})
            route_diagnostics.append(diag)
            continue
        points: list[list[float]] = []
        valid_bounds = True
        for raw in raw_points[:64]:
            try:
                x, y = float(raw[0]), float(raw[1])
            except (TypeError, ValueError, IndexError):
                valid_bounds = False
                break
            if not math.isfinite(x) or not math.isfinite(y) or x < -2 or y < -2 or x > w + 2 or y > h + 2:
                valid_bounds = False
                break
            point = [max(0.0, min(w - 1.0, x)), max(0.0, min(h - 1.0, y))]
            if not points or math.dist(points[-1], point) >= 2.0:
                points.append(point)
        if not valid_bounds or len(points) < 2:
            bump('invalid-bounds')
            diag.update({'decision': 'reject', 'reason': 'invalid-bounds'})
            route_diagnostics.append(diag)
            continue

        kept_fragments: list[list[list[float]]] = []
        current: list[list[float]] = []
        support_by_fragment: list[list[float]] = []
        text_by_fragment: list[list[float]] = []
        rejected_segment_reasons: list[str] = []
        for a, b in zip(points, points[1:]):
            length = math.dist(a, b)
            if length < min_piece_length:
                if len(current) >= 2:
                    kept_fragments.append(current); current = []
                rejected_segment_reasons.append('short-segment')
                continue
            overlap, through = _segment_text_mask_metrics((a[0], a[1], b[0], b[1]), text_mask, ink_dilated)
            support = _sample_line_support(ink_dilated, a[0], a[1], b[0], b[1])
            # Segments mostly inside an OCR region are text strokes unless a
            # strong two-sided continuation demonstrates an actual pipe.
            if overlap >= 0.08 and not through:
                if len(current) >= 2:
                    kept_fragments.append(current); current = []
                rejected_segment_reasons.append('text-overlap')
                continue
            # Model confidence cannot substitute for visible ink along the route.
            support_floor = 0.70
            if support < support_floor:
                if len(current) >= 2:
                    kept_fragments.append(current); current = []
                rejected_segment_reasons.append('weak-source-ink')
                continue
            if current and math.dist(current[-1], a) <= 2.5:
                current.append(b)
            else:
                if len(current) >= 2:
                    kept_fragments.append(current)
                current = [a, b]
            support_by_fragment.append([support * length, length])
            text_by_fragment.append([overlap * length, length])
        if len(current) >= 2:
            kept_fragments.append(current)

        promoted_for_route = 0
        fragment_diagnostics = []
        for frag_index, fragment in enumerate(kept_fragments, 1):
            length = sum(math.dist(a, b) for a, b in zip(fragment, fragment[1:]))
            if length < min_length:
                bump('short-after-filter')
                continue
            fragment_support_sum = 0.0
            fragment_text_sum = 0.0
            for fa, fb in zip(fragment, fragment[1:]):
                flen = math.dist(fa, fb)
                fsupport = _sample_line_support(ink_dilated, fa[0], fa[1], fb[0], fb[1])
                foverlap, _fthrough = _segment_text_mask_metrics((fa[0], fa[1], fb[0], fb[1]), text_mask, ink_dilated)
                fragment_support_sum += fsupport * flen
                fragment_text_sum += foverlap * flen
            support = fragment_support_sum / max(length, 1.0)
            text_ratio = fragment_text_sum / max(length, 1.0)
            duplicate = duplicate_ratio_for(fragment)
            # Only remove near-exact duplicates. Qwen often supplies a longer
            # or more continuous centreline than the detector graph.
            if duplicate >= 0.90:
                bump('opencv-duplicate')
                fragment_diagnostics.append({'length': round(length, 1), 'support': round(support, 3),
                                             'duplicate': round(duplicate, 3), 'decision': 'duplicate'})
                continue
            accepted.append({
                'id': str(route.get('id') or f'QPRIMARY{index+1}') + (f'_{frag_index}' if len(kept_fragments) > 1 else ''),
                'points': fragment, 'confidence': confidence,
                'ink_support': round(support, 3),
                'text_overlap': round(text_ratio, 3),
                'opencv_duplicate_ratio': round(duplicate, 3),
                'include': True, 'source': 'qwen3-vl-validated',
                'split_from_text_or_weak_segment': bool(rejected_segment_reasons),
            })
            promoted_for_route += 1
            fragment_diagnostics.append({'length': round(length, 1), 'support': round(support, 3),
                                         'text_overlap': round(text_ratio, 3),
                                         'duplicate': round(duplicate, 3), 'decision': 'accept'})
        if promoted_for_route:
            bump('accepted')
            decision, reason = 'accept', 'ink-supported-fragment'
        else:
            for reason_item in rejected_segment_reasons:
                bump(reason_item)
            decision = 'reject'
            reason = rejected_segment_reasons[0] if rejected_segment_reasons else 'no-valid-fragment'
        diag.update({'decision': decision, 'reason': reason,
                     'rejected_segments': rejected_segment_reasons,
                     'accepted_fragments': promoted_for_route,
                     'fragments': fragment_diagnostics})
        route_diagnostics.append(diag)

    return accepted, {
        'candidate_routes': len(semantic_routes or []),
        'accepted_routes': len(accepted),
        'accepted_source_routes': reasons.get('accepted', 0),
        'reasons': reasons,
        'min_length_px': round(min_length, 1),
        'minimum_ink_support': 0.70,
        'ink_support_kernel': '9x9',
        'route_diagnostics': route_diagnostics,
    }


def _annotation_export_kind(annotation: dict[str, Any]) -> str | None:
    """Return VERIFIED_TEXT or TEXT_REVIEW for visible OCR content."""
    text = re.sub(r'\s+', ' ', str(annotation.get('text') or '')).strip()
    box = annotation.get('bbox') or {}
    if not text or not all(key in box for key in ('x', 'y', 'w', 'h')):
        return None
    if annotation.get('verified') and annotation.get('include', True):
        return 'VERIFIED_TEXT'
    try:
        confidence = float(annotation.get('confidence', 0) or 0)
    except (TypeError, ValueError):
        confidence = 0.0
    source = str(annotation.get('source') or '')
    if source == 'qwen3-vl-block' or (confidence >= 38 and text != '?'):
        return 'TEXT_REVIEW'
    return None


def _primary_semantic_chains(primary_routes: list[dict[str, Any]] | None) -> list[list[list[float]]]:
    return [route['points'] for route in (primary_routes or [])
            if isinstance(route, dict) and route.get('include', True)
            and isinstance(route.get('points'), list) and len(route['points']) >= 2]

def build_clean_svg(width:int,height:int,edges:list[dict],annotations:list[dict],title='Трубопроводная схема', semantic_routes: list[dict[str, Any]] | None = None, semantic_status: dict[str, Any] | None = None, primary_semantic_routes: list[dict[str, Any]] | None = None) -> str:
    """Create a clean A3 CAD sheet: uniform linework and editable OCR text."""
    pagew, pageh = 1200, 850
    scale, tx, ty = _sheet_layout(width, height)
    line_width = max(0.18, 0.62 / max(scale, 0.001))
    out=[
        f'<svg xmlns="http://www.w3.org/2000/svg" width="420mm" height="297mm" viewBox="0 0 {pagew} {pageh}">',
        '<rect width="1200" height="850" fill="#fff"/>',
        '<g fill="none" stroke="#15191d" stroke-width="1.0">',
        '<rect x="24" y="24" width="1152" height="802"/>',
        '<path d="M 36 78 H 1164 M 36 88 H 1164 M 36 740 H 1164 M 24 760 H 1176 M 830 760 V 826"/>',
        '<rect x="36" y="88" width="1128" height="652" stroke="#aeb5bb" stroke-width="0.55"/>',
        '<rect x="1010" y="32" width="154" height="34" stroke-width="0.65"/>',
        '<path d="M 1010 49 H 1164" stroke-width="0.55"/>',
        '</g>',
        f'<text x="40" y="52" font-family="Arial,sans-serif" font-size="16" font-weight="bold" fill="#15191d">{xml_escape(title.upper())}</text>',
        '<text x="40" y="68" font-family="Arial,sans-serif" font-size="7.5" fill="#555e66">АВТОМАТИЧЕСКАЯ ВЕКТОРНАЯ РЕКОНСТРУКЦИЯ · ИСХОДНЫЙ МАСШТАБ НЕ КАЛИБРОВАН</text>',
        '<text x="1022" y="44" font-family="Arial,sans-serif" font-size="7" fill="#5b646b">ФОРМАТ</text>',
        '<text x="1022" y="61" font-family="Arial,sans-serif" font-size="10" font-weight="bold" fill="#15191d">A3 · ЛИСТ 1/1</text>',
        f'<g transform="translate({tx:.3f} {ty:.3f}) scale({scale:.7f})" fill="none" stroke="#15191d" stroke-width="{line_width:.4f}" stroke-linecap="round" stroke-linejoin="round">'
    ]
    # The primary drawing must not depend on a vision model's incomplete or
    # geometrically degenerate route list. Use the detector graph after its
    # topology/length/symbol-stub selection. Every usable Qwen trajectory also
    # remains visible in the frozen QWEN_REVIEW layer, never silently promoted.
    clean_chains = _cad_edge_chains(edges)
    semantic_primary_chains = _primary_semantic_chains(primary_semantic_routes)
    for chain in clean_chains + semantic_primary_chains:
        pts=' '.join(f'{float(point[0]):.2f},{float(point[1]):.2f}' for point in chain)
        out.append(f'<polyline points="{pts}"/>')
    out.append('</g>')
    # Preserve every non-primary detector fragment on an explicit dashed layer.
    # This does not claim that review fragments are connected pipe geometry.
    review_chains = _cad_edge_chains([
        {**edge, 'cad_include': True}
        for edge in edges
        if not edge.get('cad_include', edge.get('component_role') == 'line_structure')
        and edge.get('cad_reason') != 'text-or-annotation'
        and edge.get('component_role') != 'text_or_annotation'
        and edge.get('suggested_role') != 'text_or_dimension'
    ])
    if review_chains:
        out.append(f'<g data-layer="DETAIL_REVIEW" fill="none" stroke="#85919a" stroke-width="{max(0.14, line_width * 0.78):.4f}" stroke-dasharray="5 4" stroke-linecap="round" stroke-linejoin="round" transform="translate({tx:.3f} {ty:.3f}) scale({scale:.7f})">')
        for chain in review_chains:
            pts=' '.join(f'{float(point[0]):.2f},{float(point[1]):.2f}' for point in chain)
            out.append(f'<polyline points="{pts}"/>')
        out.append('</g>')
    primary_route_ids = {str(route.get('id')) for route in (primary_semantic_routes or [])}
    qwen_review_chains: list[list[list[float]]] = []
    for route in (semantic_routes or []):
        if not isinstance(route, dict) or str(route.get('id')) in primary_route_ids:
            continue
        # Even routes that Qwen itself marked uncertain/not-included are shown
        # on a review-only layer. This increases visual recall without silently
        # adding them to the main network or changing their validation status.
        try:
            confidence = float(route.get('confidence', 0) or 0)
        except (TypeError, ValueError):
            confidence = 0.0
        if confidence < 20:
            continue
        raw_points = route.get('points')
        if not isinstance(raw_points, list) or len(raw_points) < 2:
            continue
        # Keep only traces located on the source page. Invalid coordinate
        # spaces must not be exported around the centre of the CAD sheet.
        valid_points = []
        for point in raw_points[:160]:
            if not isinstance(point, (list, tuple)) or len(point) < 2:
                continue
            try:
                px, py = float(point[0]), float(point[1])
            except (TypeError, ValueError):
                continue
            if math.isfinite(px) and math.isfinite(py) and 0 <= px <= width and 0 <= py <= height:
                valid_points.append([px, py])
        if len(valid_points) < 2:
            continue
        display_route = {**route, 'points': valid_points, 'include': True, 'confidence': max(35.0, confidence)}
        qwen_review_chains.extend(_semantic_route_chains([display_route]))
    if qwen_review_chains:
        out.append(f'<g data-layer="QWEN_REVIEW" fill="none" stroke="#9a7caf" stroke-width="{max(0.13, line_width * 0.72):.4f}" stroke-dasharray="7 5" stroke-linecap="round" stroke-linejoin="round" transform="translate({tx:.3f} {ty:.3f}) scale({scale:.7f})">')
        for chain in qwen_review_chains:
            pts=' '.join(f'{float(point[0]):.2f},{float(point[1]):.2f}' for point in chain)
            out.append(f'<polyline points="{pts}"/>')
        out.append('</g>')
    if not clean_chains and not semantic_primary_chains:
        out.append('<text x="600" y="404" text-anchor="middle" font-family="Arial,sans-serif" font-size="13" font-weight="bold" fill="#a45f2a">НЕ НАЙДЕНЫ ОСНОВНЫЕ ГЕОМЕТРИЧЕСКИЕ ЛИНИИ</text>')
        detail = (semantic_status or {}).get('error') or 'Проверьте исходное изображение и параметры выделения геометрии.'
        hint = (semantic_status or {}).get('hint') or 'Результаты Qwen сохранены отдельно для проверки.'
        out.append(f'<text x="600" y="426" text-anchor="middle" font-family="Arial,sans-serif" font-size="7.5" fill="#6b747a">{xml_escape(str(detail)[:150])}</text>')
        out.append(f'<text x="600" y="442" text-anchor="middle" font-family="Arial,sans-serif" font-size="7.5" fill="#6b747a">{xml_escape(str(hint)[:150])}</text>')

    # OCR output is rendered as editable typography without a rectangular
    # backplate; a thin white text stroke preserves legibility over linework.
    for annotation in annotations:
        export_kind = _annotation_export_kind(annotation)
        if not export_kind:
            continue
        box=annotation.get('bbox') or {}
        # Row-level OCR annotations (e.g. a numbered table row) carry a bbox
        # for the whole row. Centre anchoring shifts every value toward the
        # middle of the row; keep the transcript anchored at its true left edge.
        x=tx+float(box.get('x',0))*scale
        y=ty+(float(box.get('y',0))+float(box.get('h',0)))*scale
        label=str(annotation['text'])
        label_width=max(24.0, min(220.0, len(label)*4.8+8.0))
        text_color = '#15191d' if export_kind == 'VERIFIED_TEXT' else '#8b6334'
        font_size = 8 if export_kind == 'VERIFIED_TEXT' else 7
        font_weight = '600' if export_kind == 'VERIFIED_TEXT' else '400'
        out.append(f'<text data-layer="{export_kind}" x="{x:.2f}" y="{y+1.0:.2f}" font-family="Arial,sans-serif" font-size="{font_size}" font-weight="{font_weight}" text-anchor="start" fill="{text_color}" style="paint-order:stroke;stroke:#fff;stroke-width:2px;stroke-linejoin:round">{xml_escape(label)}</text>')

    out += [
        '<text x="40" y="783" font-family="Arial,sans-serif" font-size="8" font-weight="bold" fill="#15191d">ОБОЗНАЧЕНИЯ И ПРИМЕЧАНИЯ</text>',
        '<text x="40" y="801" font-family="Arial,sans-serif" font-size="7" fill="#505960">Надписи OCR преобразованы в редактируемый текст. Геометрия показана отдельными CAD-полилиниями.</text>',
        '<text x="40" y="816" font-family="Arial,sans-serif" font-size="7" fill="#505960">Проверьте узлы, пересечения и размеры по оригиналу перед изготовлением или монтажом.</text>',
        '<text x="850" y="783" font-family="Arial,sans-serif" font-size="7" fill="#5b646b">ТИП ДОКУМЕНТА</text>',
        '<text x="850" y="801" font-family="Arial,sans-serif" font-size="9" font-weight="bold" fill="#15191d">СХЕМА ТРУБОПРОВОДА</text>',
        '<text x="850" y="816" font-family="Arial,sans-serif" font-size="7" fill="#505960">МАСШТАБ: НЕ ОПРЕДЕЛЁН · СТАТУС: ПРОВЕРИТЬ</text>',
        '</svg>'
    ]
    return '\n'.join(out)

def xml_escape(s:str)->str:
    return str(s).replace('&','&amp;').replace('<','&lt;').replace('>','&gt;').replace('"','&quot;')


def build_dxf(width:int,height:int,edges:list[dict],annotations:list[dict], semantic_routes: list[dict[str, Any]] | None = None, primary_semantic_routes: list[dict[str, Any]] | None = None) -> str:
    """Export the same A3 sheet layout to AutoCAD-compatible millimetre units."""
    pagew, pageh = 1200.0, 850.0
    scale, tx, ty = _sheet_layout(width, height)

    def page_to_mm(point):
        x, y = point
        return (x * 420.0 / pagew, (pageh - y) * 297.0 / pageh)

    def dxf_text(layer, text, x, y, height_mm):
        value = re.sub(r'[\r\n\x00]+', ' ', str(text or '')).strip()[:240]
        if not value:
            return []
        return ['0','TEXT','100','AcDbEntity','8',layer,'100','AcDbText',
                '10',f'{x:.3f}','20',f'{y:.3f}','30','0',
                '40',f'{height_mm:.3f}','1',value]

    def dxf_polyline(layer, points, closed=False, lineweight=13):
        if len(points) < 2:
            return []
        out=['0','LWPOLYLINE','100','AcDbEntity','8',layer,'100','AcDbPolyline',
             '370',str(lineweight),'90',str(len(points)),'70','1' if closed else '0']
        for point in points:
            x,y=page_to_mm(point)
            out += ['10',f'{x:.3f}','20',f'{y:.3f}']
        return out

    d=['0','SECTION','2','HEADER','9','$ACADVER','1','AC1021',
       '9','$INSUNITS','70','4','0','ENDSEC',
       '0','SECTION','2','TABLES',
       '0','TABLE','2','LTYPE','5','5','330','0','100','AcDbSymbolTable','70','1',
       '0','LTYPE','5','14','330','5','100','AcDbSymbolTableRecord','100','AcDbLinetypeTableRecord',
       '2','CONTINUOUS','70','0','3','Solid line','72','65','73','0','40','0.0',
       '0','ENDTAB',
       '0','TABLE','2','LAYER','5','2','330','0','100','AcDbSymbolTable','70','7']
    for handle, (name, colour, lineweight, flags) in enumerate([
        ('SHEET',7,13,0),('PIPE_MAIN',7,13,0),('DETAIL_REVIEW',8,9,1),('QWEN_REVIEW',30,9,1),('VERIFIED_TEXT',7,13,0),('TEXT_REVIEW',30,9,1),('NOTES',8,9,0)
    ], start=32):
        d += ['0','LAYER','5',format(handle,'X'),'330','2','100','AcDbSymbolTableRecord',
              '100','AcDbLayerTableRecord','2',name,'70',str(flags),'62',str(colour),'6','CONTINUOUS','370',str(lineweight)]
    d += ['0','ENDTAB','0','ENDSEC','0','SECTION','2','ENTITIES']

    # A3 frame, title rules and simple technical title block.
    d += dxf_polyline('SHEET',[(24,24),(1176,24),(1176,826),(24,826)],True)
    d += dxf_polyline('SHEET',[(36,78),(1164,78)])
    d += dxf_polyline('SHEET',[(36,88),(1164,88)])
    d += dxf_polyline('SHEET',[(36,740),(1164,740)])
    d += dxf_polyline('SHEET',[(24,760),(1176,760)])
    d += dxf_polyline('SHEET',[(830,760),(830,826)])
    d += dxf_polyline('SHEET',[(36,88),(1164,88),(1164,740),(36,740)],True,9)
    d += dxf_polyline('SHEET',[(1010,32),(1164,32),(1164,66),(1010,66)],True,9)
    d += dxf_polyline('SHEET',[(1010,49),(1164,49)],False,9)

    # Primary CAD geometry comes from the selected OpenCV topology graph. This
    # selection already suppresses short symbol strokes and retains coherent
    # line paths; Qwen is deliberately not allowed to replace it wholesale.
    clean_chains = _cad_edge_chains(edges)
    semantic_primary_chains = _primary_semantic_chains(primary_semantic_routes)
    for chain in clean_chains + semantic_primary_chains:
        page_points=[(tx+float(point[0])*scale,ty+float(point[1])*scale) for point in chain]
        d += dxf_polyline('PIPE_MAIN',page_points,False,13)

    # Keep rejected/ambiguous detector fragments on a frozen layer.
    for edge in edges:
        if edge.get('cad_include', edge.get('component_role') == 'line_structure'):
            continue
        geometry = edge.get('geometry') or []
        if len(geometry) >= 2:
            page_points=[(tx+float(point[0])*scale,ty+float(point[1])*scale) for point in geometry]
            d += dxf_polyline('DETAIL_REVIEW',page_points,False,9)

    # Semantic traces from Qwen are useful diagnostics, but are not trusted as
    # primary geometry until their coordinates and coverage are validated.
    # They are therefore preserved on a separate frozen layer.
    primary_ids = {str(route.get('id')) for route in (primary_semantic_routes or [])}
    for route in (semantic_routes or []):
        if not isinstance(route, dict) or str(route.get('id')) in primary_ids:
            continue
        try:
            confidence = float(route.get('confidence', 0) or 0)
        except (TypeError, ValueError):
            confidence = 0.0
        if confidence < 20:
            continue
        raw_points = route.get('points')
        if not isinstance(raw_points, list) or len(raw_points) < 2:
            continue
        valid_points = []
        for point in raw_points[:160]:
            if not isinstance(point, (list, tuple)) or len(point) < 2:
                continue
            try:
                px, py = float(point[0]), float(point[1])
            except (TypeError, ValueError):
                continue
            if math.isfinite(px) and math.isfinite(py) and 0 <= px <= width and 0 <= py <= height:
                valid_points.append([px, py])
        if len(valid_points) < 2:
            continue
        # Preserve uncertain Qwen trajectories as frozen review entities.
        # They are deliberately not promoted to PIPE_MAIN here.
        display_route = {**route, 'points': valid_points, 'include': True, 'confidence': max(35.0, confidence)}
        chain = _semantic_route_chains([display_route])
        if not chain:
            continue
        page_points=[(tx+float(point[0])*scale,ty+float(point[1])*scale) for point in chain[0]]
        d += dxf_polyline('QWEN_REVIEW',page_points,False,9)

    for annotation in annotations:
        export_kind = _annotation_export_kind(annotation)
        if not export_kind:
            continue
        box=annotation.get('bbox') or {}
        # DXF TEXT defaults to left/baseline alignment. Keep the insertion
        # point at the source bbox left edge; subtracting an estimated string
        # width was moving left-column digits toward the centre of the sheet.
        px=tx+float(box.get('x',0))*scale
        py=ty+(float(box.get('y',0))+float(box.get('h',0)))*scale
        x,y=page_to_mm((px,py))
        text=str(annotation['text'])
        d += dxf_text(export_kind,text,x,y,3.0 if export_kind == 'VERIFIED_TEXT' else 2.7)

    d += dxf_text('NOTES','ТРУБОПРОВОДНАЯ СХЕМА',page_to_mm((40,52))[0],page_to_mm((40,52))[1],5.6)
    d += dxf_text('NOTES','АВТОМАТИЧЕСКАЯ ВЕКТОРНАЯ РЕКОНСТРУКЦИЯ - МАСШТАБ НЕ КАЛИБРОВАН',page_to_mm((40,68))[0],page_to_mm((40,68))[1],2.6)
    d += dxf_text('NOTES','ФОРМАТ',page_to_mm((1022,44))[0],page_to_mm((1022,44))[1],2.4)
    d += dxf_text('NOTES','A3 - ЛИСТ 1/1',page_to_mm((1022,61))[0],page_to_mm((1022,61))[1],3.3)
    d += dxf_text('NOTES','ОБОЗНАЧЕНИЯ И ПРИМЕЧАНИЯ',page_to_mm((40,783))[0],page_to_mm((40,783))[1],2.8)
    d += dxf_text('NOTES','OCR LABELS EXPORTED AS EDITABLE CAD TEXT; PIPE GEOMETRY IS ON A SEPARATE LAYER.',page_to_mm((40,801))[0],page_to_mm((40,801))[1],2.2)
    d += dxf_text('NOTES','VERIFY CONNECTIONS AND DIMENSIONS AGAINST THE ORIGINAL BEFORE CONSTRUCTION.',page_to_mm((40,816))[0],page_to_mm((40,816))[1],2.2)
    d += dxf_text('NOTES','ТИП ДОКУМЕНТА',page_to_mm((850,783))[0],page_to_mm((850,783))[1],2.3)
    d += dxf_text('NOTES','СХЕМА ТРУБОПРОВОДА',page_to_mm((850,801))[0],page_to_mm((850,801))[1],3.0)
    d += dxf_text('NOTES','МАСШТАБ: НЕ ОПРЕДЕЛЁН - СТАТУС: ПРОВЕРИТЬ',page_to_mm((850,816))[0],page_to_mm((850,816))[1],2.1)
    d += ['0','ENDSEC','0','EOF']
    return '\n'.join(d)+'\n'

def _build_join_candidates(nodes: list[dict[str, Any]], edges: list[dict[str, Any]],
                           min_gap: float = 4.5, max_gap: float = 45.0,
                           image_size: tuple[int, int] | None = None) -> list[dict[str, Any]]:
    """Return review-only endpoint continuation proposals.

    Unlike the former implementation, this diagnostic considers both
    ``line_structure`` and ``ambiguous`` components and does not discard a
    short detector fragment solely because its length is below 25 px. A
    proposal is never auto-joined: the UI requires an explicit user action.
    Text/annotation components are excluded, competing matches are flagged,
    and candidates near the image border or OCR regions remain review-only.
    """
    node_by_id = {str(node.get('id')): node for node in nodes}
    edge_at: dict[str, dict[str, Any]] = {}
    allowed_roles = {'line_structure', 'ambiguous'}
    for edge in edges:
        role = str(edge.get('component_role') or 'ambiguous')
        reason = str(edge.get('cad_reason') or '')
        if role not in allowed_roles or reason == 'text-or-annotation':
            continue
        for node_id in (str(edge.get('from', '')), str(edge.get('to', ''))):
            if node_id and node_id not in edge_at:
                edge_at[node_id] = edge

    def polyline_length(geometry: list[list[float]]) -> float:
        return sum(math.dist(a, b) for a, b in zip(geometry, geometry[1:]))

    def endpoint_geometry(node_id: str, edge: dict[str, Any]):
        geometry = edge.get('geometry') or []
        if len(geometry) < 2:
            return None
        if str(edge.get('from')) == node_id:
            endpoint = geometry[0]
            inner_points = geometry[1:]
        elif str(edge.get('to')) == node_id:
            endpoint = geometry[-1]
            inner_points = list(reversed(geometry[:-1]))
        else:
            return None
        endpoint_array = np.array(endpoint, dtype=float)
        inner = None
        for candidate in inner_points:
            candidate_array = np.array(candidate, dtype=float)
            if float(np.linalg.norm(candidate_array - endpoint_array)) >= 2.0:
                inner = candidate_array
                break
        if inner is None:
            return None
        vector = inner - endpoint_array
        norm = float(np.linalg.norm(vector))
        if norm < 1.0:
            return None
        return endpoint_array, vector / norm, geometry, polyline_length(geometry)

    def endpoint_hits_polyline(point: np.ndarray, geometry: list[list[float]],
                               tolerance: float = 4.0) -> bool:
        for a_raw, b_raw in zip(geometry, geometry[1:]):
            a = np.array(a_raw, dtype=float)
            b = np.array(b_raw, dtype=float)
            delta = b - a
            length_sq = float(np.dot(delta, delta))
            if length_sq < 1e-8:
                continue
            t = float(np.dot(point - a, delta) / length_sq)
            if not 0.04 < t < 0.96:
                continue
            projection = a + t * delta
            if float(np.linalg.norm(point - projection)) <= tolerance:
                return True
        return False

    open_nodes = [node for node in nodes
                  if int(node.get('degree', 0)) == 1 and str(node.get('id')) in edge_at]
    endpoints = []
    for node in open_nodes:
        node_id = str(node['id'])
        edge = edge_at[node_id]
        geometry = endpoint_geometry(node_id, edge)
        if geometry is None:
            continue
        point, inward, edge_geometry, edge_length = geometry
        # Suppress tiny OCR ticks and detector noise; short pipe fragments
        # (e.g. 14-24 px) remain eligible for review.
        if edge_length < 8.0:
            continue
        endpoints.append({
            'node_id': node_id,
            'edge': edge,
            'point': point,
            'inward': inward,
            'geometry': edge_geometry,
            'length': edge_length,
            'role': str(edge.get('component_role') or 'ambiguous'),
            'reason': str(edge.get('cad_reason') or ''),
            'ink_support': float(edge.get('ink_support', 0.0) or 0.0),
            'ocr_overlap': float(edge.get('ocr_overlap', 0.0) or 0.0),
            'text_crossing': bool(edge.get('text_crossing')),
        })

    raw_candidates: list[dict[str, Any]] = []
    width = int(image_size[0]) if image_size else None
    height = int(image_size[1]) if image_size else None
    for index, a in enumerate(endpoints):
        edge_a = a['edge']
        for b in endpoints[index + 1:]:
            edge_b = b['edge']
            if str(edge_a.get('id')) == str(edge_b.get('id')):
                continue
            component_a = str(edge_a.get('component_id') or '')
            component_b = str(edge_b.get('component_id') or '')
            if component_a and component_a == component_b:
                continue

            gap = b['point'] - a['point']
            distance = float(np.linalg.norm(gap))
            if distance < min_gap or distance > max_gap or distance < 1e-6:
                continue
            gap_unit = gap / distance
            inward_a = a['inward']
            inward_b = b['inward']

            # Do not suggest endpoint-to-interior joins, including bent
            # polylines whose intermediate segment passes through the gap.
            if endpoint_hits_polyline(b['point'], a['geometry']) or endpoint_hits_polyline(a['point'], b['geometry']):
                continue

            dot_a = float(np.dot(inward_a, gap_unit))
            dot_b = float(np.dot(inward_b, -gap_unit))
            lateral_a = abs(float(inward_a[0] * gap_unit[1] - inward_a[1] * gap_unit[0])) * distance
            lateral_b = abs(float(inward_b[0] * gap_unit[1] - inward_b[1] * gap_unit[0])) * distance
            tangent_dot = float(np.dot(inward_a, inward_b))
            lateral = max(lateral_a, lateral_b)
            alignment = min(-dot_a, -dot_b)
            if dot_a > -0.82 or dot_b > -0.82 or tangent_dot > -0.85:
                continue
            if lateral > 8.0:
                continue

            near_border = bool(width and height and any(
                min(point[0], point[1], width - point[0], height - point[1]) < 5.0
                for point in (a['point'], b['point'])
            ))
            min_ink = min(a['ink_support'], b['ink_support'])
            max_ocr = max(a['ocr_overlap'], b['ocr_overlap'])
            flags = []
            if a['role'] == 'ambiguous' or b['role'] == 'ambiguous':
                flags.append('ambiguous_component')
            if min(a['length'], b['length']) < 25.0:
                flags.append('short_fragment')
            if distance > 28.0:
                flags.append('gap_over_28px')
            if lateral > 4.5:
                flags.append('lateral_offset')
            if max_ocr >= 0.15:
                flags.append('ocr_overlap')
            if a['text_crossing'] or b['text_crossing']:
                flags.append('text_crossing')
            if near_border:
                flags.append('near_image_border')

            # This is a ranking aid, not a probability. Geometry, source ink,
            # and OCR proximity are kept visible for human review.
            ink_score = min(1.0, min_ink / 0.65)
            score = 100.0 * (
                0.38 * max(0.0, min(1.0, alignment)) +
                0.24 * max(0.0, min(1.0, -tangent_dot)) +
                0.18 * max(0.0, 1.0 - lateral / 8.0) +
                0.20 * ink_score
            )
            high_priority = (
                a['role'] == 'line_structure' and b['role'] == 'line_structure' and
                min_ink >= 0.50 and max_ocr < 0.15 and
                not a['text_crossing'] and not b['text_crossing'] and
                not near_border and distance <= 20.0 and lateral <= 4.5 and
                alignment >= 0.92 and tangent_dot <= -0.94
            )
            raw_candidates.append({
                'from': a['node_id'], 'to': b['node_id'],
                'from_edge': str(edge_a.get('id')), 'to_edge': str(edge_b.get('id')),
                'from_component': component_a, 'to_component': component_b,
                'from_role': a['role'], 'to_role': b['role'],
                'from_reason': a['reason'], 'to_reason': b['reason'],
                'distance': round(distance, 1),
                'lateral_offset_px': round(lateral, 1),
                'alignment': round(alignment, 3),
                'tangent_alignment': round(-tangent_dot, 3),
                'from_edge_length': round(a['length'], 1),
                'to_edge_length': round(b['length'], 1),
                'from_ink_support': round(a['ink_support'], 3),
                'to_ink_support': round(b['ink_support'], 3),
                'from_ocr_overlap': round(a['ocr_overlap'], 3),
                'to_ocr_overlap': round(b['ocr_overlap'], 3),
                'review_flags': flags,
                'near_image_border': near_border,
                'score': round(score, 1),
                'priority': 'high' if high_priority else 'review',
                'status': 'needs_review',
                'message': ('Геометрически сильный кандидат; перед добавлением проверь исходный чертёж.'
                            if high_priority else
                            'Неоднозначный кандидат; требуется визуальная проверка перед соединением.'),
            })

    # One terminal may have several plausible partners. Keep the alternatives
    # but mark every affected candidate so the UI cannot imply a unique answer.
    alternatives: dict[str, int] = {}
    for candidate in raw_candidates:
        alternatives[candidate['from']] = alternatives.get(candidate['from'], 0) + 1
        alternatives[candidate['to']] = alternatives.get(candidate['to'], 0) + 1
    for candidate in raw_candidates:
        conflicts = [node_id for node_id in (candidate['from'], candidate['to'])
                     if alternatives.get(node_id, 0) > 1]
        candidate['conflicting_nodes'] = conflicts
        candidate['has_alternatives'] = bool(conflicts)
        if conflicts:
            candidate['priority'] = 'review'
            candidate['review_flags'].append('competing_candidate')
            candidate['message'] = 'У одного из концов есть альтернативные пары; выбери только после визуальной проверки.'

    raw_candidates.sort(key=lambda item: (
        item['priority'] != 'high', -item['score'], item['distance']
    ))
    candidates = raw_candidates[:200]
    for index, candidate in enumerate(candidates, 1):
        candidate['id'] = f'J{index}'
    return candidates

def _qwen_stage_is_complete(status: dict[str, Any] | None) -> bool:
    status = status or {}
    if 'complete' in status:
        return bool(status.get('complete'))
    try:
        tiles = int(status.get('tiles', 0) or 0)
        successful = int(status.get('successful_tiles', 0) or 0)
    except (TypeError, ValueError):
        return False
    if tiles > 0:
        return successful == tiles
    # Compatibility for injected/test providers that expose availability only.
    return bool(status.get('available'))


def analyze(input_path: str, out_dir: str, template_path: str | None = None, rotation_degrees: int | None = None) -> dict[str, Any]:
    token = _QWEN_AUDIT.set({'requests': 0, 'truncated_responses': 0, 'load_ms': 0.0})
    try:
        return _analyze(input_path, out_dir, template_path, rotation_degrees)
    finally:
        _QWEN_AUDIT.reset(token)


def _analyze(input_path: str, out_dir: str, template_path: str | None, rotation_degrees: int | None) -> dict[str, Any]:
    global _ANALYSIS_HARD_DEADLINE
    job_started = time.perf_counter()
    configured_job_ms = max(60_000.0, float(os.getenv('PYTHON_JOB_TIMEOUT_MS', '5400000')))
    _ANALYSIS_HARD_DEADLINE = time.monotonic() + configured_job_ms / 1000.0
    timings_ms: dict[str, float] = {}
    Path(out_dir).mkdir(parents=True,exist_ok=True)
    _progress('JOB', 'Image preprocessing started')
    stage_started = time.perf_counter()
    source_bgr = load_image(input_path)
    bgr, preparation = prepare_document_image(source_bgr, rotation_degrees=rotation_degrees)
    h,w=bgr.shape[:2]
    prepared_input_path = str(Path(out_dir) / 'prepared-input.png')
    cv2.imwrite(prepared_input_path, bgr)
    gray,prep=normalize_document(bgr)
    if os.getenv('CAD_BILATERAL', '0') == '1':
        gray = cv2.bilateralFilter(gray, 5, 30, 30)
        prep['bilateral'] = True
    if os.getenv('CAD_CLAHE', '0') == '1':
        gray = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
        prep['clahe'] = True
    prep.update(preparation)
    ink_layers = make_ink_layers(bgr, gray)
    ink = ink_layers['combined']
    timings_ms['preprocessing'] = round((time.perf_counter() - stage_started) * 1000.0, 1)
    _progress('JOB', f'Image preprocessing completed: {w}x{h}; {timings_ms["preprocessing"]:.1f} ms')
    _progress('OCR', 'OCR pipeline started')
    stage_started = time.perf_counter()
    checkpoint_dir = Path(out_dir) / '.checkpoints'
    checkpoint_dir.mkdir(parents=True, exist_ok=True)
    annotations, ocr_status = ocr_annotations(
        prepared_input_path, gray, checkpoint_dir=checkpoint_dir,
        diameter_gray=cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY),
    )
    timings_ms['ocr'] = round((time.perf_counter() - stage_started) * 1000.0, 1)
    _progress('OCR', f'OCR pipeline completed: annotations={len(annotations)}; local Qwen={ocr_status.get("qwen", {}).get("successful_tiles", 0)}/{ocr_status.get("qwen", {}).get("tiles", 0)}; Tesseract={ocr_status.get("tesseract", {}).get("annotations", 0)}; {timings_ms["ocr"]:.1f} ms')
    qwen_ocr_complete = _qwen_stage_is_complete(ocr_status.get('qwen'))
    # OCR and pipe tracing are independent vision tasks. A missing OCR tile
    # must never suppress the geometry pass: Tesseract and OpenCV remain useful
    # even when the local VL model times out on handwriting.
    tesseract_available = bool(ocr_status.get('tesseract', {}).get('available'))
    ocr_complete = qwen_ocr_complete or tesseract_available
    moss_pipe_status: dict[str, Any] | None = None
    openrouter_pipe_enabled = False
    openrouter_pipe_status: dict[str, Any] | None = None
    stage_started = time.perf_counter()
    _progress('PIPE', 'Local Ollama Qwen pipe-route trace started independently of OCR completeness')
    semantic_routes, route_status = _qwen_semantic_routes(
        prepared_input_path, w, h, checkpoint_dir=checkpoint_dir
    )
    route_status['provider'] = 'ollama-qwen'
    route_status['cloud_providers_disabled'] = True
    _progress('PIPE', f'Local Qwen pipe-route trace completed: routes={len(semantic_routes)}; tiles={route_status.get("successful_tiles", 0)}/{route_status.get("tiles", 0)}')
    timings_ms['semantic_pipe_trace'] = round((time.perf_counter() - stage_started) * 1000.0, 1)
    timings_ms['qwen_pipe_trace'] = timings_ms['semantic_pipe_trace']
    pipe_complete = _qwen_stage_is_complete(route_status) and bool(semantic_routes)
    processing_complete = qwen_ocr_complete and pipe_complete
    incomplete_reasons = []
    if not qwen_ocr_complete:
        provider_status = ocr_status.get('qwen', {})
        if provider_status.get('error') or provider_status.get('incomplete_reason'):
            incomplete_reasons.append('локальный Qwen OCR: ' + str(provider_status.get('incomplete_reason') or provider_status.get('error'))[:240])
        if not incomplete_reasons:
            incomplete_reasons.append('Локальный Qwen OCR не завершил полный проход.')
    if not pipe_complete:
        incomplete_reasons.append(route_status.get('incomplete_reason') or route_status.get('error') or 'Трассировка труб не обработала все необходимые участки.')
    if processing_complete:
        _progress('JOB', f'Analysis completed; OCR provider=local Qwen + Tesseract; PIPE provider={route_status.get("provider", "local Qwen")}')
    else:
        active_ocr_status = ocr_status.get('qwen', {})
        _progress('JOB', f'Analysis incomplete; OCR provider={active_ocr_status.get("provider", "local Qwen")}; OCR={active_ocr_status.get("successful_tiles", 0)}/{active_ocr_status.get("tiles", 0)}; PIPE={route_status.get("successful_tiles", 0)}/{route_status.get("tiles", 0)}; checkpoints saved for retry')
    _progress('CAD', 'Graph construction started')
    stage_started = time.perf_counter()
    # The selected OpenCV graph remains the detector backbone. Only Qwen routes
    # that pass source-ink and OCR-mask validation are added as complementary
    # primary CAD geometry; sparse or invalid model output cannot erase OpenCV.
    segments=extract_segments(gray,ink,annotations)
    text_mask = _text_region_mask(gray.shape[:2], annotations)
    segments, t_junction_diagnostics = split_segments_at_endpoint_junctions(
        segments, ink, text_mask,
        max_distance_px=float(os.getenv("T_JUNCTION_MAX_GAP_PX", "3.5")),
        minimum_branch_length_px=float(os.getenv("T_JUNCTION_MIN_BRANCH_PX", "14")),
    )
    nodes,edges,components=endpoint_clusters(segments, ink=ink, text_mask=text_mask)
    ink_color_diagnostics = _annotate_edge_ink_color(edges, ink_layers["blue"], ink_layers["dark"])
    cad_selection = select_primary_cad_edges(
        nodes, edges, min(w, h), image_size=(w, h), ink=ink, text_mask=text_mask,
        ocr_status=ocr_status, annotations=annotations, bgr=bgr,
    )
    primary_opencv_edges = [edge for edge in edges if edge.get('cad_include')]
    semantic_text_mask = _semantic_route_text_mask((h, w), annotations)
    primary_semantic_routes, semantic_validation = validate_primary_semantic_routes(
        semantic_routes, ink, semantic_text_mask, primary_opencv_edges, min(w, h)
    )
    # Legacy cloud fallback stays guarded off in local-only mode. Qwen proposals
    # are already the only semantic route source in the production path.
    if (not primary_semantic_routes and semantic_routes and
            ((route_status.get('provider') == 'moss' and moss_pipe_status and moss_pipe_status.get('available')) or
             (route_status.get('provider') == 'openrouter' and openrouter_pipe_enabled and openrouter_pipe_status and openrouter_pipe_status.get('available')))):
        rejected_provider = str(route_status.get('provider'))
        _progress('PIPE', f'{rejected_provider} routes did not pass source-ink validation; trying preserved local Qwen fallback')
        local_routes, local_status = _qwen_semantic_routes(
            prepared_input_path, w, h, checkpoint_dir=checkpoint_dir
        )
        if local_routes:
            semantic_routes = semantic_routes + local_routes
            local_status[f'{rejected_provider}_attempt'] = moss_pipe_status if rejected_provider == 'moss' else openrouter_pipe_status
            local_status['fallback_used'] = True
            local_status[f'{rejected_provider}_routes_rejected_by_ink_validation'] = len(semantic_routes) - len(local_routes)
            route_status = local_status
            primary_semantic_routes, semantic_validation = validate_primary_semantic_routes(
                semantic_routes, ink, text_mask, primary_opencv_edges, min(w, h)
            )
    _progress('CAD', f'Graph construction in progress: segments={len(segments)} nodes={len(nodes)} edges={len(edges)}')
    primary_semantic_ids = {str(route.get('id')) for route in primary_semantic_routes}
    for route in semantic_routes:
        route['primary_validated'] = str(route.get('id')) in primary_semantic_ids
    for route in primary_semantic_routes:
        route['primary_validated'] = True
    # OCR overlap is now a real exclusion signal, not merely a note. Confirmed
    # continuous routes crossing a text box are retained by the two-sided ink test.
    for edge in edges:
        edge['visible'] = True
    crossings=detect_crossings(segments)
    ink_in_text_regions = cv2.bitwise_and(ink, text_mask)
    geometry_ink = cv2.bitwise_and(ink, cv2.bitwise_not(text_mask))
    timings_ms['opencv_geometry_and_topology'] = round((time.perf_counter() - stage_started) * 1000.0, 1)
    _progress('CAD', f'Graph construction completed: segments={len(segments)} nodes={len(nodes)} edges={len(edges)} crossings={len(crossings)}; {timings_ms["opencv_geometry_and_topology"]:.1f} ms')
    stage_started = time.perf_counter()

    # The candidate overlay remains available for audit; the primary overlay
    # makes it immediately visible what will actually enter PIPE_MAIN.
    overlay=bgr.copy()
    primary_overlay=bgr.copy()
    for segment in segments:
        col=(155,155,155) if segment.get('ocr_overlap', 0) >= 0.16 else ((30,130,240) if segment['source']=='LSD' else (40,180,80))
        cv2.line(overlay,(int(segment['x1']),int(segment['y1'])),(int(segment['x2']),int(segment['y2'])),col,2,cv2.LINE_AA)
    edge_by_index = {int(edge.get('source_segment_index', -1)): edge for edge in edges}
    for segment_index, segment in enumerate(segments):
        edge = edge_by_index.get(segment_index)
        if edge and edge.get('cad_include'):
            color=(40,190,95)
            thickness=3
        else:
            color=(150,150,150)
            thickness=1
        cv2.line(primary_overlay,(int(segment['x1']),int(segment['y1'])),(int(segment['x2']),int(segment['y2'])),color,thickness,cv2.LINE_AA)
    for route in primary_semantic_routes:
        pts = np.array([[int(round(p[0])), int(round(p[1]))] for p in route['points']], dtype=np.int32)
        if len(pts) >= 2:
            cv2.polylines(primary_overlay, [pts], False, (255, 170, 20), 3, cv2.LINE_AA)
    for node in nodes:
        if node['degree'] >= 3:
            cv2.circle(overlay,(int(node['x']),int(node['y'])),4,(0,0,255),-1,cv2.LINE_AA)
    overlay_path=str(Path(out_dir)/'overlay.png'); cv2.imwrite(overlay_path,overlay)
    cv2.imwrite(str(Path(out_dir)/'primary-overlay.png'), primary_overlay)
    cv2.imwrite(str(Path(out_dir)/'text-region-mask.png'), text_mask)
    cv2.imwrite(str(Path(out_dir)/'ink-without-text-boxes.png'), geometry_ink)
    cv2.imwrite(str(Path(out_dir)/'ink-inside-text-boxes.png'), ink_in_text_regions)
    # Visual audit of the independent dense-note detector and its row-OCR pass.
    note_overlay = bgr.copy()
    for block_index, diag in enumerate(ocr_status.get('qwen', {}).get('block_diagnostics', []), 1):
        box = diag.get('bbox') or {}
        try:
            x1, y1 = int(box['x']), int(box['y'])
            x2, y2 = x1 + int(box['w']), y1 + int(box['h'])
        except (KeyError, TypeError, ValueError):
            continue
        cv2.rectangle(note_overlay, (x1, y1), (x2, y2), (200, 40, 210), 2, cv2.LINE_AA)
        label = f"NOTE {block_index}: {diag.get('accepted_lines', 0)} rows"
        cv2.putText(note_overlay, label, (x1, max(18, y1 - 6)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.48, (200, 40, 210), 1, cv2.LINE_AA)
        for row_diag in diag.get('row_diagnostics', []):
            row_box = row_diag.get('bbox') or {}
            try:
                rx, ry = int(row_box['x']), int(row_box['y'])
                rw, rh = int(row_box['w']), int(row_box['h'])
            except (KeyError, TypeError, ValueError):
                continue
            cv2.rectangle(note_overlay, (rx, ry), (rx + rw, ry + rh), (255, 145, 20), 1, cv2.LINE_AA)
            cv2.putText(note_overlay, str(row_diag.get('row', '?')), (rx, max(12, ry - 2)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.34, (255, 145, 20), 1, cv2.LINE_AA)
    cv2.imwrite(str(Path(out_dir)/'handwritten-text-blocks.png'), note_overlay)
    ink_path=str(Path(out_dir)/'ink-mask.png'); cv2.imwrite(ink_path,ink)
    cv2.imwrite(str(Path(out_dir)/'blue-ink-mask.png'), ink_layers['blue'])
    cv2.imwrite(str(Path(out_dir)/'dark-ink-mask.png'), ink_layers['dark'])
    cv2.imwrite(str(Path(out_dir)/'faint-ink-mask.png'), ink_layers['faint'])
    # Preserve the original contour facsimile for exact ink-shape editing, but
    # also export a true one-pixel centreline version as open CAD polylines.
    # This avoids the thousands of closed contour loops that look like dots in
    # CAD viewers when a thin engineering drawing is imported.
    try:
        reference_trace = build_reference_trace(ink, source_name=Path(input_path).name)
        Path(out_dir, 'reference-trace.svg').write_text(reference_trace.svg, encoding='utf-8')
        Path(out_dir, 'reference-trace.dxf').write_text(reference_trace.dxf, encoding='utf-8')
        reference_trace_meta = {
            'available': True, 'svg': 'reference-trace.svg', 'dxf': 'reference-trace.dxf',
            'components': reference_trace.components, 'contours': reference_trace.contours,
            'vertices': reference_trace.vertices,
            'pageWidthMm': reference_trace.page_width_mm, 'pageHeightMm': reference_trace.page_height_mm,
            'semantic': False, 'description': 'Source-faithful closed ink contours; not a verified pipe centre-line graph.',
        }
        _progress('REFERENCE', f'Source contour trace exported: components={reference_trace.components}; contours={reference_trace.contours}; vertices={reference_trace.vertices}')
    except Exception as trace_error:
        reference_trace_meta = {'available': False, 'error': str(trace_error)[:300], 'semantic': False}
        _progress('REFERENCE', f'Source contour trace failed: {str(trace_error)[:220]}')

    try:
        centerline_trace = build_centerline_trace(ink, source_name=Path(input_path).name)
        Path(out_dir, 'centerline-trace.svg').write_text(centerline_trace.svg, encoding='utf-8')
        Path(out_dir, 'centerline-trace.dxf').write_text(centerline_trace.dxf, encoding='utf-8')
        centerline_trace_meta = {
            'available': True, 'svg': 'centerline-trace.svg', 'dxf': 'centerline-trace.dxf',
            'components': centerline_trace.components, 'paths': centerline_trace.paths,
            'vertices': centerline_trace.vertices, 'skeletonPixels': centerline_trace.skeleton_pixels,
            'lengthPx': round(centerline_trace.length_px, 2),
            'pageWidthMm': centerline_trace.page_width_mm, 'pageHeightMm': centerline_trace.page_height_mm,
            'semantic': False,
            'description': 'Open source-ink centerline polylines; faithful linework, not verified semantic pipe topology.',
        }
        _progress('CENTERLINE', f'Open polylines exported: components={centerline_trace.components}; paths={centerline_trace.paths}; vertices={centerline_trace.vertices}; skeleton_pixels={centerline_trace.skeleton_pixels}')
    except Exception as trace_error:
        centerline_trace_meta = {'available': False, 'error': str(trace_error)[:300], 'semantic': False}
        _progress('CENTERLINE', f'Open polyline tracing failed: {str(trace_error)[:220]}')
    _progress('EXPORT', 'SVG and DXF export started')
    svg=build_clean_svg(w,h,edges,annotations, semantic_routes=semantic_routes, semantic_status=route_status, primary_semantic_routes=primary_semantic_routes)
    Path(out_dir,'clean.svg').write_text(svg,encoding='utf-8')
    Path(out_dir,'drawing.dxf').write_text(build_dxf(w,h,edges,annotations, semantic_routes=semantic_routes, primary_semantic_routes=primary_semantic_routes),encoding='utf-8')
    _progress('EXPORT', 'SVG and DXF written')
    # Candidate joins are diagnostic only. The graph's ink-supported endpoint
    # clustering performs conservative auto-joins; this list must not invent
    # same-edge, endpoint-to-interior, or laterally displaced connections.
    joins = _build_join_candidates(nodes, edges, image_size=(w, h))
    _progress('CAD', f'Endpoint continuation candidates: total={len(joins)} high={sum(1 for item in joins if item.get("priority")=="high")} review={sum(1 for item in joins if item.get("priority")!="high")}')
    timings_ms['drawing_export_and_candidates'] = round((time.perf_counter() - stage_started) * 1000.0, 1)
    stage_started = time.perf_counter()
    recognition_channels = split_recognition_channels(w, h, components, edges, annotations, ink_mask=ink)
    document_model = build_document_model(
        w, h, nodes, edges, annotations, crossings, joins, recognition_channels,
        semantic_routes=primary_semantic_routes
    )
    document_model, topology_diagnostics = attach_pipes_to_symbols(document_model)
    document_model, annotation_linking_diagnostics = link_annotations(document_model)
    document_model, engineering_validation = validate_engineering_model(document_model)
    _recover_blue_terminal_dimensions(bgr, edges, annotations, document_model)
    _recover_linked_length_from_leader(bgr, annotations, document_model)
    _recover_diagonal_length_closeups(bgr, edges, annotations, document_model, ocr_status.get("qwen", {}))
    _propose_missing_diagonal_lengths(bgr, edges, document_model, ocr_status.get("qwen", {}))
    qwen_status = ocr_status.get('qwen') or {}
    ink_route_candidates = _long_blue_ink_routes(bgr, [
        block['bbox'] for block in qwen_status.get('block_diagnostics', [])
        if block.get('strategy') == 'numbered-left-margin-row-crops' and block.get('bbox')
    ])
    _recover_long_trunk_lengths(bgr, ink_route_candidates, annotations, document_model, qwen_status)
    _recover_diagonal_ink_lengths(bgr, ink_route_candidates, annotations, document_model, qwen_status)
    ink_supported_gaps = _ink_supported_route_gaps(bgr, edges)
    ink_supported_detours = _ink_supported_route_detours(bgr, edges, ink_supported_gaps)
    detour_dimension_spans = _ink_supported_detour_dimension_spans(bgr, edges, ink_supported_gaps, ink_supported_detours)
    _recover_detour_length_proposals(bgr, detour_dimension_spans, annotations, document_model, qwen_status)
    drawing_template = build_drawing_template(reference_path=template_path)
    clean_layout, clean_layout_diagnostics = build_clean_layout(
        document_model, template=drawing_template, review_only=not processing_complete
    )
    drawing_quality = validate_clean_layout(clean_layout, engineering_validation)
    clean_layout_diagnostics["drawingQuality"] = drawing_quality
    cad_alignment_overlay = {"available": False, "error": "not-generated"}
    try:
        cad_alignment_overlay = render_cad_alignment_overlay(
            bgr, document_model, Path(out_dir, "cad-alignment-overlay.png")
        )
        _progress("CAD", "Source-photo / CAD alignment overlay written")
    except Exception as overlay_error:
        cad_alignment_overlay = {"available": False, "error": str(overlay_error)[:220]}
        _progress("CAD", f"Source-photo / CAD overlay failed: {str(overlay_error)[:180]}")
    cad_draft_svg = build_layout_svg(clean_layout)
    cad_draft_dxf = build_layout_dxf(clean_layout)
    Path(out_dir,'clean.svg').write_text(cad_draft_svg, encoding='utf-8')
    Path(out_dir,'drawing.dxf').write_text(cad_draft_dxf, encoding='utf-8')
    Path(out_dir,'cad-draft.svg').write_text(cad_draft_svg, encoding='utf-8')
    Path(out_dir,'cad-draft.dxf').write_text(cad_draft_dxf, encoding='utf-8')
    export_finished = time.perf_counter()
    timings_ms['structured_model_and_final_export'] = round((export_finished - stage_started) * 1000.0, 1)
    timings_ms['total_through_final_dxf'] = round((export_finished - job_started) * 1000.0, 1)
    _progress('EXPORT', f'Final CAD exports written in {timings_ms["total_through_final_dxf"]:.1f} ms from analysis start')
    callout_diagnostics = {}
    numbered_callouts = _read_numbered_callouts(bgr, ocr_status.get("qwen", {}), edges, callout_diagnostics)
    graph={"schema":"cad-reconstruction-graph/1.2","status":"needs_review","analysisStatus":"complete" if processing_complete else "incomplete","complete":processing_complete,"incompleteReasons":incomplete_reasons,
           "inkRouteCandidates":ink_route_candidates,
           "checkpointing":{"enabled":True,"directory":".checkpoints","resumeBehavior":"successful OCR tiles and PIPE tiles with accepted routes are restored; failed tiles and PIPE tiles without accepted routes are retried"},
           "exportPolicy":{"processingComplete":bool(processing_complete),"partialExports":"review-only-watermarked","referenceTrace":"editable-source-contours-not-semantic-pipes","centerlineTrace":"editable-open-source-ink-polylines-not-semantic-pipes","cadDraft":"structured-review-draft-until-engineering-validation","engineeringApprovalRequired":True},
           "image":{"width":w,"height":h},
           "documentModel":document_model,
           "inkSupportedRouteGaps":ink_supported_gaps,
           "inkSupportedRouteDetours":ink_supported_detours,
           "inkSupportedDetourDimensionSpans":detour_dimension_spans,
           "numberedCalloutCandidates":numbered_callouts,
           "numberedCalloutDiagnostics":callout_diagnostics,
           "recognitionChannels":recognition_channels,
           "symbolCatalog":catalog_manifest(),
           "topologyDiagnostics":{**topology_diagnostics, "tJunctions": t_junction_diagnostics},
           "annotationLinkingDiagnostics":annotation_linking_diagnostics,
           "engineeringValidation":engineering_validation,
           "drawingQuality":drawing_quality,"cadAlignmentOverlay":cad_alignment_overlay,
           "cleanLayout":clean_layout,"cleanLayoutDiagnostics":clean_layout_diagnostics,
           "referenceTrace":reference_trace_meta,
           "centerlineTrace":centerline_trace_meta,
           "drawingTemplate":drawing_template,
           "nodes":nodes,"edges":edges,"components":components,"crossings":crossings,"joinCandidates":joins,"annotations":annotations,"ocr":ocr_status,"semanticRoutes":semantic_routes,"primarySemanticRoutes":primary_semantic_routes,"semanticValidation":semantic_validation,"semanticTrace":route_status,
           "timings_ms":timings_ms,
           "qwenAudit": _QWEN_AUDIT.get(),
           "rules":{"ocr_boxes_mask_geometry_even_when_text_unverified":True,"text_overlap_affects_component_classification":True,"continuous_lines_through_text_are_preserved_only_with_two_sided_ink_support":True,"crossings_auto_joined":False,"endpoint_cluster_radius_px":4.5,"collinear_gap_join_max_px":28,
                    "ambiguous_and_text_like_components_are_review_only":True,"clean_export_uses_selected_opencv_and_validated_qwen_routes":True,"qwen_routes_are_ink_validated_before_primary_export":True,"unselected_pixel_candidates_are_review_only":True,"short_symbol_stubs_go_to_review_layer":True,
                    "ink_colour_is_advisory_only":True,"unknown_symbols_require_confirmation":True,"polyline_merge_preserves_source_geometry":True,"ambiguous_junctions_are_not_merged":True,
                    "t_junctions_only_join_supported_endpoint_to_interior_contacts":True,"symbol_template_matches_require_engineer_confirmation":True,"adaptive_faint_ink_is_reviewed_with_source_support":True,
                    "join_candidates_include_ambiguous_components_for_manual_review":True,"join_candidates_allow_short_fragments_for_manual_review":True,"join_candidate_gap_px":[4.5,45.0],"join_candidate_lateral_tolerance_px":8.0,"join_candidate_min_edge_length_px":8.0,"join_candidate_min_endpoint_facing":0.82,"join_candidate_min_tangent_alignment":0.85,"join_candidates_auto_applied":False,"topology_network_candidate_min_edges":8,"topology_network_candidate_min_length_px":135,"topology_network_candidate_max_degree":8,"topology_network_candidate_max_edge_density":5.6,"topology_network_candidate_max_turn_density":1.35},
           "summary":{"analysis_complete":processing_complete,"ocr_tiles_complete":qwen_ocr_complete,"ocr_text_available":ocr_complete,"pipe_tiles_complete":pipe_complete,
                      "ocr_tiles_successful":ocr_status.get("qwen", {}).get("successful_tiles", 0),"ocr_tiles_total":ocr_status.get("qwen", {}).get("tiles", 0),
                      "pipe_tiles_successful":route_status.get("successful_tiles", 0),"pipe_tiles_total":route_status.get("tiles", 0),
                      "segment_candidates":len(segments),"nodes":len(nodes),"edges":len(edges),"crossings_to_review":len(crossings),
                      "ocr_annotations":len(annotations),
                      "reference_trace_components":reference_trace_meta.get("components", 0),
                      "reference_trace_contours":reference_trace_meta.get("contours", 0),
                      "reference_trace_vertices":reference_trace_meta.get("vertices", 0),
                      "centerline_trace_paths":centerline_trace_meta.get("paths", 0),
                      "centerline_trace_vertices":centerline_trace_meta.get("vertices", 0),
                      "centerline_trace_skeleton_pixels":centerline_trace_meta.get("skeletonPixels", 0),
                      "semantic_routes":len(semantic_routes),
                      "qwen_review_routes":len(_semantic_route_chains(semantic_routes)),
                      "cad_primary_chains":len(_cad_edge_chains(edges)),
                      "cad_primary_qwen_routes":len(primary_semantic_routes),
                      "document_model_qwen_routes":sum(1 for pipe in document_model.get("pipes", []) if pipe.get("source") == "qwen3-vl-validated"),
                      "ink_color_classification":ink_color_diagnostics,
                      "t_junctions_added": t_junction_diagnostics.get("tJunctionsAdded", 0),
                      "t_junction_segments_created": t_junction_diagnostics.get("segmentsCreated", 0),
                      "cad_primary_total_paths":len(_cad_edge_chains(edges)) + len(primary_semantic_routes),
                      "semantic_validation":semantic_validation,
                      "primary_geometry_source":"opencv-selected-graph+ink-validated-local-qwen",
                      "qwen_annotations":len([a for a in annotations if a.get('source')=='qwen3-vl']),
                      "moss_ocr_annotations":len([a for a in annotations if a.get('source')=='moss-vl-ocr']),
                      "openrouter_ocr_annotations":len([a for a in annotations if a.get('source')=='openrouter-vision-ocr']),
                      "geometry_excluded_text_regions":len(_confirmed_text_boxes(annotations)),
                      "tesseract_annotations":len([a for a in annotations if a.get('source')=='tesseract']),
                      "verified_annotations":len([a for a in annotations if a.get('verified') and a.get('text')]),
                      "text_review_annotations":len([a for a in annotations if _annotation_export_kind(a) == 'TEXT_REVIEW']),
                      "text_block_annotations":len([a for a in annotations if a.get('source') == 'qwen3-vl-block']),
                      "text_block_rows_detected":sum(int(item.get('rows_detected', 0) or 0) for item in ocr_status.get('qwen', {}).get('block_diagnostics', [])),
                      "text_block_rows_returned":sum(int(item.get('rows_returned', 0) or 0) for item in ocr_status.get('qwen', {}).get('block_diagnostics', [])),
                      "text_block_rows_verified":sum(sum(1 for row in item.get('row_diagnostics', []) if row.get('accepted') and float(row.get('confidence', 0) or 0) >= 58) for item in ocr_status.get('qwen', {}).get('block_diagnostics', [])),
                      "qwen_verified_annotations":len([a for a in annotations if a.get('source')=='qwen3-vl' and a.get('verified')]),
                      "tesseract_verified_annotations":len([a for a in annotations if a.get('source')=='tesseract' and a.get('verified')]),
                      "review_annotations":len([a for a in annotations if not a.get('verified') and a.get('text')]),
                      "text_overlap_edges":sum(1 for e in edges if e.get('suggested_role')=='text_or_dimension'),
                      "text_regions_used_for_geometry_mask":len(_confirmed_text_boxes(annotations)),
                      "ink_pixels_inside_text_regions":int(np.count_nonzero(ink_in_text_regions)),
                      "auto_joined_collinear_gaps":len({(edge['from'], edge['to']) for edge in edges if edge.get('auto_joined_gap')}),
                      "text_or_annotation_components":sum(1 for c in components if c['role']=='text_or_annotation'),
                      "review_only_ambiguous_components":sum(1 for c in components if c['role']=='ambiguous'),
                      "topology_network_candidate_components":sum(1 for c in components if c.get('topology_network_candidate')),
                      "topology_network_primary_edges":sum(1 for e in edges if e.get('topology_network_candidate') and e.get('cad_include')),
                      "structured_route_components":sum(1 for c in components if c.get('connected_line_candidate') or c.get('elbow_route_candidate') or c.get('topology_network_candidate')),
                      "dense_route_exempted_components":sum(1 for c in components if c.get('dense_route_exemption')),
                      "primary_edge_count_by_detector":{
                          name:sum(1 for e in edges if e.get('cad_include') and e.get('detector')==name)
                          for name in ('LSD','HOUGH','INK')
                      },
                      "isolated_strokes_kept_for_review":sum(1 for e in edges if e.get('cad_reason')=='isolated-stroke-review'),
                      "geometry_candidates_preserved":len(segments),
                      "open_end_join_candidates":len(joins),
                      "join_candidates_high_priority":sum(1 for item in joins if item.get('priority')=='high'),
                      "join_candidates_needing_review":sum(1 for item in joins if item.get('priority')!='high'),
                      "join_candidates_with_alternatives":sum(1 for item in joins if item.get('has_alternatives')),
                      "open_terminal_nodes":sum(1 for node in nodes if int(node.get('degree', 0))==1),
                      "components":len(components),
                      **cad_selection,
                      "line_components":sum(1 for c in components if c['role']=='line_structure'),
                      "annotation_components":sum(1 for c in components if c['role']=='text_or_annotation'),
                      "ambiguous_components":sum(1 for c in components if c['role']=='ambiguous'),
                      "ink_pixels":int(np.count_nonzero(ink)),
                      "faint_ink_pixels":int(np.count_nonzero(ink_layers["faint"])),
                      "t_junctions_added": t_junction_diagnostics.get("tJunctionsAdded", 0),
                      "t_junction_segments_created": t_junction_diagnostics.get("segmentsCreated", 0),
                      "preprocessing":prep},
           "warnings":["PIPE_MAIN использует только связные многосегментные маршруты с геометрическими признаками труб. Одиночные длинные штрихи, размерные линии и неоднозначные группы остаются в DETAIL_REVIEW.",
                       "В 4.3.9 сложные многоветвевые компоненты дополнительно проверяются по топологии, длине, плотности, поворотам, чернилам и OCR; сильные чернила сами по себе не являются основанием для включения.",
                       "Qwen-маршруты проходят проверку по исходным пикселям и добавляются в PIPE_MAIN только при подтверждении чернилами; остальные остаются в QWEN_REVIEW.",
                       "Неотобранные LSD/Hough-отрезки сохранены на замороженном DETAIL_REVIEW.",
                       "X-пересечения не объединяются автоматически; Т-подключения распознаются только при подтверждённом контакте окончания с внутренней частью штриха и достаточной поддержке исходными чернилами.",
                       "OCR-рамки участвуют в маске геометрии даже при низкой уверенности текста; непрерывная труба через рамку сохраняется при подтверждении с обеих сторон.",
                       "Подтверждённые подписи экспортируются как VERIFIED_TEXT; сомнительные OCR-чтения выводятся отдельно на замороженный TEXT_REVIEW.",
                       "Плотные рукописные заметки повторно читаются построчно отдельным OCR-проходом.",
                       "Проверьте трассы, повороты, размеры и подписи по оригиналу до использования чертежа."]}
    if not processing_complete:
        graph['warnings'].append('CAD-РЕКОНСТРУКЦИЯ НЕПОЛНАЯ: не завершён полный проход Qwen OCR и/или трассировки труб. Файлы cad-draft.svg/dxf являются проверочным черновиком, а не готовым техническим документом. Файлы centerline-trace.svg/dxf сохраняют открытые осевые линии видимых исходных штрихов, а reference-trace.svg/dxf — их замкнутые контуры; ни один из этих вариантов не подтверждает инженерные соединения или типы оборудования. Успешные Qwen-плитки сохранены в .checkpoints; повторный запуск задания повторит незавершённые этапы.')
        graph['warnings'].extend(str(reason) for reason in incomplete_reasons if reason)
    if not ocr_status.get('qwen', {}).get('available'):
        graph['warnings'].append('Локальный Qwen OCR недоступен. Tesseract может дополнить чтение текста, но не заменяет Qwen для структурного распознавания и трассировки труб. Проверьте Ollama и модель Qwen3-VL.')
    if not route_status.get('available') or not semantic_routes:
        graph['warnings'].append('Локальный Qwen не предоставил пригодные маршруты. Основной PIPE_MAIN строится из подтверждённых геометрических путей OpenCV; сомнительные фрагменты остаются на проверке. Причина: ' + str(route_status.get('error') or 'маршруты отсутствуют') + ' Действие: ' + str(route_status.get('hint') or 'проверьте доступность Ollama и установленную модель Qwen3-VL.'))
    if not _cad_edge_chains(edges):
        graph['warnings'].append('В графе OpenCV не осталось выбранных основных CAD-путей. Проверьте исходное изображение и слой DETAIL_REVIEW.')
    if len(segments) >= 80 and (cad_selection.get('cad_primary_edges', 0) + len(primary_semantic_routes)) < max(12, int(len(segments) * 0.12)):
        graph['warnings'].append('Основная геометрия получилась разреженной: большинство штрихов оставлено на проверку. Не считайте чертёж полным; проверьте primary-overlay.png и text-region-mask.png.')
    timings_ms['total_before_graph_json_write'] = round((time.perf_counter() - job_started) * 1000.0, 1)
    # Write the graph once before collecting artifact diagnostics so graph.json
    # is not incorrectly reported as missing, then persist diagnostics in both files.
    Path(out_dir,'graph.json').write_text(json.dumps(graph,ensure_ascii=False,indent=2),encoding='utf-8')
    diagnostics = build_pipeline_diagnostics(input_path, out_dir, graph)
    graph['diagnostics'] = diagnostics
    Path(out_dir,'diagnostics.json').write_text(json.dumps(diagnostics,ensure_ascii=False,indent=2),encoding='utf-8')
    Path(out_dir,'graph.json').write_text(json.dumps(graph,ensure_ascii=False,indent=2),encoding='utf-8')
    _progress('EXPORT', 'graph.json written; intermediate checkpoints retained')
    if processing_complete:
        _progress('JOB', 'Analysis completed successfully; selected OCR and pipe-tracing providers completed')
    else:
        _progress('JOB', 'Analysis INCOMPLETE; partial exports are review-only. Re-run this job to retry incomplete local Qwen checkpoints.')
    return graph


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--input', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--template', default=None, help='Optional reference sheet file; raster is used for page profile only')
    ap.add_argument('--rotation', type=int, choices=[0, 90, 180, 270], default=None, help='Explicit clockwise page rotation in degrees; overrides unreliable handwriting orientation detection')
    ap.add_argument('--test-openrouter', action='store_true', help='Run an explicit OpenRouter OCR + multimodal vision smoke test on the source image')
    ap.add_argument('--test-moss', action='store_true', help='Run an explicit MOSS OCR + multimodal vision smoke test on the source image')
    args = ap.parse_args()
    if args.test_moss:
        result = test_moss_ai(args.input, os.getenv('MOSS_API_KEY', '').strip(), os.getenv('MOSS_MODEL', DEFAULT_MOSS_MODEL))
        print(json.dumps(result, ensure_ascii=False))
        return
    if args.test_openrouter:
        result = test_openrouter_ai(
            args.input,
            os.getenv('OPENROUTER_API_KEY', '').strip(),
            os.getenv('OPENROUTER_MODEL', DEFAULT_OPENROUTER_MODEL),
        )
        print(json.dumps(result, ensure_ascii=False))
        return
    result = analyze(args.input, args.out, template_path=args.template, rotation_degrees=args.rotation)
    print(json.dumps(result, ensure_ascii=False))

if __name__=='__main__': main()
