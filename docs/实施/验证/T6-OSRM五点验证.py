"""Validate five locally extracted OSM sites against the local OSRM service.

Boundary centroids are feasibility inputs, not verified parking/vehicle entrances.
Uses the standard library only; never writes the application database.
"""
from __future__ import annotations

import csv
import json
import math
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(r"D:\ai\gpt-code\毕业设计")
OUT = Path(sys.argv[1])
BASE_URL = "http://127.0.0.1:5001"
SITE_IDS = {
    "486708169": "CS-REAL-01", "273714591": "CS-REAL-02",
    "481120086": "CS-REAL-03", "269856520": "CS-REAL-04",
    "656179368": "CS-REAL-05",
}


def centroid(vertices):
    coords = [(float(p[1]), float(p[2])) for p in vertices]
    if coords[-1] == coords[0]:
        coords.pop()
    origin_x, origin_y = coords[0]
    points = [(x-origin_x, y-origin_y) for x, y in coords]
    area2 = cx = cy = 0.0
    for (x, y), (nx, ny) in zip(points, points[1:]+points[:1]):
        cross = x*ny-nx*y
        area2 += cross
        cx += (x+nx)*cross
        cy += (y+ny)*cross
    if abs(area2) < 1e-16:
        raise ValueError("Selected site boundary has zero area")
    return [origin_x+cx/(3*area2), origin_y+cy/(3*area2)]


def request(path):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(BASE_URL+path, timeout=30) as response:
        result = json.load(response)
    if result.get("code") != "Ok":
        raise RuntimeError(str(result))
    return result


def write_json(name, value):
    (OUT/name).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf8")


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    sites = []
    for line in (ROOT/"data/osm/hunan-20261028/五场馆边界.tsv").read_text(encoding="utf-8-sig").splitlines():
        kind, way_id, name, geometry = line.split("\t")
        vertices = [p.split(",") for p in geometry.split(";")]
        position = centroid(vertices)
        sites.append({
            "code": SITE_IDS[way_id], "name": name, "osm_type": "way", "osm_id": way_id,
            "osm_url": "https://www.openstreetmap.org/way/"+way_id,
            "source_file": "hunan-261028.osm.pbf", "crs": "WGS84",
            "boundary_node_ids": [p[0] for p in vertices],
            "boundary_vertices": [[float(p[1]), float(p[2])] for p in vertices],
            "position": position, "point_role": "derived_boundary_centroid_for_feasibility",
            "entrance_verified": False, "planning_allowed": False,
        })
    sites.sort(key=lambda s:s["code"])
    if len(sites) != 5 or len({s["code"] for s in sites}) != 5:
        raise ValueError("Five distinct selected sites required")
    nearest = {}
    for site in sites:
        lon, lat = site["position"]
        raw = request(f"/nearest/v1/driving/{lon:.7f},{lat:.7f}?number=1")
        nearest[site["code"]] = raw
        wp = raw["waypoints"][0]
        site["nearest_driving_road"] = {"position":wp["location"], "distance_m":wp["distance"], "name":wp["name"]}
    coordinates = ";".join(f"{s['position'][0]:.7f},{s['position'][1]:.7f}" for s in sites)
    # No fallback_speed: unreachable road pairs stay unknown rather than using straight lines.
    table = request("/table/v1/driving/"+coordinates+"?annotations=duration,distance")
    distances, durations = table["distances"], table["durations"]
    assert len(distances) == len(durations) == 5
    assert all(len(row) == 5 for row in distances+durations)
    rows = []
    for i, source in enumerate(sites):
        source["matrix_source_road_position"] = table["sources"][i]["location"]
        source["matrix_destination_road_position"] = table["destinations"][i]["location"]
        for j, dest in enumerate(sites):
            if i == j:
                continue
            d, t = distances[i][j], durations[i][j]
            known = (isinstance(d, (int,float)) and isinstance(t,(int,float))
                     and math.isfinite(d) and math.isfinite(t) and d>0 and t>0)
            rows.append({"from":source["code"], "to":dest["code"], "distance_m":d,
                         "duration_s":t, "road_pair_known":known,
                         "source":"OSM / local OSRM v26.10.0", "live_traffic":False,
                         "entrance_verified":False})
    route_checks = []
    for i, j in ((0,1),(2,3)):
        pair = ";".join(f"{sites[k]['position'][0]:.7f},{sites[k]['position'][1]:.7f}" for k in (i,j))
        raw = request("/route/v1/driving/"+pair+"?overview=false&steps=false")
        route = raw["routes"][0]
        route_checks.append({"from":sites[i]["code"], "to":sites[j]["code"],
                             "distance_m":route["distance"], "duration_s":route["duration"],
                             "table_agrees":abs(route["distance"]-distances[i][j])<=1.0
                             and abs(route["duration"]-durations[i][j])<=1.0})
    passed = all(r["road_pair_known"] for r in rows) and all(r["table_agrees"] for r in route_checks)
    summary = {
        "routing_feasibility_passed":passed,
        "checked_at_utc":datetime.now(timezone.utc).isoformat(),
        "engine":"OSRM v26.10.0 / MLD / official car profile",
        "source":"Geofabrik hunan-261028.osm.pbf",
        "attribution":"© OpenStreetMap contributors; ODbL-1.0",
        "license_url":"https://www.openstreetmap.org/copyright",
        "site_count":5, "directed_nonself_pairs":20,
        "known_road_pairs":sum(r["road_pair_known"] for r in rows),
        "unknown_road_pairs":sum(not r["road_pair_known"] for r in rows),
        "source_points":"Derived site-boundary centroids; retain actual snapped road positions",
        "maximum_nearest_snap_m":max(s["nearest_driving_road"]["distance_m"] for s in sites),
        "route_cross_checks":route_checks,
        "live_traffic":False, "fallback_speed_used":False,
        "parking_and_vehicle_entrances_verified":False,
        "business_catalog_changed":False, "formal_research_ready":False,
        "note":"Only local road coverage/computation validated. These are not certified driving entrances or formal experiment results.",
    }
    write_json("五场馆样点.json",sites)
    write_json("Nearest原始结果.json",nearest)
    write_json("Table原始结果.json",table)
    write_json("五点验证结果.json",summary)
    with (OUT/"五点有向交通.csv").open("w",encoding="utf8",newline="") as handle:
        writer=csv.DictWriter(handle,fieldnames=list(rows[0]))
        writer.writeheader(); writer.writerows(rows)
    print(json.dumps(summary,ensure_ascii=False,indent=2))
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
