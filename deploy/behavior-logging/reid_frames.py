"""Pick representative views for one appearance embedding per track."""
from collections import defaultdict
from dataclasses import dataclass

import numpy as np
from PIL import Image

from tracking import overlap


@dataclass(frozen=True)
class MatchViews:
    frames: tuple
    quality: float

    def embed(self, model, images):
        if len(self.frames) < 2 or self.quality < .3:
            return None
        return model.embed([images[i].crop(box) for i, box in self.frames])

    def record(self, track):
        track['matching_frames'] = [index for index, _ in self.frames]
        track['matching_quality'] = round(self.quality, 4)


def boxes_by_frame(tracks):
    boxes = defaultdict(list)
    for index, track in enumerate(tracks):
        for frame, box in track:
            boxes[frame].append((index, box))
    return boxes


def _detail(crop):
    # Compare fine detail at a common scale. Ignore boundary pixels and
    # cap the benefit of high-frequency patterns and compression artifacts.
    gray = np.asarray(crop.convert('L').resize((48, 96), Image.Resampling.BILINEAR), dtype=np.float32)
    laplacian = (4 * gray[1:-1, 1:-1] - gray[2:, 1:-1] - gray[:-2, 1:-1]
                 - gray[1:-1, 2:] - gray[1:-1, :-2])
    return min(1., float(np.mean(np.minimum(np.abs(laplacian), 50))) / 20)


def select_views(images, track, other_boxes):
    """Prefer complete, sharp, unoccluded crops and keep short edge-only tracks usable."""
    ranked = []
    for frame, box in track:
        image = images[frame]
        x, y, right, bottom = box
        w, h = right - x, bottom - y
        if w < 24 or h < 48:
            continue
        covered = max((max(0, min(right, c) - max(x, a)) * max(0, min(bottom, d) - max(y, b))
                       for a, b, c, d in other_boxes.get(frame, ())), default=0) / (w * h)
        if covered >= .5:
            continue
        size = min(1., w / 64) * min(1., h / 128)
        edge = .72 if x <= 3 or right >= image.width - 3 else 1.
        if y <= 3 or bottom >= image.height - 3:
            edge *= .65
        detail = _detail(image.crop(box))
        score = size * edge * (1 - covered) * (.65 + .35 * detail)
        ranked.append((score, frame, box, edge == 1 and covered < .15))
    ranked.sort(key=lambda row: (-row[0], row[1]))
    if len(ranked) < 2:
        return MatchViews((), 0.)
    # If there are two good unobstructed views, prefer those. In a doorway
    # or edge-only clip, retain the best available partial views at lower quality.
    best = ranked[0][0]
    pool = [row for row in ranked if row[3] and row[0] >= .75 * best]
    if len(pool) < 2:
        pool = [row for i, row in enumerate(ranked) if i < 2 or row[0] >= .45 * best]
    # Take one view per interval, so a single pose does not fill the batch.
    pool.sort(key=lambda row: row[1])
    count = min(6, len(pool))
    selected = []
    for i in range(count):
        window = pool[i * len(pool) // count:(i + 1) * len(pool) // count]
        selected.append(max(window, key=lambda row: row[0]))
    selected.sort(key=lambda row: -row[0])
    return MatchViews(tuple((i, box) for _, i, box, _ in selected),
                      sum(row[0] for row in selected) / count)


def track_views(images, tracks):
    boxes = boxes_by_frame(tracks)
    return [select_views(images, track, {frame: [box for j, box in boxes[frame] if j != i]
                                        for frame, _ in track}) for i, track in enumerate(tracks)]


def new_track_fragments(tracks, embeddings, decisions, fps):
    """Avoid two new IDs after a short detection gap without joining the tracks."""
    if not tracks or not fps or fps <= 0:
        return {}
    fresh = [i for i, (_, _, create) in decisions.items()
             if create and len(tracks[i]) >= 2 and tracks[i][0][1] is not None and tracks[i][-1][1] is not None]
    proposals = {}
    for i in fresh:
        start, box = tracks[i][0]
        candidates = []
        for j in fresh:
            end, previous = tracks[j][-1]
            missing = start - end - 1
            if (0 <= missing <= min(2, fps) and overlap(previous, box) >= .7
                    and float(embeddings[j] @ embeddings[i]) >= .90):
                candidates.append(j)
        if len(candidates) != 1:
            continue
        j = candidates[0]
        end, previous = tracks[j][-1]
        # Reject competing occupants anywhere in the gap, including both
        # endpoints. A track lacking an embedding can still be a competitor.
        if any(end <= f <= start and other is not None and max(overlap(other, box), overlap(other, previous)) > .3
               for k, track in enumerate(tracks) if k not in (i, j) for f, other in track):
            continue
        if j < i:
            proposals[i] = j
    # Do not chain uncertain links or pick one of two possible continuations.
    return {i: j for i, j in proposals.items()
            if j not in proposals and list(proposals.values()).count(j) == 1}
