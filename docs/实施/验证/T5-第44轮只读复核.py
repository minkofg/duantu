"""Offline observations of round 44; reads JSON and pure adapters, never opens a DB."""

import json
import sys
from pathlib import Path

IMPLEMENTATION = Path(r"D:\ai\deepseek\毕业设计")
CANONICAL = Path(r"D:\ai\gpt-code\毕业设计")
sys.path.insert(0, str(IMPLEMENTATION))
from experiments import realdata as rd

resources = json.loads(
    (CANONICAL / "docs/实施/T6-准备阶段/真实景点资料-20261030-审查修订候选.json")
    .read_text(encoding="utf-8-sig")
)
nodes = {node["code"]: node for node in resources["nodes"]}
snapshot = json.loads(
    (IMPLEMENTATION / "docs/实施/证据/T6-真实资料准备/dryrun-2026-10-30-review/编译快照.json")
    .read_text(encoding="utf-8-sig")
)
summer = rd.resolve_window(nodes["CS-REAL-19"], on_date="2026-07-15")
outside_event = rd.resolve_window(nodes["CS-REAL-01"], on_date="2026-12-15")
search = rd.search_input_from_snapshot(
    snapshot, interest_tags=["历史"], must_visit=["CS-REAL-09"]
)
records = rd.catalog_records(snapshot)
museum = next(row for row in records["places"] if row["code"] == "CS-REAL-04")

observations = {
    "kind": "offline-readonly-adapter-observations",
    "database_opened": False,
    "network_or_model_called": False,
    "input_version": resources["version"],
    "compiled_version": snapshot["dataset"]["key"],
    "summer_cutoff": {
        "code": "CS-REAL-19", "date": "2026-07-15",
        "expected_from_display_sod": 61200,
        "actual_sod": summer["last_entry_sod"],
        "opening_windows": summer["windows"],
    },
    "out_of_event_period": {
        "code": "CS-REAL-01", "date": "2026-12-15",
        "input_status": nodes["CS-REAL-01"]["window"]["status"],
        "input_review_note": nodes["CS-REAL-01"]["window"].get("review_note"),
        "resolved_status": outside_event["status"],
        "resolved_windows": outside_event["windows"],
    },
    "reservation_confirmation": {
        "explicit_user_confirmation_supplied": False,
        "actual_reservation_ids": search["reservation_ids"],
    },
    "must_visit": {
        "requested": ["CS-REAL-09"],
        "actual": search["must_visit_ids"],
        "adapter_conflicts": search["adapter_conflicts"],
        "node_blocks": search["node_blocks"],
    },
    "interest": {
        "requested": search["interest_tags"],
        "nodes_with_nonempty_tags": sum(bool(node["tags"]) for node in search["nodes"]),
    },
    "catalog_provenance": {
        "sample": "CS-REAL-04",
        "version_keys": list(museum["version"]),
        "provenance_keys": list(museum["provenance"]),
        "closure_rules_present": "closure_rules" in museum["version"],
        "last_entry_sod_present": "last_entry_sod" in museum["version"],
        "ticket_type_scope_preserved": (
            "ticket_type_scope" in museum["version"]
            or "ticket_type_scope" in museum["provenance"]
        ),
    },
    "planning_counts": {
        "attraction_candidates": len(search["candidate_ids"]),
        "nodes": len(search["nodes"]),
        "directed_legs": len(search["legs"]),
    },
}
print(json.dumps(observations, ensure_ascii=False, indent=2))
