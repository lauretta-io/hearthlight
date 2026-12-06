from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from PIL import Image

from activity import ActivityStore
from incidents import parse_incidents
from moments import initialize, prepare, commit
from scene import build_request, parse_scene


def incident(kind='lying_on_floor', **extra):
    row = {'incident_type': kind, 'actor_track_id': 1, 'certainty': 'clear',
           'evidence': 'Person lies flat on the floor.', 'start_frame': 0, 'end_frame': 2}
    if kind in {'strike_object', 'kick_object', 'throw_object', 'object_damaged'}:
        row.update(item='chair', appearance='black office chair', evidence='Foot kicks chair over.')
    return {**row, **extra}


class IncidentParsingTests(unittest.TestCase):
    def setUp(self):
        self.frames = [Image.new('RGB', (64, 64), color) for color in ('white', 'red', 'blue')]
        self.catalog = {1: {'track_id': 1, 'person_id': 'alice-id', 'detections': [
            {'frame_index': index, 'box_xyxy': [0, 0, 20, 50]} for index in range(3)]},
            2: {'track_id': 2, 'person_id': 'bob-id', 'detections': [{'frame_index': 2, 'box_xyxy': [30, 0, 60, 50]}]}}

    def parse(self, rows, track_id=1):
        return parse_incidents(rows, track_id, self.catalog, self.frames)

    def test_medical_and_property_incidents_keep_only_validated_fields(self):
        rows = self.parse([incident('convulsive_movement', person_id='invented'), incident('kick_object')])
        self.assertEqual([row['incident_type'] for row in rows], ['convulsive_movement', 'kick_object'])
        self.assertEqual([row['category'] for row in rows], ['medical', 'property_damage'])
        self.assertNotIn('person_id', rows[0])
        self.assertNotIn('item', rows[0])
        self.assertEqual((rows[1]['item'], rows[1]['actor']), ('chair', 'target'))

    def test_missing_incidents_are_empty(self):
        self.assertEqual(self.parse(None), [])
        self.assertEqual(self.parse([]), [])

    def test_unknown_types_and_free_text_diagnoses_are_rejected(self):
        for value in [incident('seizure'), incident('theft'), 'person had a seizure', incident(certainty='likely')]:
            with self.assertRaises(ValueError):
                self.parse([value])

    def test_property_damage_requires_the_object(self):
        with self.assertRaisesRegex(ValueError, 'invalid_incident_description'):
            self.parse([incident('object_damaged', item='')])

    def test_motion_needs_distinct_frames_but_a_body_on_the_floor_does_not(self):
        with self.assertRaisesRegex(ValueError, 'distinct_evidence'):
            self.parse([incident('fall', start_frame=1, end_frame=1)])
        self.assertEqual(self.parse([incident('fall', start_frame=1, end_frame=1, certainty='unclear')])[0]['certainty'], 'unclear')
        self.assertEqual(len(self.parse([incident('lying_on_floor', start_frame=1, end_frame=1)])), 1)

    def test_frames_and_actor_must_belong_to_this_track(self):
        with self.assertRaisesRegex(ValueError, 'outside_person_track'):
            self.parse([incident(actor_track_id=2, start_frame=0)], track_id=2)
        with self.assertRaisesRegex(ValueError, 'actor_track_mismatch'):
            self.parse([incident(actor_track_id=2)])
        self.assertEqual(self.parse([incident(actor_track_id=None)])[0]['actor'], 'unclear')

    def test_too_many_incidents_are_rejected(self):
        with self.assertRaisesRegex(ValueError, 'invalid_incidents'):
            self.parse([incident()] * 5)


class IncidentStorageTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = ActivityStore(Path(folder.name) / 'activities.sqlite3')
        self.addCleanup(self.store.db.close)
        self.sample = {'sample_id': 'clip-one', 'camera_id': 'camera-one', 'camera_name': 'Office',
                       'sampled_at': datetime.now(timezone.utc).isoformat(), 'sample_started_at': '2026-12-03T12:00:00+00:00',
                       'sample_fps': 2, 'activity_model': 'fixture', 'activity_model_revision': 'revision'}
        self.frames = [Image.new('RGB', (64, 64), color) for color in ('white', 'red', 'blue')]
        self.request = build_request(self.sample, self.frames, [[(i, (0, 0, 20, 50)) for i in range(3)]], ['alice-id'])

    def test_incidents_reach_the_behavior_payload_with_trusted_identity(self):
        output = {'scene_description': 'A person falls.', 'persons': [{'track_id': 1, 'description': 'Falls to the floor.',
                  'new_interactions': [], 'ended_interactions': [], 'new_possessions': [], 'ended_possessions': [],
                  'incidents': [incident('fall'), incident('lying_on_floor', certainty='unclear')], 'exits': []}]}
        raw = json.dumps(output)
        analysis = parse_scene(raw, self.request, self.frames)
        self.assertEqual(analysis['persons'][0]['analysis_status'], 'analyzed')
        result = self.store.record_analysis(self.sample, self.request, analysis, raw, 'analyzed')
        rows = result['behaviors'][0]['incidents']
        self.assertEqual([row['incident_type'] for row in rows], ['fall', 'lying_on_floor'])
        self.assertEqual(rows[0]['person_id'], 'alice-id')
        self.assertEqual(rows[0]['attributed_person_id'], 'alice-id')
        self.assertIsNone(rows[1]['attributed_person_id'])
        self.assertEqual(len({row['incident_id'] for row in rows}), 2)
        stored = json.loads(self.store.db.execute('SELECT payload FROM person_behaviors').fetchone()[0])
        self.assertEqual(stored['incidents'], rows)

    def test_invalid_incident_marks_report_partial_without_losing_behavior(self):
        output = {'scene_description': 'A person.', 'persons': [{'track_id': 1, 'description': 'Standing.',
                  'new_interactions': [], 'ended_interactions': [], 'new_possessions': [], 'ended_possessions': [],
                  'incidents': [incident('seizure')], 'exits': []}]}
        analysis = parse_scene(json.dumps(output), self.request, self.frames)
        report = analysis['persons'][0]
        self.assertEqual((report['analysis_status'], report['error_code'], report['incidents']), ('partial', 'invalid_incident_type', []))


class IncidentMomentTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        initialize(self.db)
        self.prompts = []

    def record(self, n, incidents):
        sample = {'sample_id': f'scene-{n}', 'camera_id': 'camera-a', 'sampled_at': f'2026-12-03T12:00:{n:02d}Z',
                  'alert_rules': [{'id': 'rule-floor', 'name': 'Person down', 'condition': {'kind': 'person_incident', 'incidents': ['lying_on_floor']}}]}
        report = {'description': 'Lying on the floor.', 'events': [], 'interactions': [],
                  'incidents': [{**row, 'actor': 'target', 'category': 'medical'} for row in incidents]}
        def evaluate(prompt, **kwargs):
            self.prompts.append(prompt)
            return json.dumps({'summary': 'Lying on the floor.', 'behavior_changed': False, 'matched_rule_ids': ['rule-floor']})
        value = prepare(self.db, sample, {'person_id': 'person-a', 'track_id': 1}, report, 'Office.', evaluate)
        with self.db:
            commit(self.db, value)
        return value

    def test_new_incident_starts_a_keyframe_and_ongoing_one_extends_it(self):
        self.record(1, [])
        floor = {'incident_type': 'lying_on_floor', 'certainty': 'clear', 'evidence': 'On the floor.', 'start_frame': 0, 'end_frame': 1}
        second = self.record(2, [floor])
        third = self.record(3, [floor])
        self.assertTrue(second['keyframe'])
        self.assertIn({'kind': 'incident_change', 'incident_type': 'lying_on_floor', 'category': 'medical'}, second['changes'])
        self.assertFalse(third['keyframe'])
        self.assertEqual(second['matched_rule_ids'], ['rule-floor'])
        self.assertIn('person_incident', self.prompts[-1])

    def test_unclear_incidents_do_not_create_keyframes(self):
        self.record(1, [])
        value = self.record(2, [{'incident_type': 'lying_on_floor', 'certainty': 'unclear', 'evidence': 'Maybe.', 'start_frame': 0, 'end_frame': 1}])
        self.assertFalse(value['keyframe'])


if __name__ == '__main__':
    unittest.main()
