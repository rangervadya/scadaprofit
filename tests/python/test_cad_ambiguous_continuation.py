import unittest
import processor


class AmbiguousContinuationTests(unittest.TestCase):
    def star(self, role):
        nodes = [{'id': 'C'}, {'id': 'R'}, {'id': 'L'}, {'id': 'U'}]
        edges = []
        for name, end in [('R', [24, 0]), ('L', [-60, 0]), ('U', [0, 60])]:
            edges.append({'id': name, 'from': 'C', 'to': name,
                          'geometry': [[0, 0], end], 'component_id': 'cluster',
                          'component_role': role, 'ink_support': 1.0, 'ocr_overlap': 0.0})
        return nodes, edges

    def test_collinearity_does_not_override_ambiguous_veto(self):
        nodes, edges = self.star('ambiguous')
        processor.select_primary_cad_edges(nodes, edges, 1000)
        self.assertTrue(all(not edge['cad_include'] for edge in edges))
        self.assertTrue(all(edge['cad_reason'] == 'ambiguous-component-review' for edge in edges))

    def test_endpoint_hint_does_not_override_ambiguous_veto(self):
        nodes, edges = self.star('ambiguous')
        edges[2]['continuation_candidate'] = True
        processor.select_primary_cad_edges(nodes, edges, 1000)
        self.assertFalse(edges[2]['cad_include'])

    def test_line_structure_keeps_collinear_continuation(self):
        nodes, edges = self.star('line_structure')
        processor.select_primary_cad_edges(nodes, edges, 1000)
        self.assertTrue(edges[0]['cad_include'])
        self.assertEqual(edges[0]['cad_reason'], 'collinear-continuation')

    def test_supported_multi_edge_ambiguous_route_remains_selected(self):
        nodes = [{'id': name} for name in ('A', 'B', 'C')]
        edges = [{'id': str(i), 'from': a, 'to': b,
                  'geometry': [[i * 40, 0], [(i + 1) * 40, 0]],
                  'component_id': 'route', 'component_role': 'ambiguous',
                  'ink_support': .95, 'ocr_overlap': 0.0}
                 for i, (a, b) in enumerate([('A', 'B'), ('B', 'C')])]
        processor.select_primary_cad_edges(
            nodes, edges, 1000, ocr_status={'qwen': {'complete': True}}
        )
        self.assertTrue(all(edge['cad_include'] for edge in edges))


if __name__ == '__main__':
    unittest.main()
