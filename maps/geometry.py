"""Display the road shapes for the exact driving legs used in a saved plan."""

from functools import lru_cache
import gzip
import json

from django.conf import settings

from catalog.models import TransportLeg


@lru_cache(maxsize=1)
def road_shapes():
    try:
        with gzip.open(settings.BASE_DIR / 'data/route_geometry.json.gz', 'rt', encoding='utf-8') as stream:
            return json.load(stream)
    except (OSError, ValueError, EOFError):
        return {}


def add_plan_paths(payload, plan):
    drives = [item for item in (plan.result_snapshot or {}).get('segments', []) if item['kind'] == 'drive']
    if not drives:
        return

    payload['drive_leg_count'] = len(drives)
    source = road_shapes()
    dataset = plan.condition_version.origin.dataset
    if not dataset or source.get('dataset') != dataset.key:
        return

    edges = [f"{item['from_node_id']}->{item['to_node_id']}" for item in drives]
    leg_ids = plan.used_legs or {}
    versions = TransportLeg.objects.select_related('from_place', 'to_place').in_bulk(
        leg_ids[edge] for edge in edges if edge in leg_ids
    )
    paths = []
    for index, (edge, drive) in enumerate(zip(edges, drives)):
        leg = versions.get(leg_ids.get(edge))
        shape = source['segments'].get(edge)
        if not leg or not shape:
            continue
        if (leg.seconds, leg.distance_m, leg.source_name, str(leg.source_date)) != (
            shape['seconds'], shape['distance_m'], shape['source_name'], shape['source_date']
        ):
            continue
        if drive['end_sod'] - drive['start_sod'] != leg.seconds:
            continue
        paths.append({
            'from': leg.from_place.code,
            'to': leg.to_place.code,
            'seconds': leg.seconds,
            'distance_m': leg.distance_m,
            'path': shape['path'],
            'returning': index == len(drives) - 1 and leg.to_place_id == (
                getattr(getattr(plan, 'trip', None), 'day_destination_id', None) or plan.condition_version.origin_id
            ),
        })

    if paths:
        payload['route_segments'] = paths
        payload['route_display'] = 'road_geometry' if len(paths) == len(drives) else 'partial_road_geometry'
        payload['route_note'] = '驾车路段按静态道路资料估算。'
