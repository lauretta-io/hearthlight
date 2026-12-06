import unittest

from interaction_areas import annotate_contact
from zone_crossings import crossing_events
from zone_explanations import zone_reports


class PolygonZoneTests(unittest.TestCase):
    def test_tracking_requires_the_polygon_and_its_start_and_end_lines(self):
        zone = {'id': 'flow', 'name': 'Door', 'kind': 'exit', 'region': [0, 0, 1, 1],
                'polygon': [[0, 0], [1, 0], [0, 1]], 'entryGate': .2, 'exitGate': .6}
        def track(track_id, y):
            return {'track_id': track_id, 'detections': [
                {'frame_index': i, 'box_xyxy': [x-1, y-5, x+1, y]}
                for i, x in enumerate([10, 30, 40, 75])
            ]}
        request = {'frame_size': {'width': 100, 'height': 100}, 'frame_count': 4,
                   'building_exit': {'id': 'exit'}, 'zones': [zone],
                   'tracks': [track(1, 20), track(2, 80), track(3, 50)]}
        self.assertEqual(list(crossing_events(request)), [1])
        request['tracks'] = [track(2, 80)]
        self.assertEqual(zone_reports(request)[0]['occupied_frames'], 1)

    def test_merchandise_overlap_excludes_the_corner_outside_the_polygon(self):
        zone = {'id': 'display', 'name': 'Display', 'itemHoldingArea': True, 'region': [0, 0, 1, 1],
                'polygon': [[0, 0], [1, 0], [0, 1]]}
        request = {'frame_size': {'width': 100, 'height': 100}, 'zones': [zone]}
        raw = {'interaction_area_id': 'display', 'interaction_target_role': 'displayed_item'}
        rows = [{'target_kind': 'object', 'start_frame': 0, 'end_frame': 0}]
        with self.assertRaisesRegex(ValueError, 'contact_track_outside_declared_area'):
            annotate_contact(rows, raw, request, {'detections': [{'frame_index': 0, 'box_xyxy': [70, 70, 90, 90]}]})
        annotate_contact(rows, raw, request, {'detections': [{'frame_index': 0, 'box_xyxy': [20, 20, 40, 40]}]})
        self.assertEqual(rows[0]['interaction_area_id'], 'display')
