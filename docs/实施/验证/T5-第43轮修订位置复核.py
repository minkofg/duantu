"""Recheck road estimates after correcting four bus-stop identities; no DB/code writes."""
import csv
import json
import sys
from pathlib import Path

ROOT=Path(r"D:\ai\gpt-code\毕业设计")
sys.path.insert(0,r"D:\ai\deepseek\毕业设计")
from experiments import realdata as rd

resource_path=ROOT/"docs/实施/T6-准备阶段/真实景点资料-20261030-位置修订候选.json"
resources=json.loads(resource_path.read_text(encoding="utf-8-sig"))
nodes=[n for n in resources["nodes"] if rd.position_ready(n)]
client=rd.OsrmClient()
anchors,failures=rd.road_anchors(nodes,client=client)
matrix=rd.build_matrix(nodes,anchors,client=client,generated_on="2026-10-30")
out=Path(sys.argv[1]);out.mkdir(parents=True,exist_ok=True)
report={
    "kind":"source-identity-corrected position feasibility only",
    "input_version":resources["version"],"input_file":str(resource_path),
    "nodes_in_resource":len(resources["nodes"]),"nodes_with_position":len(nodes),
    "target_full_pairs":len(resources["nodes"])*(len(resources["nodes"])-1),
    "position_subset_expected_pairs":len(nodes)*(len(nodes)-1),
    "known_pairs":len(matrix["pairs"]),"unknown_pairs":matrix["unknown_pairs"],
    "anchor_failures":failures,"anchors":anchors,
    "pairs":matrix["pairs"],"compiled_or_imported":False,
    "note":"Four proposed bus stops were replaced by local OSM site geometry or cached Wikidata entity positions."
           " The source helper still hardcodes RESOURCE_VERSION in compile_snapshot; no compiled import artifact is accepted here.",
}
(out/"修订位置交通复核.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf8")
with (out/"修订位置有向交通.csv").open("w",encoding="utf8",newline="") as h:
    writer=csv.DictWriter(h,fieldnames=list(matrix["pairs"][0]))
    writer.writeheader();writer.writerows(matrix["pairs"])
print(json.dumps({k:v for k,v in report.items() if k not in ("pairs","anchors")},ensure_ascii=False,indent=2))
if failures or matrix["unknown_pairs"]: raise SystemExit(1)
