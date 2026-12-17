"""Choose chronological evidence frames without renumbering the source clip."""

import numpy as np

from zone_geometry import box_overlaps_zone, point_in_zone


def package_frames(models, frames, detections):
    """Independently compare close views of the hands with common alternatives."""
    import torch
    images = []
    for detection in detections:
        x1, y1, x2, y2 = detection['box_xyxy']
        pad = (x2 - x1) * .15
        images.append(frames[detection['frame_index']].crop((x1-pad, y1, x2+pad, y1+(y2-y1)*.86)))
    labels = ['a person carrying a cardboard box', 'a person holding a package in their hands',
              'a person with empty hands', 'a person holding a phone',
              'a person walking through a door', 'a person carrying a bag']
    batch = models.siglip_processor(text=labels, images=images, padding='max_length', return_tensors='pt')
    batch = {k: v.to(models.device, dtype=models.dtype) if v.is_floating_point() else v.to(models.device)
             for k, v in batch.items()}
    with torch.inference_mode():
        scores = models.siglip(**batch).logits_per_image.float().cpu().tolist()
    return [i for i, row in enumerate(scores) if max(row[:2]) > max(-2, max(row[2:]) + .5)]


def sample_packages(models, frames, tracks):
    """Use package scores only to choose views, never as evidence of removal."""
    # Limit total work in crowded scenes and prefer sustained tracks. Two
    # observations already fit in the scene without any extra classifier work.
    remaining = 64
    for track in sorted(tracks, key=lambda t: len(t['detections']), reverse=True):
        detections = track['detections']
        if len(detections) <= 2 or not remaining:
            break
        if len(detections) > remaining:
            detections = [detections[round(i*(len(detections)-1)/max(remaining-1, 1))]
                          for i in range(remaining)]
        remaining -= len(detections)
        hints = []
        for start in range(0, len(detections), 8):
            batch = detections[start:start+8]
            hits = package_frames(models, frames, batch)
            hints.extend(batch[i]['frame_index'] for i in hits)
        if hints:
            track['package_frame_indices'] = hints


def _zones(frame, box, zones):
    x1, y1, x2, y2 = box
    w, h = frame.size
    return tuple(
        box_overlaps_zone(zone, x1/w, y1/h, x2/w, y2/h) if zone.get('itemHoldingArea')
        else point_in_zone(zone, (x1+x2)/(2*w), y2/h)
        for zone in zones
    )


def _torso(frame, box):
    # Follow the person, including room on either side for outstretched hands.
    left, top, right, bottom = box
    w, h = right-left, bottom-top
    region = (max(0, left-w/4), max(0, top+h*.15),
              min(frame.width, right+w/4), min(frame.height, top+h*.85))
    return np.asarray(frame.resize((32, 24), box=region).convert('RGB'), dtype=np.int16)


def _changes(frames, boxes, zones):
    previous = None
    for i, box in sorted(boxes.items()):
        patch = _torso(frames[i], box)
        membership = _zones(frames[i], box, zones)
        if previous is not None and i == previous+1:
            # Discount exposure changes. A small object may change only a few pixels.
            delta = patch-last_patch
            change = np.abs(delta-np.median(delta, axis=(0, 1))).mean(axis=2).ravel()
            tail = len(change)//8
            motion = np.partition(change, -tail)[-tail:].mean()
            crossed = membership != last_membership
            if crossed or motion >= 20:
                yield (crossed, motion, previous, i)
        previous, last_patch, last_membership = i, patch, membership


def select_frames(frames, tracks, zones=(), *, candidates=None, limit=8):
    """Keep endpoints, short appearances and before/after views, then fill time gaps."""
    available = sorted(set(candidates)) if candidates is not None else list(range(len(frames)))
    if len(available) <= limit:
        return available
    if limit < 2:
        return available[:max(0, limit)]
    uniform = [available[round(i*(len(available)-1)/(limit-1))] for i in range(limit)]
    selected = {available[0], available[-1]}
    eligible = set(available)
    spans, changes, clear, packages = [], [], set(), []
    for track in tracks:
        boxes = {d['frame_index']: d['box_xyxy'] for d in track['detections']
                 if d['frame_index'] in eligible}
        if len(boxes) < 2:
            continue
        spans.append(set(boxes))
        hits = sorted(set(track.get('package_frame_indices', ())).intersection(boxes))
        if hits:
            packages.append((hits[0], hits[-1]))
        clear.update(track.get('matching_frames', ()))
        changes.extend(_changes(frames, boxes, zones))

    # model_input needs two observations per person. Cover short tracks first,
    # reusing frames when several people are visible at once.
    if not packages and not changes and all(len(span.intersection(uniform)) >= 2 for span in spans):
        return uniform
    for span in sorted(spans, key=len):
        needed = 2-len(span & selected)
        if needed <= 0 or len(selected)+needed > limit:
            continue
        if not span.intersection(selected):
            selected.add(min(span))
        selected.add(max(span) if max(span) not in selected else min(span))

    # Prioritize early and late views suggested by the independent classifier.
    # Unconfirmed hints are excluded from the model prompt by model_input.
    for pair in packages:
        if len(selected.union(pair)) <= limit-2:
            selected.update(pair)
    # Keep two slots for temporal context. Avoid adjacent pairs for the same motion.
    centers = []
    separation = (available[-1]-available[0])/5
    for _, _, a, b in sorted(changes, key=lambda c: (c[0], c[1]), reverse=True):
        if len(selected | {a, b}) > limit-2 or any(abs(b-c) < separation for c in centers):
            continue
        selected.update((a, b))
        centers.append(b)
    while len(selected) < limit:
        selected.add(max(eligible-selected, key=lambda i: (
            min(abs(i-j) for j in selected), i in clear, -i)))

    # Dense scenes may contain more tracks than fit. Never lower total coverage.
    def coverage(indices):
        return sum(len(span.intersection(indices)) >= 2 for span in spans)
    return sorted(selected) if coverage(selected) >= coverage(uniform) else uniform
