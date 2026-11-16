"""A local location overview built from the published coordinates and OSM road shapes."""

import gzip
import json
from functools import lru_cache
from math import cos, radians

from django.conf import settings

from .geometry import road_shapes


WIDTH = 1000
HEIGHT = 470


def _pixel(lng, lat, bounds):
    west, south, width, height = bounds
    return (
        round((lng - west) * WIDTH / width),
        round((south + height - lat) * HEIGHT / height),
    )


def _compact_pixels(points):
    """Drop zero-length and exactly straight middle vertices at display resolution.

    Source geography, road calculations and interactive route coordinates remain
    unchanged. No approximation or road-layer removal is involved.
    """
    compact = []
    for point in points:
        if compact and compact[-1] == point:
            continue
        while len(compact) >= 2:
            a, b = compact[-2:]
            first = (b[0] - a[0], b[1] - a[1])
            second = (point[0] - b[0], point[1] - b[1])
            if first[0] * second[1] != first[1] * second[0] or first[0] * second[0] + first[1] * second[1] < 0:
                break
            compact.pop()
        compact.append(point)
    return compact


@lru_cache(maxsize=8)
def _road_context(bounds):
    edges = set()
    for segment in road_shapes().get("segments", {}).values():
        points = [_pixel(lng, lat, bounds) for lng, lat in segment["path"]]
        for start, end in zip(points, points[1:]):
            x1, y1 = start
            x2, y2 = end
            if (
                start != end and max(x1, x2) >= 0 and min(x1, x2) <= WIDTH
                and max(y1, y2) >= 0 and min(y1, y2) <= HEIGHT
            ):
                edges.add(tuple(sorted((start, end))))
    return " ".join(f"M{x1},{y1}L{x2},{y2}" for (x1, y1), (x2, y2) in sorted(edges))


@lru_cache(maxsize=1)
def _atlas_source():
    try:
        with gzip.open(settings.BASE_DIR / "data/public_route_atlas.json.gz", "rt", encoding="utf-8") as stream:
            return json.load(stream)["layers"]
    except (OSError, ValueError, KeyError):
        return {}


@lru_cache(maxsize=8)
def _atlas_context(bounds):
    west, south, width, height = bounds
    east, north = west + width, south + height
    result = {}
    for name, ways in _atlas_source().items():
        paths = []
        for way in ways:
            lngs, lats = zip(*way)
            if min(lngs) > east or max(lngs) < west or min(lats) > north or max(lats) < south:
                continue
            coordinates = " ".join(f"{x},{y}" for x, y in _compact_pixels(_pixel(lng, lat, bounds) for lng, lat in way))
            paths.append(f"M{coordinates}Z" if name in ("water", "parks") else f"M{coordinates}")
        result[name] = " ".join(paths)
    return result


def build_public_preview(payload, *, include_atlas=False):
    points = [
        point for point in payload["points"]
        if "display_longitude" in point and "display_latitude" in point
    ]
    if not points:
        return None

    segments = payload.get("route_segments", [])
    coordinates = [(point["display_longitude"], point["display_latitude"]) for point in points]
    coordinates.extend(position for segment in segments for position in segment["path"])
    lngs, lats = zip(*coordinates)
    center_lng = (min(lngs) + max(lngs)) / 2
    center_lat = (min(lats) + max(lats)) / 2
    aspect = WIDTH / HEIGHT / max(cos(radians(center_lat)), .15)
    width = max((max(lngs) - min(lngs)) * 1.75, .032)
    height = max((max(lats) - min(lats)) * 1.85, .019, width / aspect)
    width = height * aspect
    bounds = (center_lng - width / 2, center_lat - height / 2, width, height)
    pins = []
    for point in points:
        x, y = _pixel(point["display_longitude"], point["display_latitude"], bounds)
        pins.append({
            "code": point["code"],
            "name": point["name"],
            "number": "起" if point["kind"] == "origin" else "现" if point["order_index"] is None else point["order_index"] + 1,
            "x": round(100 * x / WIDTH, 2),
            "y": round(100 * y / HEIGHT, 2),
        })
    groups = []
    for pin in pins:
        group = next((cluster for cluster in groups if any(
            abs(pin["x"] - neighbor["x"]) < 10 and abs(pin["y"] - neighbor["y"]) < 12
            for neighbor in cluster
        )), None)
        if group is None:
            groups.append([pin])
        else:
            group.append(pin)
    for group in groups:
        group.sort(key=lambda pin: pin["x"])
        for index, pin in enumerate(group):
            offset = round((index - (len(group) - 1) / 2) * 46)
            pin["offset"] = offset
            pin["leader"] = abs(offset)
    layers = _atlas_context(bounds) if include_atlas else {}
    roads = layers.get("roads") or _road_context(bounds)
    route_paths = [
        {
            "points": " ".join(f"{x},{y}" for x, y in (_pixel(lng, lat, bounds) for lng, lat in segment["path"])),
            "returning": segment["returning"],
        }
        for segment in segments
    ]
    return {"pins": pins, "roads": roads, "layers": layers, "route_paths": route_paths}
