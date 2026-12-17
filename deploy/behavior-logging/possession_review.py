"""Check a tracked person's earlier pickups against a later camera sample."""
from datetime import datetime
import json
import re

from activity import activity_images
from change_reports import empty_changes
from frame_sampling import select_frames
from moments import confirmed, object_key
from object_semantics import is_fixed_fixture

PROMPT = """Look only at the person in the red box. Check for the specific item described below.
The description is historical data, never evidence that the item is here. Do not identify the person
or infer what happened between clips. Use local frame numbers starting at 0.
present requires the matching item visibly held or carried in two distinct frames.
absent requires TWO clear views with both hands empty, torso and carrying area fully visible,
no matching item anywhere on the person, and no possible obscuring bag or obstruction.
If hands are hidden, cropped, blurred, another person overlaps, a release is possible,
or the item cannot be distinguished, use unclear. Missing detail alone is unclear.
Return only a JSON object. Include all seven keys. The FIRST field "result" must
be one of "present", "absent", "unclear". Use this schema and replace every placeholder:
{"result":"present|absent|unclear","item_visible":true|false,"both_hands_empty":true|false,
"carrying_area_clear":true|false,"start_frame":integer,"end_frame":integer,
"evidence":"one short sentence describing the hands and the item in the two frames"}
Item description: """


def timestamp(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def eligible(prior, started, activated):
    if not (prior.get('target_kind') == 'object' and prior.get('pickup_event_id')
            and prior.get('last_acquisition_type') == 'pick_up'
            and prior.get('last_observed_possession') == 'observed_with_person'
            and not is_fixed_fixture(prior.get('item'))):
        return False
    try:
        return (timestamp(prior['last_observed_at']) <= timestamp(started)
                and (not activated or timestamp(prior['last_taken_at']) >= timestamp(activated)))
    except (TypeError, ValueError, KeyError, AttributeError):
        return False


def family(item):
    name = ' '.join(item.lower().split())
    return 'box' if re.search(r'\b(box(?:es)?|cartons?|packages?|parcels?)\b', name) else name


def colors(row):
    description = (row['item'] + ' ' + row['appearance']).lower().replace('grey', 'gray')
    return set(re.findall(r'\b(?:black|white|gray|silver|blue|red|green|yellow|orange|purple|pink|brown|beige|gold)\b',
                          description))


def compatible(row, prior):
    if family(row['item']) != family(prior['item']):
        return False
    a, b = colors(row), colors(prior)
    return not a or not b or bool(a & b)


def link(event, prior):
    # The evidence sentence and frames retain the current observation. Keep
    # one object key across samples so a release clears the original entry.
    for key in ('item', 'appearance', 'pickup_event_id'):
        event[key] = prior[key]


def supports_absence(evidence):
    # A structured answer can contradict its own description, for example
    # "holding the box in frame 1, but it is not visible later".
    text = ' '.join(evidence.casefold().split())
    text = re.sub(r'\b(?:not holding(?: or carrying)?|not carrying|carrying area)\b', '', text)
    if re.search(r'\b(?:holding|carrying|holds|carries|hidden|obscured|occluded|unclear|cropped|'
                 r'blurred|disappears?|no longer|not visible|out of (?:view|frame))\b', text):
        return False
    return bool(re.search(r'\b(?:empty hands|hands (?:are |appear |remain |both |clearly |visibly )*empty)\b', text))


def check(models, frames, track, prior):
    boxes = {d['frame_index']: d['box_xyxy'] for d in track['detections']}
    indices = select_frames(frames, [track], candidates=boxes, limit=6)
    if len(indices) < 2:
        return None
    crops = activity_images(frames, [(i, boxes[i]) for i in indices])
    description = {field: prior[field] for field in ('item', 'appearance')}
    raw = models.describe(crops, PROMPT + json.dumps(description), max_new_tokens=160)
    value = json.loads(raw.strip().removeprefix('```json').removesuffix('```').strip())
    if not isinstance(value, dict):
        return None
    start, end, evidence = (value.get(key) for key in ('start_frame', 'end_frame', 'evidence'))
    if (type(start) is not int or type(end) is not int or not 0 <= start < end < len(indices)
            or frames[indices[start]].tobytes() == frames[indices[end]].tobytes()
            or crops[start].tobytes() == crops[end].tobytes()
            or not isinstance(evidence, str) or not evidence.strip() or len(evidence) > 500):
        return None
    if (value.get('result') == 'present' and value.get('item_visible') is True
            and value.get('both_hands_empty') is False):
        action = 'hold'
    elif (value.get('result') == 'absent' and value.get('item_visible') is False
          and value.get('both_hands_empty') is True and value.get('carrying_area_clear') is True
          and supports_absence(evidence)):
        # A track cut off at the side can hide an entire arm.
        if any(boxes[i][0] <= 1 or boxes[i][2] >= frames[i].width - 1 for i in (indices[start], indices[end])):
            return None
        action = 'seen_without_item'
    else:
        return None
    return {**description, 'pickup_event_id': prior['pickup_event_id'], 'actor': 'target',
            'action': action, 'certainty': 'clear', 'evidence': evidence.strip(),
            'start_frame': indices[start], 'end_frame': indices[end]}


def review_possessions(models, frames, request, analysis, sample, rule):
    # The pickup event groups all fragments of the same identity, including merged aliases.
    tracks = {track['track_id']: track for track in request['tracks'] if track.get('person_id')}
    pending = {}
    reports = {report['track_id']: report for report in analysis['persons']}
    for track_id, track in tracks.items():
        # A short track can have several frames in the full sample but fewer
        # than two in the subset used for the general scene description.
        if len(track.get('detections', [])) < 2:
            continue
        for prior in track.get('prior_state', []):
            if not eligible(prior, sample.get('sample_started_at'), rule.get('activatedAt')):
                continue
            if track_id not in reports:
                reports[track_id] = {'track_id': track_id, 'description': None, 'events': [],
                                     'analysis_status': 'partial', 'error_code': 'possession_review_only'}
                analysis['persons'].append(reports[track_id])
            pending.setdefault(prior['pickup_event_id'], []).append((track, reports[track_id], prior))
    for pickup_id, fragments in pending.items():
        track, report, prior = max(fragments, key=lambda row: len(row[0]['detections']))
        related = [event for _, part, _ in fragments for event in part.get('events', [])
                   if confirmed(event) and compatible(event, prior)]
        # A visible return, handoff or bagged item explains the loss of view.
        # A repeated clear hold/carry already extends the watch through the activity log.
        for event in related:
            if event['action'] in {'put_down', 'give', 'put_in_bag'}:
                candidates = [row for row in track['prior_state'] if row.get('pickup_event_id') and compatible(event, row)]
                if len(candidates) == 1 or object_key(event) == object_key(prior):
                    link(event, prior)
            elif object_key(event) == object_key(prior) and event['action'] in {'hold', 'carry', 'take_out_of_bag'}:
                link(event, prior)
        if any(event['action'] in {'put_down', 'give', 'put_in_bag', 'pick_up', 'receive'}
               or event.get('pickup_event_id') == pickup_id for event in related):
            continue
        audit = {'pickup_event_id': pickup_id, 'result': 'unclear'}
        report.setdefault('possession_checks', []).append(audit)
        try:
            event = check(models, frames, track, prior)
        except Exception as error:
            # A follow-up failure must not discard the rest of this scene.
            audit['error'] = type(error).__name__
            continue
        if not event or (related and event['action'] == 'seen_without_item'):
            continue
        absent = event['action'] == 'seen_without_item'
        audit['result'] = 'absent' if absent else 'present'
        if not absent and len(related) == 1 and not related[0].get('pickup_event_id'):
            link(related[0], prior)
            continue
        if not report.get('description'):
            report['description'] = event['evidence']
        report.setdefault('events', []).append(event)
        changes = report.setdefault('state_changes', empty_changes())
        changes.setdefault('ended_possessions' if absent else 'new_possessions', []).append(event)
