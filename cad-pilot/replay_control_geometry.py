"""Paired CV-only replay using cached OCR; never a full recognition result.

Usage: python cad-pilot/replay_control_geometry.py EXTRACTED_CONTROLS OUTPUT
Customer data and generated drawings stay outside the repository.
"""
import argparse
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend' / 'engine'))
import cv2
import processor as p


def impossible_cached_boxes(graph):
    """Audit page-space boxes against every recorded originating crop.

    Snapshots do not retain each annotation's block ID. Reject only a box that
    cannot fit ANY recorded crop; this is a conservative replay approximation,
    not a replacement for validation against the actual sent image at runtime.
    """
    blocks = (graph.get('ocr', {}).get('qwen', {}).get('block_diagnostics') or [])
    bounds = [block['bbox'] for block in blocks if block.get('bbox')]
    if not bounds:
        return []
    rejected = []
    for annotation in graph.get('annotations', []):
        if annotation.get('source') != 'qwen3-vl-block':
            continue
        box = annotation.get('bbox') or {}
        if not all(key in box for key in ('x', 'y', 'w', 'h')):
            continue
        # Allow one pixel of transform rounding on each side.
        if not any(box['x'] >= crop['x'] - 1 and box['y'] >= crop['y'] - 1
                   and box['x'] + box['w'] <= crop['x'] + crop['w'] + 1
                   and box['y'] + box['h'] <= crop['y'] + crop['h'] + 1
                   for crop in bounds):
            rejected.append(annotation['id'])
    return rejected


def replay(graph, bgr, annotations, output):
    output.mkdir(parents=True, exist_ok=False)
    height, width = bgr.shape[:2]
    gray, _ = p.normalize_document(bgr)
    layers = p.make_ink_layers(bgr, gray)
    ink = layers['combined']
    mask = p._text_region_mask(gray.shape, annotations)
    segments = p.extract_segments(gray, ink, annotations)
    segments, _ = p.split_segments_at_endpoint_junctions(segments, ink, mask)
    nodes, edges, components = p.endpoint_clusters(segments, ink=ink, text_mask=mask)
    p._annotate_edge_ink_color(edges, layers['blue'], layers['dark'])
    selection = p.select_primary_cad_edges(
        nodes, edges, min(width, height), image_size=(width, height),
        ink=ink, text_mask=mask, ocr_status=deepcopy(graph.get('ocr', {})),
        annotations=annotations, bgr=bgr,
    )
    channels = p.split_recognition_channels(width, height, components, edges, annotations, ink_mask=ink)
    model = p.build_document_model(width, height, nodes, edges, annotations,
                                   p.detect_crossings(segments), [], channels, semantic_routes=[])
    model, _ = p.attach_pipes_to_symbols(model)
    model, _ = p.link_annotations(model)
    model, _ = p.validate_engineering_model(model)
    layout, _ = p.build_clean_layout(model, template=graph.get('drawingTemplate'), review_only=True)
    (output / 'drawing.dxf').write_text(p.build_layout_dxf(layout))
    (output / 'drawing.svg').write_text(p.build_layout_svg(layout))
    p.render_cad_alignment_overlay(bgr, model, output / 'overlay.png')
    cv2.imwrite(str(output / 'text-mask.png'), mask)
    result = {
        'verification': 'CV-only replay with cached OCR; Qwen and live OCR NOT run',
        'complete': False, 'analysisStatus': 'partial-replay',
        'image': {'width': width, 'height': height},
        'summary': selection, 'nodes': nodes, 'edges': edges, 'documentModel': model,
    }
    (output / 'graph.json').write_text(json.dumps(result, ensure_ascii=False))
    return {
        'segments': len(segments), 'primaryEdges': selection['cad_primary_edges'],
        'reviewEdges': selection['cad_review_edges'], 'ocrBoxes': len(p._confirmed_text_boxes(annotations)),
        'primaryDimensions': sum(d.get('state') == 'primary' for d in model['dimensions']),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('controls', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    report = {
        'scope': 'Paired cached-OCR CV replay; no live Qwen, Tesseract or HAWP; no training',
        'opencv': cv2.__version__,
        'processorSha256': hashlib.sha256(Path(p.__file__).read_bytes()).hexdigest(),
        'controls': [],
    }
    for path in sorted((args.controls / 'graphs').glob('*/graph.json')):
        graph = json.loads(path.read_text())
        image_path = path.with_name('prepared-input.png')
        bgr = cv2.imread(str(image_path))
        if bgr is None or bgr.shape[1::-1] != (graph['image']['width'], graph['image']['height']):
            raise ValueError(f'Graph/image mismatch: {path}')
        rejected = impossible_cached_boxes(graph)
        before = deepcopy(graph['annotations'])
        after = [item for item in deepcopy(before) if item['id'] not in rejected]
        item = {
            'control': path.parent.name,
            'graphSha256': hashlib.sha256(path.read_bytes()).hexdigest(),
            'imageSha256': hashlib.sha256(image_path.read_bytes()).hexdigest(),
            'cachedModel': graph.get('ocr', {}).get('qwen', {}).get('model'),
            'cachedAnalysisStatus': graph.get('analysisStatus'),
            'rejectedImpossibleCropAnnotationIds': rejected,
        }
        for mode, annotations in [('before', before), ('after', after)]:
            item[mode] = replay(graph, bgr, annotations, args.output / path.parent.name / mode)
        report['controls'].append(item)
        print(json.dumps(item, ensure_ascii=False), flush=True)
    if not report['controls']:
        raise ValueError('No graphs/*/graph.json controls found')
    (args.output / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
