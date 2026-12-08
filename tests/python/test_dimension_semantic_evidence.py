import copy
import unittest
from annotation_linking import link_annotations


class DimensionSemanticEvidenceTests(unittest.TestCase):
    def model(self, text='800', kind='length', label_state='primary'):
        return {
            'sourceImage': {'width': 1000, 'height': 800},
            'pipes': [{'id': 'P', 'state': 'primary', 'geometry': [[50, 100], [950, 100]]}],
            'symbols': [],
            'labels': [{'id': 'A', 'text': text, 'state': label_state,
                        'bbox': {'x': 300, 'y': 80, 'w': 60, 'h': 15}}],
            'dimensions': [{'id': 'D', 'kind': kind, 'rawText': text,
                            'value': 800, 'unit': 'mm', 'dimensionUnit': 'mm',
                            'state': 'review', 'confidence': .99,
                            'sourceAnnotationId': 'A',
                            'bbox': {'x': 300, 'y': 80, 'w': 60, 'h': 15}}],
            'reviewTasks': [{'kind': 'assign_dimension', 'targetIds': ['D', 'A'], 'status': 'open'}],
        }

    def test_bare_numbers_remain_review_independent_of_value(self):
        for text in ('19', '52', '1500', '3200'):
            with self.subTest(text=text):
                original = self.model(text)
                saved = copy.deepcopy(original)
                result, stats = link_annotations(original)
                dimension = result['dimensions'][0]
                self.assertEqual(dimension['state'], 'review')
                self.assertEqual(dimension.get('targetId'), 'P')
                self.assertEqual(dimension['candidateTargetIds'], ['P'])
                self.assertEqual(result['reviewTasks'][0]['status'], 'open')
                self.assertEqual(stats['linkedDimensions'], 1)
                self.assertEqual(original, saved)

    def test_ambiguous_targets_are_counted_without_semantic_confirmation(self):
        model = self.model('800')
        model['pipes'] = [
            {'id': 'P1', 'state': 'primary', 'geometry': [[50, 90], [950, 90]]},
            {'id': 'P2', 'state': 'primary', 'geometry': [[50, 110], [950, 110]]},
        ]
        model['dimensions'][0]['bbox'] = {'x': 300, 'y': 94, 'w': 60, 'h': 12}
        result, stats = link_annotations(model)
        self.assertEqual(result['dimensions'][0]['candidateTargetIds'], ['P1', 'P2'])
        self.assertIsNone(result['dimensions'][0].get('targetId'))
        self.assertEqual(result['dimensions'][0]['state'], 'review')
        self.assertEqual(stats['ambiguousDimensions'], 1)

    def test_explicit_units_with_verified_text_can_be_linked(self):
        for text in ('800 мм', '800mm', '1,5 м'):
            result, _ = link_annotations(self.model(text))
            self.assertEqual(result['dimensions'][0]['state'], 'primary')
            self.assertEqual(result['dimensions'][0]['targetId'], 'P')
            self.assertEqual(result['reviewTasks'][0]['status'], 'resolved')

    def test_unverified_explicit_units_remain_review(self):
        result, _ = link_annotations(self.model('800 мм', label_state='review'))
        self.assertEqual(result['dimensions'][0]['state'], 'review')

    def test_note_row_is_not_a_dimension(self):
        model = self.model('800 мм')
        model['labels'][0]['noteRow'] = True
        result, _ = link_annotations(model)
        self.assertEqual(result['dimensions'][0]['state'], 'review')

    def test_explicit_diameter_is_supported(self):
        for text in ('Ø32', 'DN 50', 'ДУ25'):
            result, _ = link_annotations(self.model(text, kind='diameter'))
            self.assertEqual(result['dimensions'][0]['state'], 'primary')

    def test_explicit_dimension_confirmation_can_accept_bare_value(self):
        model = self.model('800')
        model['dimensions'][0]['verified'] = True
        result, _ = link_annotations(model)
        self.assertEqual(result['dimensions'][0]['targetId'], 'P')

    def test_excluded_dimension_is_not_promoted(self):
        model = self.model('800 мм')
        model['dimensions'][0]['include'] = False
        result, _ = link_annotations(model)
        self.assertEqual(result['dimensions'][0]['state'], 'review')

    def test_confirmed_assignment_is_preserved(self):
        model = self.model('800')
        model['dimensions'][0].update(state='primary', targetId='P')
        result, _ = link_annotations(model)
        self.assertEqual(result['dimensions'][0]['targetId'], 'P')
        self.assertEqual(result['dimensions'][0]['state'], 'primary')

    def test_rejected_dimension_is_not_promoted(self):
        model = self.model('800 мм')
        model['dimensions'][0]['state'] = 'rejected'
        result, _ = link_annotations(model)
        self.assertEqual(result['dimensions'][0]['state'], 'rejected')


if __name__ == '__main__':
    unittest.main()
