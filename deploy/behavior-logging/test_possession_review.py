from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest
from unittest.mock import Mock

from PIL import Image

from activity import ActivityStore, parse_activity
from object_focus import needed, refine_reports
from possession_review import review_possessions


class PossessionReviewTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = ActivityStore(Path(folder.name) / 'activities.db')
        self.addCleanup(self.store.db.close)
        self.frames = [Image.new('RGB', (84, 96), color) for color in ['white', 'red', 'blue', 'green', 'yellow', 'black']]
        self.boxes = [(i, [10, 10, 72, 90]) for i in [1, 3, 5]]
        self.model = Mock(vlm_id='existing-qwen')
        self.first = {'sample_id': 'first', 'camera_id': 'a', 'sampled_at': '2026-12-16T12:00:01+00:00'}
        self.pickup = {'item': 'box', 'appearance': 'brown carton', 'action': 'pick_up', 'start_frame': 0,
                       'end_frame': 2, 'actor': 'target', 'certainty': 'clear', 'evidence': 'Lifted off a shelf.'}
        row, = self.store.record(self.first, 4, 'alias', self.boxes, {'events': [self.pickup]})
        self.pickup_id = row['event_id']
        self.assertEqual(row['possession_status'], 'observed_with_person')
        self.prior = self.store.prior_state('p', ['p', 'alias'])
        self.track = {'track_id': 1, 'person_id': 'p', 'prior_state': self.prior,
                      'detections': [{'frame_index': i, 'box_xyxy': box} for i, box in self.boxes]}
        self.sample = {'camera_id': 'b', 'sample_id': 'second', 'activity_model': 'qwen', 'sample_fps': 2,
                       'activity_model_revision': '1', 'sample_started_at': '2026-12-16T12:00:07+00:00',
                       'sampled_at': '2026-12-16T12:00:10+00:00'}
        self.rule = {'activatedAt': '2026-12-16T11:58:00.000Z'}
        self.absent = {'result': 'absent', 'item_visible': False, 'both_hands_empty': True,
                       'carrying_area_clear': True, 'start_frame': 0, 'end_frame': 2,
                       'evidence': 'Both empty hands and torso clearly visible.'}

    def review(self, response=None, events=(), fragment=None, omitted=False):
        self.model.describe.return_value = json.dumps(response or self.absent)
        report = {'description': 'Walking.', 'track_id': 1, 'events': list(events), 'analysis_status': 'analyzed', 'error_code': None}
        self.request = {'tracks': [self.track]}
        self.analysis = {'scene_description': 'Store', 'persons': [] if omitted else [report]}
        if fragment:
            self.request['tracks'].append({**self.track, 'track_id': 2, 'person_id': 'alias'})
            self.analysis['persons'].append({**report, 'track_id': 2, 'events': [fragment]})
        review_possessions(self.model, self.frames, self.request, self.analysis, self.sample, self.rule)
        return self.analysis['persons'][0]

    def save(self):
        result = self.store.record_analysis(self.sample, self.request, self.analysis, '', 'analyzed')
        row, = result['activities']
        self.assertEqual(row['pickup_event_id'], self.pickup_id)
        self.assertEqual((row['start_frame'], row['end_frame']), (1, 5))
        self.prior = self.store.prior_state('p', ['p', 'alias'])
        self.track['prior_state'] = self.prior
        self.assertEqual(len(self.prior), 1)
        return row

    def test_cross_camera_recheck_then_absence_persists_for_merged_person(self):
        result = self.review({**self.absent, 'result': 'present', 'item_visible': True, 'both_hands_empty': False,
                              'evidence': 'Brown box in both hands.'})
        self.assertIn('brown carton', self.model.describe.call_args.args[1])
        self.assertEqual(result['state_changes']['new_possessions'][0]['action'], 'hold')
        self.assertEqual(self.save()['possession_status'], 'observed_with_person')
        self.assertEqual(self.prior[0]['pickup_event_id'], self.pickup_id)
        self.assertEqual(self.prior[0]['last_observed_at'], self.sample['sampled_at'])
        self.sample.update(sample_id='third', camera_id='c', sample_started_at='2026-12-16T12:00:12+00:00',
                           sampled_at='2026-12-16T12:00:15+00:00')
        result = self.review(omitted=True)
        self.assertEqual(result['state_changes']['ended_possessions'][0]['action'], 'seen_without_item')
        self.assertEqual(self.save()['possession_status'], 'observed_absent')
        self.assertEqual(self.prior[0]['last_observed_possession'], 'observed_absent')
        self.assertNotIn('pickup_event_id', self.prior[0])
        self.model.reset_mock()
        self.sample.update(sample_started_at='2026-12-16T12:00:18+00:00')
        self.review()
        self.model.describe.assert_not_called()

    def test_partial_occluded_malformed_and_identical_views_cannot_trigger(self):
        for patch in [{'result': 'unclear'}, {'both_hands_empty': False}, {'item_visible': True},
                      {'carrying_area_clear': 'true'}, {'end_frame': 0}, {'end_frame': 7}, {'evidence': ''},
                      {'evidence': 'Holding a box in frame 1 but hands empty later.'},
                      {'evidence': 'The person is holding a white and red object in frame 1, but it is not visible later.'},
                      {'evidence': 'The hands are obscured by the counter.'},
                      {'evidence': 'The person is not holding or carrying a box in any of the frames.'}]:
            self.assertFalse(self.review({**self.absent, **patch})['events'])
        self.track['detections'][-1]['box_xyxy'][2] = self.frames[5].width
        self.assertFalse(self.review()['events'])
        self.track['detections'][-1]['box_xyxy'][2] = 72
        self.frames[5] = self.frames[1]
        self.assertFalse(self.review()['events'])
        self.model.describe.side_effect = ValueError('bad output')
        self.assertFalse(self.review()['events'])
        with self.assertRaises(ValueError):
            parse_activity(json.dumps({'description': 'Walking', 'events': [{**self.pickup, 'action': 'seen_without_item'}]}), 3)

    def test_matching_evidence_in_another_fragment_and_visible_release_preempt_absence(self):
        for action in ['put_down', 'give', 'put_in_bag', 'hold', 'carry', 'pick_up']:
            self.assertFalse(self.review(fragment={**self.pickup, 'action': action})['events'])
        self.model.describe.assert_not_called()

    def test_no_rechecks_before_activation_or_without_a_confirmed_pickup(self):
        for patch in [{'last_taken_at': '2026-12-16T11:57:00Z'}, {'last_acquisition_type': 'receive'},
                      {'last_observed_possession': 'observed_released'}, {'last_observed_possession': 'observed_in_bag'},
                      {'last_observed_at': self.sample['sampled_at']}, {'item': 'shelf'}, {'pickup_event_id': None}]:
            self.track['prior_state'] = [{**self.prior[0], **patch}]
            self.assertFalse(self.review()['events'])
        self.model.describe.assert_not_called()

    def test_reworded_handoff_ends_the_original_possession(self):
        release = {**self.pickup, 'item': 'package', 'appearance': 'brown cardboard', 'action': 'give',
                   'start_frame': 1, 'end_frame': 5}
        self.review(events=[release])
        self.model.describe.assert_not_called()
        self.assertEqual(self.save()['possession_status'], 'observed_released')
        self.assertNotIn('pickup_event_id', self.prior[0])

    def test_existing_item_does_not_duplicate_when_the_model_says_parcel(self):
        hold = {**self.pickup, 'item': 'parcel', 'appearance': 'brown cardboard', 'action': 'carry',
                'start_frame': 1, 'end_frame': 5}
        self.review({**self.absent, 'result': 'present', 'item_visible': True, 'both_hands_empty': False,
                     'evidence': 'Carries the same brown carton.'}, events=[hold])
        self.assertEqual(self.save()['item'], 'box')
        self.assertTrue(needed(self.track, {'description': 'Picks up a parcel from a shelf.', 'events': [hold]}))

    def test_close_up_hold_does_not_replace_the_pickup(self):
        pickup = {**self.pickup, 'start_frame': 1, 'end_frame': 5}
        report = {'description': 'Touching a shelf.', 'events': [pickup], 'track_id': 1}
        self.model.describe.return_value = json.dumps({'description': 'Holding the carton.',
            'events': [{**self.pickup, 'action': 'hold'}], 'interactions': []})
        refine_reports(self.model, self.frames, {'tracks': [self.track]}, {'persons': [report], 'scene_description': 'Office'})
        self.assertEqual(report['object_refinement']['status'], 'evaluated')
        self.assertIn(pickup, report['events'])
        self.assertIn(pickup, report['state_changes']['new_possessions'])
