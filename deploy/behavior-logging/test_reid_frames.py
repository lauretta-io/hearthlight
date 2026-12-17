from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

import numpy as np
from PIL import Image, ImageFilter

from person_reid import PersonGallery
from reid_frames import track_views
from snapshots import capture_snapshots


class ViewSelectionTests(unittest.TestCase):
    def setUp(self):
        rng = np.random.default_rng(23)
        self.image = Image.fromarray(rng.integers(0, 256, (240, 200, 3), dtype=np.uint8))
        self.clear = (50, 30, 130, 200)
        self.partial = (100, 20, 200, 208)

    def test_prefers_sharp_complete_views_and_snapshot_uses_best(self):
        blurred = self.image.filter(ImageFilter.GaussianBlur(6))
        images = [self.image, blurred, self.image, self.image, self.image]
        track = [(0, self.partial), (1, self.clear), (2, self.clear), (3, self.clear), (4, self.clear)]
        views, _ = track_views(images, [track, [(3, (60, 30, 110, 200))]])
        self.assertEqual([i for i, _ in views.frames], [2, 4])
        actor = dict(person_id='one', detections=[dict(frame_index=i, box_xyxy=b) for i, b in track])
        views.record(actor)
        with TemporaryDirectory() as root:
            capture_snapshots(images, {'tracks': [actor], 'camera_id': 'a'}, Path(root) / 'log.db')
            self.assertEqual(actor['snapshot_frame'], 2)
            self.assertEqual(actor['matching_frames'], [2, 4])

    def test_remains_usable_at_the_edge_but_has_lower_gallery_quality(self):
        images = [self.image] * 3
        complete, = track_views(images, [[(i, self.clear) for i in range(3)]])
        partial, = track_views(images, [[(i, self.partial) for i in range(3)]])
        self.assertLess(partial.quality, complete.quality)
        self.assertGreaterEqual(partial.quality, .3)

    def test_unusable_crops_cannot_manufacture_a_second_view(self):
        model = Mock()
        images = [self.image] * 3
        view, = track_views(images, [[(0, self.clear), (1, (1, 5, 21, 85)), (2, (10, 5, 60, 48))]])
        self.assertIsNone(view.embed(model, images))
        model.embed.assert_not_called()

    def test_long_exit_uses_a_bounded_set_distributed_over_the_track(self):
        view, = track_views([self.image] * 48, [[(i, self.clear) for i in range(48)]])
        self.assertEqual({i // 8 for i, _ in view.frames}, set(range(6)))
        self.assertEqual(len(view.frames), 6)


class FragmentTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.gallery = PersonGallery(Path(folder.name) / 'gallery.sqlite3', 'test')
        self.addCleanup(self.gallery.db.close)
        self.vector = np.array([1, 0], np.float32)
        self.box = (100, 15, 180, 150)
        self.first = [(i, self.box) for i in [0, 1, 2]]
        self.second = [(i, (102, 15, 182, 150)) for i in [5, 6, 7]]

    def assign(self, second, other=None):
        return self.gallery.assign([self.vector, self.vector if other is None else other],
                                   tracks=[self.first, second], sample_fps=2)

    def test_short_uncontested_gap_creates_one_identity_and_one_prototype(self):
        a, b = self.assign(self.second)
        self.assertTrue(a)
        self.assertEqual(a, b)
        self.assertEqual(len(self.gallery.bank.vectors({a})), 1)
        self.assertEqual(self.gallery.db.execute('SELECT COUNT(*) FROM identity_births').fetchone()[0], 1)
        self.assertEqual([i for i, _ in self.first], [0, 1, 2])
        self.assertEqual([i for i, _ in self.second], [5, 6, 7])

    def test_simultaneously_visible_tracks_remain_separate(self):
        a, b = self.assign(self.first)
        self.assertNotEqual(a, b)

    def test_long_gap_remains_separate(self):
        a, b = self.assign([(i + 1, box) for i, box in self.second])
        self.assertNotEqual(a, b)

    def test_spatially_distant_tracks_remain_separate(self):
        a, b = self.assign([(i, (0, 10, 55, 140)) for i, _ in self.second])
        self.assertNotEqual(a, b)

    def test_ordinary_similarity_is_insufficient_to_share_a_new_id(self):
        a, b = self.assign(self.second, np.array([.86, .51], np.float32))
        self.assertNotEqual(a, b)

    def test_unidentified_person_in_the_gap_blocks_reuse(self):
        a, b, unknown = self.gallery.assign([self.vector, self.vector, None], sample_fps=2,
            tracks=[self.first, self.second, [(3, self.box)]])
        self.assertIsNone(unknown)
        self.assertNotEqual(a, b)
