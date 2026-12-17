from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from frame_sampling import sample_packages, select_frames
from tracking import PersonDetector
from scene import scene_protocol


def track(indices):
    return {'detections': [{'frame_index': i, 'box_xyxy': [30, 5, 70, 95]} for i in indices]}


class FrameSamplingTests(unittest.TestCase):
    def setUp(self):
        self.frames = [Image.new('RGB', (100, 100)) for _ in range(32)]

    def test_empty_scene_protocol_does_not_suggest_a_track(self):
        self.assertIn('"persons":[]', scene_protocol([], True))
        self.assertNotIn('"track_id"', scene_protocol([], True))
        self.assertIn('Merchandise removal', scene_protocol([track([1, 2])], True))
        self.assertNotIn('Merchandise removal', scene_protocol([track([1, 2])], False))

    def test_empty_and_static_clips_keep_uniform_coverage(self):
        uniform = [0, 4, 9, 13, 18, 22, 27, 31]
        self.assertEqual(select_frames([], []), [])
        self.assertEqual(select_frames(self.frames, []), uniform)
        self.frames[7].paste('white', (0, 0, 100, 100))
        self.assertEqual(select_frames(self.frames, [track(range(32))]), uniform)

    def test_brief_appearances_get_two_frames(self):
        tracks = [track(range(32)), track([6, 7]), track([16, 17]), track([27])]
        indices = select_frames(self.frames, tracks)
        self.assertEqual(len(indices), 8)
        self.assertEqual(indices, sorted(set(indices)))
        self.assertTrue({0, 6, 7, 16, 17, 31}.issubset(indices))
        self.assertEqual(indices, select_frames(self.frames, tracks))

    def test_motion_by_an_arm_includes_before_and_after(self):
        for frame in self.frames[11:]:
            frame.paste('white', (21, 40, 38, 62))
        self.assertTrue({10, 11}.issubset(select_frames(self.frames, [track(range(32))])))

    def test_crossing_uses_polygon_and_not_just_its_bounds(self):
        zone = {'region': [0, 0, 1, 1], 'polygon': [[0, 0], [1, 1], [0, 1]]}
        actor = track(range(32))
        for obs in actor['detections'][12:]:
            obs['box_xyxy'] = [85, 5, 95, 80]
        self.assertTrue({11, 12}.issubset(select_frames(self.frames, [actor], [zone])))

    def test_display_overlap_can_change_without_feet_crossing(self):
        zone = {'itemHoldingArea': True, 'region': [.73, 0, .9, .45]}
        actor = track(range(32))
        for obs in actor['detections'][17:]:
            obs['box_xyxy'] = [35, 5, 75, 95]
        self.assertTrue({16, 17}.issubset(select_frames(self.frames, [actor], [zone])))

    @patch('frame_sampling.package_frames')
    def test_package_hints_use_detection_indices_and_bounded_batches(self, classify):
        def hits(models, frames, batch):
            return [j for j, d in enumerate(batch) if d['frame_index'] in (10, 26)]
        classify.side_effect = hits
        tracks = [track(range(2, 31)) for _ in range(4)]
        sample_packages(None, self.frames, tracks)
        batches = [len(c.args[2]) for c in classify.call_args_list]
        self.assertLessEqual(max(batches), 8)
        self.assertEqual(sum(batches), 64)
        self.assertEqual(tracks[0]['package_frame_indices'], [10, 26])
        self.assertTrue({0, 10, 26, 31}.issubset(select_frames(self.frames, tracks)))

    def test_sparse_crops_return_source_indices(self):
        frames = [1, 2, 6, 9, 12, 15, 16, 17, 23, 25, 28]
        result = select_frames(self.frames, [track(frames)], candidates=reversed(frames))
        self.assertEqual(len(result), 8)
        self.assertEqual((result[0], result[-1]), (1, 28))
        self.assertTrue(set(result).issubset(frames))

    def test_detector_keeps_batch_order_and_fails_on_missing_predictions(self):
        detector = PersonDetector.__new__(PersonDetector)
        detector.device = 'cpu'
        batches = []

        def predict(images, **kwargs):
            batches.append(len(images))
            results = []
            for i in images:
                boxes = Mock()
                boxes.xyxy.cpu.return_value.tolist.return_value = [[i, 0, i+1, 20]]
                results.append(SimpleNamespace(boxes=boxes))
            return results

        detector.model = SimpleNamespace(predict=predict)
        boxes = detector.detect(list(range(19)))
        self.assertEqual([b[0][0] for b in boxes], list(range(19)))
        self.assertEqual(batches, [8, 8, 3])
        detector.model.predict = Mock(return_value=[])
        with self.assertRaisesRegex(ValueError, 'incomplete_person_detections'):
            detector.detect([0])
