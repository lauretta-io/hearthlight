"""Geometry shared by recorder zone observations and contact validation."""


def point_in_zone(zone, x, y):
    left, top, right, bottom = zone['region']
    if not left <= x <= right or not top <= y <= bottom:
        return False
    polygon = zone.get('polygon')
    if not polygon:
        return True
    inside = False
    for (ax, ay), (bx, by) in zip(polygon, polygon[1:] + polygon[:1]):
        if (abs((bx-ax)*(y-ay) - (by-ay)*(x-ax)) < 1e-9
                and min(ax, bx)-1e-9 <= x <= max(ax, bx)+1e-9
                and min(ay, by)-1e-9 <= y <= max(ay, by)+1e-9):
            return True
        if (ay > y) != (by > y) and x < ax + (bx-ax)*(y-ay)/(by-ay):
            inside = not inside
    return inside


def box_overlaps_zone(zone, left, top, right, bottom):
    l, t, r, b = zone['region']
    if right < l or left > r or bottom < t or top > b:
        return False
    polygon = zone.get('polygon')
    if not polygon:
        return True
    if any(point_in_zone(zone, x, y) for x in (left, right) for y in (top, bottom)):
        return True
    if any(left <= x <= right and top <= y <= bottom for x, y in polygon):
        return True
    for (ax, ay), (bx, by) in zip(polygon, polygon[1:] + polygon[:1]):
        if ax != bx and any(
            min(ax, bx) <= x <= max(ax, bx) and top <= ay + (by-ay)*(x-ax)/(bx-ax) <= bottom
            for x in (left, right)
        ):
            return True
        if ay != by and any(
            min(ay, by) <= y <= max(ay, by) and left <= ax + (bx-ax)*(y-ay)/(by-ay) <= right
            for y in (top, bottom)
        ):
            return True
    return False
