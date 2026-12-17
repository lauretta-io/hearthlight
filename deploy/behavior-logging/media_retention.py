"""Apply authenticated, tenant-scoped retention to locally recorded media."""
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from threading import Lock, Thread
import time

MARKER = 'media-retention.json'
_lock = Lock()
_next_run = 0


def managed(database):
    # Both capture processes share this marker. Never fall back to shorter
    # legacy lifetimes during a service restart or configuration outage.
    return (Path(database).parent / MARKER).exists()


def _timestamp(value):
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        raise ValueError('missing timezone')
    return int(stamp.timestamp() * 1000)


def _remove(root, name):
    target = root / name
    if not target.is_file():
        return False
    if target.resolve() != target or root not in target.parents:
        raise ValueError('unsafe media path')
    target.unlink(missing_ok=True)
    return True


def cleanup(logs, tenant, config, now_ms):
    root = Path(logs).resolve()
    policy, cameras = config['retention'], config['cameras']
    scenes, windows = config['scenes'], defaultdict(list)
    if not tenant or config['tenantId'] != tenant or not isinstance(cameras, dict) or not cameras:
        raise ValueError('invalid media scope')
    if set(policy) != {'videos', 'images', 'reid', 'alerts', 'cases'} or any(
            h is not None and (type(h) is not int or h < 1 or h > 87600) for h in policy.values()):
        raise ValueError('invalid media retention')
    if not isinstance(scenes, dict) or any(type(d) is not int or d <= 0 for d in scenes.values()):
        raise ValueError('invalid evidence deadlines')
    for window in config['windows']:
        start, end, until = window['start'], window['end'], window['until']
        if not (0 < start <= end and until > 0):
            raise ValueError('invalid evidence interval')
        windows[window['cameraId']].append((start, end, until))

    def evidence(scene, camera, start, end):
        until = scenes.get(scene, 0)
        for left, right, expires in windows[cameras[camera]]:
            if start <= right and end >= left:
                until = max(until, expires)
        return until

    def expires(kind, captured, until):
        hours = policy[kind]
        return max(until, float('inf') if hours is None else captured + hours * 3600000)

    # Read small pages to release SQLite locks between batches. A file shared
    # by several observations must survive the latest of their deadlines.
    files, protected = {}, {}
    database = root / 'person-activities.sqlite3'
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as db:
        cursor = 0
        while True:
            page = db.execute("""SELECT rowid,scene_id,camera_id,observed_at,
                json_extract(payload,'$.input_request.recorded_clip'),
                json_extract(payload,'$.input_request.tracks')
                FROM scene_descriptions WHERE rowid>? ORDER BY rowid LIMIT 512""", (cursor,)).fetchall()
            if not page:
                break
            for cursor, scene, camera, observed, raw_clip, raw_tracks in page:
                if camera not in cameras:
                    continue
                clip = json.loads(raw_clip or '{}') or {}
                start = _timestamp(clip.get('start_at') or observed)
                end = _timestamp(clip.get('end_at') or observed)
                until = evidence(scene, camera, start, end)
                if until:
                    protected[scene] = until
                folder = sha256(camera.encode()).hexdigest()[:32]
                name = clip.get('file') or ''
                if re.fullmatch(folder + r'/[a-f0-9]{32}\.mp4', name):
                    for file, kind in ((name, 'videos'), (name[:-4] + '.jpg', 'images')):
                        key = 'person-clips/' + file
                        files[key] = max(files.get(key, 0), expires(kind, start, until))
                for track in json.loads(raw_tracks or '[]') or []:
                    name = track.get('snapshot_file') or ''
                    if re.fullmatch(r'[a-f0-9]{64}/[a-f0-9]{32}\.jpg', name):
                        key = 'person-snapshots/' + name
                        files[key] = max(files.get(key, 0), expires('reid', start, until))

    deleted = sum(_remove(root, key) for key, due in files.items() if due <= now_ms)
    gallery = root / 'person-gallery.sqlite3'
    if gallery.is_file() and not gallery.is_symlink():
        with closing(sqlite3.connect(gallery.as_uri() + '?mode=rw', uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='reid_encounters'").fetchone():
                rows = db.execute('SELECT id,scene_id,camera_id,observed_at,image_file FROM reid_encounters').fetchall()
                expired = []
                for key, scene, camera, observed, file in rows:
                    if camera not in cameras or not re.fullmatch(r'[a-f0-9]{64}\.jpg', file) or file != key + '.jpg':
                        continue
                    at = int(observed * 1000)
                    until = max(protected.get(scene, 0), evidence(scene, camera, at, at))
                    if expires('reid', at, until) <= now_ms:
                        deleted += _remove(root, 'reid-snapshots/' + file)
                        expired.append((key, file))
                with db:
                    db.executemany('DELETE FROM reid_encounters WHERE id=? AND image_file=?', expired)
    return deleted


def schedule_cleanup(runtime, tenant):
    global _next_run
    if runtime.logs.name == 'tracking-runtime':
        return
    marker = runtime.logs / MARKER
    if not marker.exists():
        marker.write_text(json.dumps({'tenantId': tenant}))
    if time.monotonic() < _next_run or not _lock.acquire(blocking=False):
        return

    def run():
        global _next_run
        try:
            if json.loads(marker.read_text())['tenantId'] != tenant:
                raise ValueError('recorder tenant changed')
            policy = runtime.request(runtime.url + '/media-retention')
            deleted = cleanup(runtime.logs, tenant, policy, int(time.time() * 1000))
            _next_run = time.monotonic() + 600
            print(json.dumps({'state': 'media_cleanup', 'deleted': deleted}), flush=True)
        except Exception as error:
            _next_run = time.monotonic() + 60
            print(json.dumps({'state': 'media_cleanup_retry', 'error': type(error).__name__}), flush=True)
        finally:
            _lock.release()

    Thread(target=run, name='media-cleanup', daemon=True).start()
