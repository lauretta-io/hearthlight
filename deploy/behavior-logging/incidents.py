"""Validated safety incidents: possible medical distress and property damage.

These are observable patterns for operator review, never a diagnosis or a finding
of intent. Only closed incident types with frame evidence on the actor's own track
are kept; free-form model text is never converted into an incident.
"""

from uuid import NAMESPACE_URL, uuid5

MEDICAL = {"fall", "lying_on_floor", "convulsive_movement"}
PROPERTY_DAMAGE = {"strike_object", "kick_object", "throw_object", "object_damaged"}
INCIDENT_TYPES = MEDICAL | PROPERTY_DAMAGE
# Motion patterns cannot be confirmed from one frame; a body on the floor or a
# broken object can.
TEMPORAL = {"fall", "convulsive_movement", "strike_object", "kick_object", "throw_object"}
MAX_INCIDENTS = 4


def category(incident_type):
    return "medical" if incident_type in MEDICAL else "property_damage"


def parse_incidents(value, track_id, catalog, frames):
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_INCIDENTS:
        raise ValueError("invalid_incidents")
    indices = {d["frame_index"] for d in catalog[track_id]["detections"]}
    result = []
    for incident in value:
        if not isinstance(incident, dict):
            raise ValueError("invalid_incident")
        kind = incident.get("incident_type")
        if kind not in INCIDENT_TYPES:
            raise ValueError("invalid_incident_type")
        certainty = incident.get("certainty")
        if certainty not in {"clear", "unclear"}:
            raise ValueError("invalid_incident_certainty")
        actor_id = incident.get("actor_track_id")
        if isinstance(actor_id, str) and actor_id.isdecimal():
            actor_id = int(actor_id)
        if actor_id is not None and actor_id != track_id:
            raise ValueError("incident_actor_track_mismatch")
        actor = "unclear" if actor_id is None or incident.get("actor") == "unclear" else "target"
        required = ("evidence", "item", "appearance") if kind in PROPERTY_DAMAGE else ("evidence",)
        for name in required:
            if not isinstance(incident.get(name), str) or not incident[name].strip() or len(incident[name]) > 500:
                raise ValueError("invalid_incident_description")
        start, end = incident.get("start_frame"), incident.get("end_frame")
        if type(start) is not int or type(end) is not int or not 0 <= start <= end < len(frames):
            raise ValueError("invalid_incident_frames")
        if start not in indices or end not in indices:
            raise ValueError("incident_outside_person_track")
        if certainty == "clear" and kind in TEMPORAL and (
                start == end or frames[start].tobytes() == frames[end].tobytes()):
            raise ValueError("incident_motion_requires_distinct_evidence")
        row = {"incident_type": kind, "category": category(kind), "actor": actor, "certainty": certainty,
               "evidence": incident["evidence"].strip(), "start_frame": start, "end_frame": end}
        if kind in PROPERTY_DAMAGE:
            row.update(item=incident["item"].strip(), appearance=incident["appearance"].strip())
        result.append(row)
    return sorted(result, key=lambda row: (row["end_frame"], row["start_frame"]))


def record_rows(sample, track, behavior_id, moment, incidents):
    """Delos-importable rows. Person IDs come from the trusted track, never the model."""
    person_id = track["person_id"]
    rows = []
    for index, incident in enumerate(incidents or []):
        rows.append({**incident,
                     "incident_id": uuid5(NAMESPACE_URL, f"incident:{sample['sample_id']}:{track['track_id']}:{index}").hex,
                     "person_id": person_id, "track_id": track["track_id"], "camera_id": sample["camera_id"],
                     "scene_id": sample["sample_id"], "behavior_id": behavior_id, "sampled_at": sample["sampled_at"],
                     "sample_started_at": sample.get("sample_started_at"), "sample_fps": sample.get("sample_fps"),
                     "activity_model": sample.get("activity_model"),
                     "activity_model_revision": sample.get("activity_model_revision"),
                     "attributed_person_id": person_id if incident["actor"] == "target" and incident["certainty"] == "clear" else None,
                     "moment": moment})
    return rows
