from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json
import sqlite3

from clips import prune_clips
from media_retention import cleanup, MARKER
from snapshots import prune_snapshots


class RetentionTests(TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.db = self.root / 'person-activities.sqlite3'
        self.gallery = self.root / 'person-gallery.sqlite3'
        self.now = 1735696800000  # 2025-01-01 02:00 UTC
        self.policy = dict(tenantId='tenant', cameras={'cam': 'mapped'}, scenes={}, windows=[],
                           retention=dict(videos=1, images=3, reid=4, alerts=1, cases=None))
        name = sha256(b'cam').hexdigest()[:32] + '/' + 'a'*32 + '.mp4'
        photo = 'b'*64 + '/' + 'c'*32 + '.jpg'
        self.video = self.root / 'person-clips' / name
        self.poster = self.video.with_suffix('.jpg')
        self.person = self.root / 'person-snapshots' / photo
        self.reid = self.root / 'reid-snapshots' / ('d'*64 + '.jpg')
        self.files = [self.video, self.poster, self.person, self.reid]
        for file in self.files:
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text('media')
        request = dict(recorded_clip=dict(file=name, start_at='2025-01-01T00:00:00Z',
                                          end_at='2025-01-01T00:00:10Z'),
                       tracks=[dict(snapshot_file=photo), dict(snapshot_file='../../secret.jpg')])
        with sqlite3.connect(self.db) as db:
            db.execute('CREATE TABLE scene_descriptions(scene_id,camera_id,observed_at,payload)')
            db.execute('INSERT INTO scene_descriptions VALUES (?,?,?,?)',
                       ('s', 'cam', '2025-01-01T00:00:10Z', json.dumps(dict(input_request=request))))
        with sqlite3.connect(self.gallery) as db:
            db.execute('CREATE TABLE reid_encounters(id,scene_id,camera_id,observed_at,image_file)')
            db.execute('INSERT INTO reid_encounters VALUES (?,?,?,?,?)', ('d'*64, 's', 'cam', 1735689600, self.reid.name))

    def clean(self, hours=0):
        return cleanup(self.root, 'tenant', self.policy, self.now + hours * 3600000)

    def test_separate_timers_remove_only_expired_files_and_gallery_links(self):
        self.assertEqual(self.clean(), 1)
        self.assertFalse(self.video.exists())
        self.assertTrue(all(file.exists() for file in self.files[1:]))
        self.assertEqual(self.clean(1), 1)
        self.assertFalse(self.poster.exists())
        self.assertEqual(self.clean(2), 2)
        self.assertEqual(self.clean(3), 0)
        with sqlite3.connect(self.gallery) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM reid_encounters').fetchone()[0], 0)

    def test_bookmark_and_longest_of_file_and_evidence_deadlines(self):
        self.policy['scenes']['s'] = self.now - 1
        self.policy['windows'] = [dict(cameraId='mapped', start=self.now-7199000,
                                       end=self.now-7195000, until=self.now+60000)]
        self.assertEqual(self.clean(), 0)
        self.assertEqual(self.clean(1), 2)
        self.assertTrue(self.reid.exists())
        self.assertEqual(self.clean(2), 2)

    def test_invalid_policy_other_tenant_unmapped_camera_and_symlink_do_not_delete_files(self):
        self.policy['tenantId'] = 'other'
        with self.assertRaises(ValueError):
            self.clean(30)
        self.policy['tenantId'] = 'tenant'
        self.policy['retention']['images'] = 0
        with self.assertRaises(ValueError):
            self.clean(30)
        self.policy['retention']['images'] = None
        self.policy['cameras'] = {'unknown': 'mapped'}
        self.assertEqual(self.clean(30), 0)
        self.policy['cameras'] = {'cam': 'mapped'}
        self.video.unlink()
        self.video.symlink_to(self.poster)
        with self.assertRaises(ValueError):
            self.clean()
        self.assertTrue(all(file.exists() for file in self.files))

    def test_managed_installation_skips_legacy_pruning_even_when_offline(self):
        (self.root / MARKER).write_text('{}')
        with patch.dict('os.environ', BEHAVIOR_CLIP_RETENTION_HOURS='1'), patch('clips.time.time', return_value=1e10):
            prune_clips(self.db)
        prune_snapshots({}, self.db)
        self.assertTrue(self.video.exists())
        self.policy['retention'] = dict.fromkeys(self.policy['retention'])
        self.assertEqual(self.clean(1000), 0)

    def test_link_to_case_cannot_shorten_original_video_retention(self):
        self.policy['scenes']['s'] = self.now - 10000
        self.policy['retention']['videos'] = 10
        self.assertEqual(self.clean(), 0)
        self.assertEqual(self.clean(3), 3)
        self.assertTrue(self.video.exists())
        self.assertEqual(self.clean(8), 1)
