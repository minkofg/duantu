from __future__ import annotations
import copy, json
from pathlib import Path

DOCS = Path(r"D:\\ai\\gpt-code\\毕业设计\\docs\\实施\\T6-准备阶段")
SOURCE = DOCS / "真实景点资料-20261031.7-review.json"
STAGE = Path(r"D:\\ai\\deepseek\\毕业设计\\experiments\\artifacts\\codex_v7_1_staging")
OUTPUT = STAGE / "真实景点资料-20261031.7.1-review.json"
OFFICIAL = "https://whhlyt.hunan.gov.cn/whhlyt/news/sxxw/202609/t20260923_34070836.html"
RECENT = "https://you.ctrip.com/sight/changsha148/8991.html"
WIKIDATA = "https://www.wikidata.org/wiki/Q15909796"
COMMONS = "https://commons.wikimedia.org/wiki/Category:Hunan_Martyrs_Park"

data = json.loads(SOURCE.read_text(encoding="utf-8"))
assert data["version"] == "REAL-DS-CS/2026-10-31.7-review"
by_code = {node["code"]: node for node in data["nodes"]}
assert "CS-REAL-32" not in by_code
assert "CS-REAL-04" in by_code and "CS-REAL-31" in by_code
museum = by_code["CS-REAL-31"]
original_duplicate = {
    "same_name": museum["name"] == by_code["CS-REAL-04"]["name"],
    "same_alias": museum.get("alias") == by_code["CS-REAL-04"].get("alias"),
    "same_osm_object": museum["position"].get("source_object") == by_code["CS-REAL-04"]["position"].get("source_object"),
    "same_osm_url": museum["position"].get("source_url") == by_code["CS-REAL-04"]["position"].get("source_url"),
}
assert all(original_duplicate.values()), original_duplicate
museum["duplicate_identity"] = {
    "status": "duplicate",
    "duplicate_of": "CS-REAL-04",
    "reviewed_on": "2026-10-31",
    "review_basis": "与CS-REAL-04名称、alias、OSM way/269856520及场馆身份相同；坐标参考差异不构成新场馆。普通成人基本陈列与常态开放时间同源。",
    "evidence": original_duplicate | {"source_object": museum["position"]["source_object"], "source_url": museum["position"]["source_url"]},
    "count_as_distinct_venue": False,
    "enable": False,
}
museum["review_status"] = "duplicate_identity_not_enabled"
museum["self_drive_eligibility"] = {
    "status": "excluded",
    "reason": "重复身份记录CS-REAL-31指向CS-REAL-04；保留本ID审查足迹，不进入规划/矩阵，避免同一场馆重复排程。",
}
notice = "身份复核：与CS-REAL-04为同一湖南博物院/湖南省博物馆（OSM way/269856520）；保留本ID与原审查资料，不计独立成员、不启用。"
museum["conflicts"] = list(museum.get("conflicts") or [])
if notice not in museum["conflicts"]:
    museum["conflicts"].append(notice)

art = by_code["CS-REAL-26"]
taxonomy = copy.deepcopy(art["tag_classification"])
taxonomy["tags"] = ["红色文化", "自然", "休闲"]
taxonomy["status"] = "researcher_classification_pending_administrator_review"
taxonomy["classified_by"] = "Codex-Luna（研究者初始分类）"
taxonomy["classified_on"] = "2026-10-31"
taxonomy["not_official"] = True
taxonomy["not_satisfaction_measure"] = True
taxonomy["rationale"] = "依据主管方对湖南革命先烈纪念主题及公园绿地属性的介绍，按研究分类人工归入红色文化、自然与休闲；不是官方标签或用户满意度。"
taxonomy["evidence_urls"] = [OFFICIAL, RECENT]

park = {
    "code": "CS-REAL-32",
    "name": "湖南烈士公园",
    "alias": ["湖南烈士公园园区"],
    "kind": "attraction",
    "position": {
        "status": "known",
        "source_kind": "wikidata_entity_coordinate",
        "source_object": "Q15909796",
        "source_url": WIKIDATA,
        "source_date": "2026-10-31",
        "crs": "WGS84",
        "lon": 112.995,
        "lat": 28.2180555556,
        "point_role": "park_area_reference_point_not_vehicle_entrance",
        "identity_check": "Wikidata将Q15909796标识为长沙湖南烈士公园；湖南省文旅厅2026-09-23指南将湖南烈士公园列为独立场馆并给出东风路22号。该坐标是园区参考点，不是入口坐标。",
        "entrance_verified": False,
        "note": "以Wikidata坐标作为园区参考位置；OSRM只吸附至最近驾车道路，未声称为停车/下客入口。Commons分类页另有同园区参考坐标，差异已保留。",
    },
    "alternative_positions": [{
        "source_kind": "commons_category_map_reference",
        "source_object": "Category:Hunan_Martyrs_Park",
        "source_url": COMMONS,
        "lon": 112.9997638889,
        "lat": 28.2145805556,
        "license": "CC BY-SA 4.0 / Commons page metadata",
        "note": "Commons分类页所示同园区地图参考坐标；与Wikidata参考点相距约0.5km，不视为另一场馆或入口，本候选未用作算路坐标。",
    }],
    "ticket": {
        "status": "known_reference",
        "value_kind": "known_reference",
        "adult_cents": 0,
        "ticket_type_scope": "普通成人进入湖南烈士公园公共园区；文旅厅指南注明免费开放。不含园内可能另收费项目，也不把烈士纪念塔/纪念堂内部陈列并入本园区票种。",
        "scope_status": "known",
        "source_url": OFFICIAL,
        "source_category": "government_reference",
        "page_date": "湖南省文化和旅游厅2026-09-23国庆/中秋指南；2026-10-31复核",
        "checked_on": "2026-10-31",
        "note": "只记录普通成人进入公共园区免费；不推断园内收费项目或纪念塔展陈收费。",
        "related_sources": [{"source_url": RECENT, "source_category": "current_public_reference", "page_date": "页面标注全年开放；2026-10-31复核", "checked_on": "2026-10-31", "note": "用于核对园区而非纪念塔的常态时间；不作为票价来源。"}],
    },
    "window": {
        "status": "known",
        "windows": [],
        "display": "公园园区每日06:30—22:00（不含纪念塔/纪念堂内部陈列开放时段）",
        "days": "公园公共园区每日开放；主管方将烈士纪念塔列为独立设施，其内部开放时段不用于公园园区。其他临时闭园安排按当期公告。",
        "last_entry_display": "",
        "last_entry_sod": None,
        "source_url": OFFICIAL,
        "source_category": "government_reference",
        "page_date": "湖南省文化和旅游厅2026-09-23指南列公园园区06:30—22:00，另列纪念塔周二至周日08:30—16:30、周一闭塔；2026-10-31复核。",
        "checked_on": "2026-10-31",
        "review_note": "范围仅为公园公共园区；主管方指南在同段把纪念塔单列。近期携程详情页标注公园全年06:30—22:00，作为正常日期范围的交叉参考。文旅厅指南未单列公园最后入园时刻，因此保留截止未知，不把22:00另标为停止入园。",
        "weekday_windows": [{
            "weekdays": [1, 2, 3, 4, 5, 6, 7],
            "open_start_sod": 23400,
            "open_end_sod": 79200,
            "source_url": OFFICIAL,
            "source_category": "government_reference",
            "page_date": "湖南省文化和旅游厅2026-09-23指南；全年范围由携程详情页2026-10-31复核",
            "checked_on": "2026-10-31",
            "rule_label": "公园园区每日06:30—22:00；独立纪念塔时段不适用于园区",
        }],
        "weekday_resolution_status": "structured",
        "schedule_scope": "daily_regular",
        "weekday_exception_policy": "此规则只描述公园园区日常开放；不覆盖临时闭园公告。纪念塔/纪念堂独立设施时段不并入本景点范围。",
        "related_sources": [{"source_url": RECENT, "source_category": "current_public_reference", "page_date": "页面标注全年06:30—22:00开放；2026-10-31复核", "checked_on": "2026-10-31", "note": "作为全年范围近期交叉参考，场馆身份与免费/预约事实仍以主管方指南为准。"}],
    },
    "reservation": {
        "required": False,
        "note": "湖南省文旅厅2026-09-23指南对湖南烈士公园注明免费开放、无需预约；此结论仅指普通公园园区入园，不代表园内独立展陈或临时活动。",
        "review_note": "普通公园园区预约要求为来源明确的无需预约；不将此结论外推到另行组织的活动。",
        "source_url": OFFICIAL,
        "source_category": "government_reference",
        "page_date": "2026-09-23；2026-10-31复核",
        "checked_on": "2026-10-31",
    },
    "conflicts": [],
    "unknown_fields": ["公园园区最后入园截止时间（来源未单列）", "车辆停车/下客入口是否与参考道路锚点一致", "园区休息许可与设施位置"],
    "research_confidence": "medium-high",
    "suggested_visit": {
        "status": "researcher_model_parameter",
        "seconds": 7200,
        "type": "urban_park_and_memorial_grounds",
        "rationale": "研究者对公园步行游览取约2小时模型参数，非场馆规定或现场测量；纪念塔内部另有开放时段且未计入本参数范围。",
        "note": "算法研究参数，不代表官方时长或实际游客体验。",
    },
    "rest_allowed": None,
    "rest_allowed_note": "本次来源未确认在园区指定地点安排行程休息的许可；设施/许可保持未知。",
    "source_name": "湖南省文化和旅游厅2026年场馆指南；携程当前园区详情页；Wikidata/Commons位置参考",
    "source_note": "主管方指南区分公园园区与纪念塔并提供免费、无需预约和园区时段；全年范围由近期公开详情页交叉复核。位置为园区参考点，非驾车入口。",
    "source_date": "2026-10-31",
    "tags": list(taxonomy["tags"]),
    "tags_status": "known",
    "tag_classification": taxonomy,
}

data["nodes"].append(park)
data["version"] = "REAL-DS-CS/2026-10-31.7.1-review"
data["generated_on"] = "2026-10-31"
data.setdefault("additional_candidate_codes", [])
if "CS-REAL-32" not in data["additional_candidate_codes"]:
    data["additional_candidate_codes"].append("CS-REAL-32")
data.setdefault("position_identity_review_additions", []).append({
    "code": "CS-REAL-31",
    "status": "duplicate_identity_not_enabled",
    "duplicate_of": "CS-REAL-04",
    "reviewed_on": "2026-10-31",
    "finding": "same venue and OSM way/269856520; ID retained for audit, excluded from venue/member counts and planning",
})
data["position_identity_review_additions"].append({
    "code": "CS-REAL-32",
    "status": "distinct_venue_source_review_pending",
    "reviewed_on": "2026-10-31",
    "finding": "湖南烈士公园公共园区；政府场馆指南与Wikidata identity/coordinate distinguish it from CS-REAL-04",
})
data.setdefault("version_change_notes", [])
if isinstance(data["version_change_notes"], list):
    data["version_change_notes"].append("7.1：保留CS-REAL-31审查记录并标记为CS-REAL-04重复身份、不启用；新增来源充分的独立场馆CS-REAL-32湖南烈士公园公共园区。")
else:
    data["version_change_notes"] = {"previous": data["version_change_notes"], "7.1": "CS-REAL-31重复身份不计数/不启用；新增CS-REAL-32湖南烈士公园。"}
data.setdefault("v7_review_notes", [])
if isinstance(data["v7_review_notes"], list):
    data["v7_review_notes"].append("2026-10-31：ID31重复身份由独立复核指出，记录保留但从唯一场馆与规划成员剔除；ID32为新增独立候选。")
else:
    data["v7_review_notes"] = {"previous": data["v7_review_notes"], "7.1_identity_correction": "ID31重复身份不启用；新增ID32。"}
STAGE.mkdir(parents=True, exist_ok=True)
OUTPUT.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(json.dumps({"output": str(OUTPUT), "version": data["version"], "node_count": len(data["nodes"]), "attraction_ids": len(data["nodes"]) - 1, "unique_venue_ids": len(data["nodes"]) - 2, "duplicate": "CS-REAL-31 -> CS-REAL-04", "new_code": "CS-REAL-32", "raw_osrm_snap_m": None}, ensure_ascii=False))
