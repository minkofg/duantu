"""Build display paths from the existing local OSRM matrix and its road anchors."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import gzip
import json
import math
import sys
from pathlib import Path
from urllib.request import ProxyHandler, build_opener


if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from maps.coordinates import map_coordinates


def build_segment(row):
    key = f"{row['from']}->{row['to']}"
    coords = ';'.join(f"{anchor['lon']:.8f},{anchor['lat']:.8f}"
                      for anchor in (row['from_anchor'], row['to_anchor']))
    endpoint = f'http://127.0.0.1:5001/route/v1/driving/{coords}'
    opener = build_opener(ProxyHandler({}))
    with opener.open(endpoint + '?overview=simplified&geometries=geojson&steps=false', timeout=10) as response:
        data = json.load(response)
    if data.get('code') != 'Ok' or not data.get('routes'):
        return key, None
    route = data['routes'][0]
    if math.ceil(route['duration']) != row['seconds_int'] or math.ceil(route['distance']) != row['distance_m_int']:
        return key, None
    points = route['geometry']['coordinates']
    if len(points) < 2:
        return key, None
    return key, {
        'seconds': row['seconds_int'],
        'distance_m': row['distance_m_int'],
        'source_name': row['source'],
        'source_date': row['source_date'],
        'path': [map_coordinates(lng, lat) for lng, lat in points],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('matrix', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    matrix = json.loads(args.matrix.read_text(encoding='utf-8-sig'))
    with ThreadPoolExecutor(max_workers=6) as executor:
        results = dict(executor.map(build_segment, matrix['pairs']))
    segments = {key: value for key, value in results.items() if value}
    print(f"Verified {len(segments)}/{len(results)} road paths against the saved matrix")
    if len(segments) != len(results):
        print('Unmatched:', ', '.join(key for key, value in results.items() if value is None))
    payload = {
        'dataset': matrix['candidate_version'],
        'crs': 'GCJ-02',
        'source': 'OpenStreetMap / Geofabrik hunan-261028.osm.pbf / local OSRM v26.10.0',
        'license': 'ODbL-1.0, © OpenStreetMap contributors',
        'segments': segments,
    }
    with gzip.open(args.output, 'wt', encoding='utf-8') as stream:
        json.dump(payload, stream, ensure_ascii=False, separators=(',', ':'))


if __name__ == '__main__':
    main()
