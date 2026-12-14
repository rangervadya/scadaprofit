"""OCR crop coordinates must not create masks on neighbouring geometry."""
import unittest
from unittest.mock import patch

from PIL import Image

import processor


class BlockOcrBoundsTests(unittest.TestCase):
    def recognize(self, boxes, scale=1.0):
        image = Image.new('RGB', (1000, 800), 'white')
        block = {'x': 100, 'y': 100, 'w': 200, 'h': 160, 'source_boxes': 5}
        response = {'annotations': [
            {'text': 'Участок', 'bbox': box, 'confidence': 80} for box in boxes
        ]}

        def fake_call(crop, *args, **kwargs):
            return response, scale, tuple(round(size * scale) for size in crop.size)

        with patch('processor._candidate_handwritten_text_blocks', return_value=[block]), \
                patch('processor._detect_handwritten_row_bands', return_value=[]), \
                patch('processor._qwen_call', side_effect=fake_call):
            return processor._run_handwritten_block_ocr(
                image, [], url='http://unused.test', model='qwen3-vl:8b-instruct',
                timeout=20, max_edge=1280, max_tokens=1024,
            )

    def test_box_inside_page_but_outside_sent_crop_is_rejected(self):
        lines, diagnostics = self.recognize([[500, 60, 900, 160]])
        self.assertEqual(lines, [])
        self.assertEqual(diagnostics[0]['rejected_out_of_bounds_boxes'], 1)
        self.assertEqual(diagnostics[0]['accepted_lines'], 0)

    def test_resized_box_maps_back_to_original_crop(self):
        lines, _ = self.recognize([[10, 10, 50, 20]], scale=.5)
        self.assertEqual(lines[0]['bbox'], {'x': 108, 'y': 108, 'w': 80, 'h': 20})

    def test_bounds_apply_to_resized_image(self):
        lines, diagnostics = self.recognize([[110, 10, 120, 25]], scale=.5)
        self.assertEqual(lines, [])
        self.assertEqual(diagnostics[0]['rejected_out_of_bounds_boxes'], 1)

    def test_invalid_box_does_not_discard_later_valid_line(self):
        lines, diagnostics = self.recognize([
            {'x': -3, 'y': 10, 'w': 40, 'h': 15},
            {'x': 10, 'y': 10, 'w': 40, 'h': 15},
        ])
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]['bbox'], {'x': 98, 'y': 98, 'w': 40, 'h': 15})
        self.assertEqual(diagnostics[0]['rejected_out_of_bounds_boxes'], 1)

    def test_nonfinite_reversed_and_spilling_boxes_are_rejected(self):
        for box in ([10, 10, 50, float('inf')], [float('nan'), 10, 50, 30],
                    [50, 10, 10, 30], [10, 10, 50, 190], [10, 10, 225, 30]):
            with self.subTest(box=box):
                lines, diagnostics = self.recognize([box])
                self.assertEqual(lines, [])
                self.assertEqual(diagnostics[0]['rejected_out_of_bounds_boxes'], 1)

    def test_box_touching_crop_edge_is_kept(self):
        lines, diagnostics = self.recognize([[10, 10, 224, 184]])
        self.assertEqual(len(lines), 1)
        self.assertNotIn('rejected_out_of_bounds_boxes', diagnostics[0])


if __name__ == '__main__':
    unittest.main()
