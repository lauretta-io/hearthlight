"""Validate model-labelled contact with configured displays; presence is not contact."""
from zone_geometry import box_overlaps_zone


def annotate_contact(rows, raw, request, track):
    area_id=raw.get('interaction_area_id')
    role=raw.get('interaction_target_role')
    if area_id is None and role is None:
        return rows
    area=next((zone for zone in request.get('zones',[]) if zone.get('id')==area_id and zone.get('itemHoldingArea')),None)
    if not area or role not in {'displayed_item','item_holding_area'}:
        raise ValueError('invalid_interaction_area_reference')
    width,height=request['frame_size']['width'],request['frame_size']['height']
    detections={d['frame_index']:d['box_xyxy'] for d in track['detections']}
    for row in rows:
        if row['target_kind']!='object':raise ValueError('display_contact_requires_object_target')
        for index in [row['start_frame'],row['end_frame']]:
            x1,y1,x2,y2=detections[index]
            if not box_overlaps_zone(area, x1/width, y1/height, x2/width, y2/height):
                raise ValueError('contact_track_outside_declared_area')
        row.update(interaction_area_id=area_id,interaction_target_role=role)
    return rows
