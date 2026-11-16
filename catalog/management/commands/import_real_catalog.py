"""导入真实景区**待核实**名录（湖南省政府2024名录中的长沙 20 个独立景区）。

口径（不夸大、不补数据）：
- 该名录只证明**历史存在性**；不证明 2026 当前评级、营业、票价、坐标或交通；
- 本命令只导入为「待核实 / 不可规划」：`is_enabled=False`、`planning_allowed=False`、
  `verification_status=pending_verification`，不进入新用户候选清单，也不参与正式核算；
- **不自行补**票价、时窗、休息、预约要求、坐标；未知保持 `unknown`，不写成 0 或“全天开放”；
- 数据集身份与来源（来源链接、来源日期、核验日期）落在 `CatalogDataset` 上；
- 可重复执行：已存在的行与版本**不改写**，重复导入不新增版本、不虚增 catalog revision；
- 默认 **dry-run**，只有显式 `--apply` 才写库。

真实与合成是独立命名空间（`dataset.key` 不同、`is_synthetic` 不同），不得混用。
"""

from __future__ import annotations

import json
import math
from datetime import date, datetime
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from catalog import maintenance
from catalog.models import (
    CatalogDataset, CatalogState, Place, PlaceVersion, Tag, TransportLeg, set_place_tags,
)

DEFAULT_PATH = settings.BASE_DIR / "data" / "real" / "CS-OFFICIAL-LIST-2024-LOCAL-PENDING-1.json"

#: 真实名录里被明确声明为“未知”的字段：一律按 unknown 导入
UNKNOWN_VERSION_FIELDS = (
    "ticket_status",
    "duration_status",
    "window_status",
    "requires_reservation_status",
    "rest_allowed_status",
    "duration_source_kind",
)

STATUS_PAIRS = (
    ("ticket_status", "ticket_cents", "票价"),
    ("duration_status", "visit_duration_seconds", "游览时长"),
    ("window_status", "open_windows", "开放窗口"),
)


def _parse_date(value, label: str) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        raise CommandError(f"{label}必须是 YYYY-MM-DD：{text}") from None


def _check_status_pairs(row: dict) -> None:
    """状态与数值必须一致：不能把未知写成 0，也不能声称已知却没有值。"""

    for status_field, value_field, label in STATUS_PAIRS:
        status = str(row.get(status_field) or "unknown")
        value = row.get(value_field)
        if status == "known":
            raise CommandError(
                f"{row.get('code')} 声称「{label}」已知，但本命令不导入未附来源的已知值；"
                "请走人工维护入口并附来源。"
            )
        if value not in (None, "", []):
            raise CommandError(f"{row.get('code')} 的「{label}」给了值但状态不是 known；已拒绝导入。")


def _validate(raw: dict) -> list[dict]:
    if not isinstance(raw, dict):
        raise CommandError("名录文件必须是 JSON 对象。")
    if not str(raw.get("dataset_id") or "").strip():
        raise CommandError("名录文件缺少 dataset_id。")
    if raw.get("planning_ready"):
        raise CommandError("该文件声称可用于规划；本命令只导入待核实名录，已拒绝。")
    if raw.get("provider_route_data_included"):
        raise CommandError("该文件含供应商路径数据；本命令不导入供应商数据，已拒绝。")
    places = raw.get("places")
    if not isinstance(places, list) or not places:
        raise CommandError("名录文件缺少 places 列表。")
    codes = [str(item.get("code") or "").strip() for item in places]
    if any(not code for code in codes):
        raise CommandError("存在缺少 code 的条目。")
    if len(set(codes)) != len(codes):
        raise CommandError("名录内 code 重复。")
    source = raw.get("source") or {}
    if not str(source.get("title") or "").strip():
        raise CommandError("名录文件缺少来源标题（source.title）。")
    if not str(source.get("url") or "").strip().lower().startswith(("http://", "https://")):
        raise CommandError("名录文件缺少可核查的来源链接（source.url 必须是 http/https）。")
    if not str(source.get("source_date") or "").strip():
        raise CommandError("名录文件缺少来源日期（source.source_date）。")
    if not str(raw.get("scope") or "").strip():
        raise CommandError("名录文件缺少口径说明（scope）：来源能证明什么、不能证明什么必须写清楚。")
    for row in places:
        _check_status_pairs(row)
        if row.get("coordinates") not in (None, "", []):
            raise CommandError(
                f"{row.get('code')} 带了坐标但没有坐标来源；不导入未核实坐标。"
            )
        if row.get("requires_reservation") is not None or row.get("rest_allowed") is not None:
            raise CommandError(
                f"{row.get('code')} 的 requires_reservation/rest_allowed 不是未知；"
                "本命令不把未核实规则写成「确实不需要/禁止」。"
            )
    return places


def _missing_report(row: dict) -> list[str]:
    missing: list[str] = []
    if str(row.get("ticket_status") or "unknown") != "known":
        missing.append("票价")
    if str(row.get("duration_status") or "unknown") != "known":
        missing.append("游览时长")
    if str(row.get("window_status") or "unknown") != "known":
        missing.append("开放窗口")
    if row.get("requires_reservation") is None:
        missing.append("是否需要预约")
    if row.get("rest_allowed") is None:
        missing.append("是否允许休息")
    if row.get("coordinates") in (None, "", []):
        missing.append("坐标")
    if not row.get("transport_ready"):
        missing.append("接驳/路段依据")
    return missing


def _is_compiled_records(raw: dict) -> bool:
    return (
        isinstance(raw, dict)
        and isinstance(raw.get("dataset"), dict)
        and isinstance(raw.get("places"), list)
        and "input_version" in raw
    )


def _catalog_value_status(value: str, *, field_name: str) -> str:
    if value == "pending_source":
        return "unknown"
    if field_name == "duration" and value in ("researcher_model_parameter", "official_measured"):
        return "known"
    if value in ("known", "unknown", "not_applicable"):
        return value
    raise CommandError(f"不支持的 {field_name} 状态：{value!r}")


def _validate_compiled(raw: dict) -> tuple[dict, list[dict], list[dict]]:
    dataset = raw.get("dataset")
    if not isinstance(dataset, dict) or not str(dataset.get("key") or "").strip():
        raise CommandError("编译记录缺少 dataset.key。")
    dataset_key = str(dataset["key"]).strip()
    if len(dataset_key) > 80:
        raise CommandError("dataset.key 超过 catalog 的 80 字符上限。")
    if str(raw.get("input_version") or "").strip() != dataset_key:
        raise CommandError("input_version 与 dataset.key 不一致。")
    if dataset.get("is_synthetic") or dataset.get("planning_ready"):
        raise CommandError("真实候选导入不得标为合成或可规划数据。")
    places = raw.get("places")
    if not isinstance(places, list) or not places:
        raise CommandError("编译记录缺少 places 列表。")
    codes = [str(item.get("code") or "").strip() for item in places]
    if any(not code for code in codes) or len(set(codes)) != len(codes):
        raise CommandError("编译记录存在缺 code 或重复 code。")
    allowed_value_statuses = {"known", "unknown", "not_applicable"}
    for item in places:
        code = str(item["code"])
        if item.get("kind") not in ("origin", "attraction"):
            raise CommandError(f"{code} 的 kind 无效。")
        if item.get("enabled") or item.get("planning_allowed"):
            raise CommandError(f"{code} 是候选资料，不得在导入记录中启用或允许规划。")
        version = item.get("version")
        if not isinstance(version, dict):
            raise CommandError(f"{code} 缺少 version 对象。")
        required = (
            "ticket_price_status",
            "ticket_price_cents",
            "visit_duration_status",
            "visit_duration_seconds",
            "open_window_status",
            "open_windows",
            "closure_rules",
            "last_entry_sod",
            "ticket_type_scope",
            "requires_reservation",
            "requires_reservation_status",
            "rest_allowed",
            "rest_allowed_status",
            "source_date",
        )
        missing = [field for field in required if field not in version]
        if missing:
            raise CommandError(f"{code} 的 version 缺少字段：{'、'.join(missing)}")
        ticket_status = str(version.get("ticket_price_status") or "unknown")
        duration_status = str(version.get("visit_duration_status") or "unknown")
        window_status = str(version.get("open_window_status") or "unknown")
        if ticket_status not in allowed_value_statuses:
            raise CommandError(f"{code} 的票价状态无效：{ticket_status}")
        if duration_status not in allowed_value_statuses | {"researcher_model_parameter", "official_measured"}:
            raise CommandError(f"{code} 的游览时长状态无效：{duration_status}")
        if window_status not in allowed_value_statuses | {"pending_source"}:
            raise CommandError(f"{code} 的开放窗口状态无效：{window_status}")
        for status, value, label in (
            (ticket_status, version.get("ticket_price_cents"), "票价"),
            (_catalog_value_status(duration_status, field_name="duration"), version.get("visit_duration_seconds"), "游览时长"),
        ):
            if status == "known":
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise CommandError(f"{code} 的已知{label}必须是非负整数。")
            elif value is not None:
                raise CommandError(f"{code} 的未知/不适用{label}不得携带数值。")
        windows = version.get("open_windows")
        if not isinstance(windows, list):
            raise CommandError(f"{code} 的 open_windows 必须是列表。")
        for pair in windows:
            if (
                not isinstance(pair, (list, tuple))
                or len(pair) != 2
                or any(isinstance(value, bool) or not isinstance(value, int) for value in pair)
                or not 0 <= pair[0] < pair[1] <= 86400
            ):
                raise CommandError(f"{code} 的开放窗口区间无效：{pair!r}")
        if window_status == "known" and not windows:
            raise CommandError(f"{code} 声称开放窗口已知但没有窗口。")
        try:
            from catalog.rules import parse_closure_rules

            parse_closure_rules(version.get("closure_rules"))
        except ValueError as exc:
            raise CommandError(f"{code} 的 closure_rules 无效：{exc}") from None
        for field_name in ("requires_reservation", "rest_allowed"):
            value = version.get(field_name)
            status = str(version.get(f"{field_name}_status") or "unknown")
            if value is not None and not isinstance(value, bool):
                raise CommandError(f"{code} 的 {field_name} 必须是布尔值或未知。")
            if status not in allowed_value_statuses:
                raise CommandError(f"{code} 的 {field_name}_status 无效：{status}")
            if status == "known" and value is None:
                raise CommandError(f"{code} 的 {field_name} 状态为 known 但值未知。")
            if status == "unknown" and value is not None:
                raise CommandError(f"{code} 的 {field_name} 状态为 unknown 但携带了布尔结论。")
        cutoff = version.get("last_entry_sod")
        if cutoff is not None and (
            isinstance(cutoff, bool) or not isinstance(cutoff, int) or not 0 <= cutoff < 86400
        ):
            raise CommandError(f"{code} 的 last_entry_sod 无效。")
        if not isinstance(item.get("provenance") or {}, dict):
            raise CommandError(f"{code} 的 provenance 必须是对象。")
        if not isinstance(item.get("tags") or [], list) or any(
            not isinstance(tag, str) for tag in (item.get("tags") or [])
        ):
            raise CommandError(f"{code} 的 tags 必须是字符串列表。")
        if item.get("tags_status", "unknown") not in ("known", "unknown"):
            raise CommandError(f"{code} 的 tags_status 只支持 known/unknown。")
    legs = raw.get("legs")
    if not isinstance(legs, list):
        raise CommandError("编译记录缺少 legs 列表。")
    code_set = set(codes)
    seen_legs = set()
    for row in legs:
        source = str(row.get("from_node_id") or "")
        target = str(row.get("to_node_id") or "")
        seconds = row.get("duration_seconds")
        distance = row.get("distance_m")
        if source not in code_set or target not in code_set or source == target:
            raise CommandError(f"路段引用了不存在或相同的节点：{row!r}")
        if (source, target) in seen_legs:
            raise CommandError(f"有向路段重复：{source} -> {target}")
        seen_legs.add((source, target))
        if isinstance(seconds, bool) or not isinstance(seconds, int) or seconds <= 0:
            raise CommandError(f"路段 {source} -> {target} 的耗时无效。")
        if isinstance(distance, bool) or not isinstance(distance, int) or distance <= 0:
            raise CommandError(f"路段 {source} -> {target} 的距离无效。")
    return dataset, places, legs


def _compiled_version_payload(item: dict, input_version: str) -> dict:
    version = dict(item["version"])
    ticket_status = _catalog_value_status(str(version["ticket_price_status"]), field_name="ticket")
    duration_status = _catalog_value_status(str(version["visit_duration_status"]), field_name="duration")
    window_status = _catalog_value_status(str(version["open_window_status"]), field_name="window")
    reservation_status = str(version["requires_reservation_status"])
    rest_status = str(version["rest_allowed_status"])
    duration_source_kind = str(version.get("duration_source_kind") or "")
    if duration_source_kind not in ("unknown", "official_measured", "engineering_parameter", "synthetic_fixture"):
        duration_source_kind = (
            "engineering_parameter"
            if version.get("visit_duration_status") == "researcher_model_parameter"
            else "unknown"
        )
    provenance = dict(item.get("provenance") or {})
    tags = list(item.get("tags") or [])
    return {
        "ticket_status": ticket_status,
        "ticket_cents": version.get("ticket_price_cents"),
        "duration_status": duration_status,
        "visit_duration_seconds": version.get("visit_duration_seconds"),
        "window_status": window_status,
        "open_windows": [list(pair) for pair in (version.get("open_windows") or [])],
        "requires_reservation": version.get("requires_reservation") is True,
        "rest_allowed": version.get("rest_allowed") is True,
        "requires_reservation_status": reservation_status,
        "rest_allowed_status": rest_status,
        "duration_source_kind": duration_source_kind,
        "closure_rules": dict(version["closure_rules"]),
        "last_entry_sod": version.get("last_entry_sod"),
        "entry_window_start_sod": version.get("entry_window_start_sod"),
        "entry_window_end_sod": version.get("entry_window_end_sod"),
        "source_name": str(version.get("source_name") or "真实候选资料")[:120],
        "source_note": str(version.get("source_note") or "")[:200],
        "source_date": _parse_date(version.get("source_date"), "资料来源日期"),
        "unit_note": str(version.get("unit_note") or "金额整数分；时长整数秒；时刻当日整数秒；区间半开 [start, end)")[:120],
        "source_metadata": {
            "input_version": input_version,
            "version": version,
            "provenance": provenance,
            "tags": tags,
            "tags_status": item.get("tags_status", "unknown"),
        },
    }


def _compiled_position_fields(item: dict, fallback_date: date | None) -> dict:
    """Project a sourced WGS84 reference point onto the stable Place for maps.

    This verifies the place/reference identity only. It does not certify a vehicle,
    parking, or visitor entrance. Existing coordinates are left untouched when the
    candidate does not contain a known, source-backed position.
    """

    provenance = item.get("provenance") or {}
    position = provenance.get("position") or {}
    if not isinstance(position, dict) or position.get("status") != "known":
        return {}

    source_kind = str(position.get("source_kind") or "")
    crs = str(position.get("crs") or "")
    if not crs and source_kind.startswith(("osm_", "wikidata_", "researcher_preset")):
        # These candidate source types are defined as WGS84 in the realdata contract.
        crs = "WGS84"
    if crs.upper() != "WGS84":
        raise CommandError(f"{item.get('code')} 的可靠参考坐标必须明确为 WGS84，当前为 {crs or '未知'}。")

    try:
        latitude = float(position["lat"])
        longitude = float(position["lon"])
    except (KeyError, TypeError, ValueError):
        raise CommandError(f"{item.get('code')} 声称位置已知，但缺少有效经纬度。") from None
    if (
        not math.isfinite(latitude)
        or not math.isfinite(longitude)
        or not -90 <= latitude <= 90
        or not -180 <= longitude <= 180
    ):
        raise CommandError(f"{item.get('code')} 的 WGS84 参考坐标超出有效范围。")

    source_url = str(position.get("source_url") or "").strip()
    if source_url and not source_url.lower().startswith(("http://", "https://")):
        raise CommandError(f"{item.get('code')} 的坐标来源链接无效。")
    if not source_url and not source_kind.startswith("researcher_preset"):
        raise CommandError(f"{item.get('code')} 的坐标缺少可回查来源链接。")

    if "openstreetmap.org" in source_url.lower():
        source_name = "OpenStreetMap（OSM参考位置）"
    elif "wikidata.org" in source_url.lower():
        source_name = "Wikidata参考位置"
    elif "commons.wikimedia.org" in source_url.lower():
        source_name = "Wikimedia Commons参考位置"
    elif source_kind.startswith("researcher_preset"):
        source_name = "研究者预设WGS84参考点（约百米级）"
    else:
        source_name = source_kind or "来源核对的WGS84参考位置"

    coordinate_date = _parse_date(position.get("source_date"), "坐标来源日期") or fallback_date
    return {
        "latitude": latitude,
        "longitude": longitude,
        "coordinate_status": "verified",
        "coordinate_source_name": source_name[:120],
        "coordinate_source_url": source_url[:400],
        "coordinate_source_date": coordinate_date,
    }


def _compiled_version_differs(existing: PlaceVersion, payload: dict) -> bool:
    for field, expected in payload.items():
        current = getattr(existing, field)
        if field == "open_windows":
            current = [list(pair) for pair in (current or [])]
        if current != expected:
            return True
    return False


def _compiled_leg_differs(existing: TransportLeg, row: dict, source_date) -> bool:
    return any(
        current != expected
        for current, expected in (
            (existing.seconds, row["duration_seconds"]),
            (existing.distance_m, row["distance_m"]),
            (existing.source_name, str(row.get("source_name") or "")[:120]),
            (existing.source_note, str(row.get("source_note") or "")[:200]),
            (existing.source_date, source_date),
        )
    )

# Compiled dataset/places/legs records from experiments.realdata.catalog_records are consumed here too.
# Their provenance is retained; candidate rows remain pending, disabled, and unplannable.
class Command(BaseCommand):
    help = "导入真实景区待核实名录（默认 dry-run；不补任何未核实字段）。"

    def add_arguments(self, parser) -> None:
        parser.add_argument("--path", default=str(DEFAULT_PATH), help="名录 JSON 路径。")
        parser.add_argument("--apply", action="store_true", help="真正写库（默认只预检）。")
        parser.add_argument("--report", default="", help="把 JSON 报告写到该路径。")

    def _handle_compiled(self, raw: dict, options: dict) -> None:
        dataset_raw, places_raw, legs_raw = _validate_compiled(raw)
        input_version = str(raw["input_version"])
        dataset_key = str(dataset_raw["key"])
        source_date = _parse_date(dataset_raw.get("source_date"), "数据集来源日期")
        checked_at = _parse_date(dataset_raw.get("checked_at") or dataset_raw.get("source_date"), "核验日期")
        dataset_values = {
            "key": dataset_key,
            "title": str(dataset_raw.get("title") or dataset_key)[:200],
            "scope": str(dataset_raw.get("scope") or ""),
            "source_url": str(dataset_raw.get("source_url") or ""),
            "source_date": source_date,
            "checked_at": checked_at,
            "license_reference": str(dataset_raw.get("license_reference") or "")[:200],
            "is_synthetic": False,
            "planning_ready": False,
            "source_metadata": {
                "input_version": input_version,
                "dataset": dict(dataset_raw),
            },
        }
        apply = bool(options["apply"])
        report = {
            "dataset_key": dataset_key,
            "input_version": input_version,
            "format": "compiled_catalog_records",
            "apply": apply,
            "dry_run": not apply,
            "planning_ready": False,
            "counts": {
                "places_in_file": len(places_raw),
                "places_created": 0,
                "places_unchanged": 0,
                "versions_created": 0,
                "versions_appended": 0,
                "versions_kept": 0,
                "legs_created": 0,
                "legs_appended": 0,
                "legs_kept": 0,
                "coordinates_with_reference": 0,
                "duplicate_records_disabled": 0,
            },
        }
        with transaction.atomic(), maintenance.catalog_maintenance(bump=apply):
            dataset = CatalogDataset.objects.filter(key=dataset_key).first()
            if dataset is not None and dataset.is_synthetic:
                raise CommandError(f"数据集 {dataset_key} 已属于合成命名空间。")
            if dataset is None and apply:
                dataset = CatalogDataset.objects.create(**dataset_values)
                report["dataset_created"] = True
            else:
                report["dataset_created"] = False
                if dataset is not None and apply:
                    for field, value in dataset_values.items():
                        if field != "key":
                            setattr(dataset, field, value)
                    if maintenance.row_differs(dataset):
                        dataset.save()
            report["dataset_exists"] = dataset is not None
            report["dataset_is_synthetic"] = bool(dataset.is_synthetic) if dataset else False

            places: dict[str, Place | None] = {}
            payloads: dict[str, dict] = {}
            tags_by_code: dict[str, list[str]] = {}
            for item in places_raw:
                code = str(item["code"]).strip()
                kind = str(item["kind"])
                payload = _compiled_version_payload(item, input_version)
                payloads[code] = payload
                tags_by_code[code] = list(item.get("tags") or [])
                coordinate_fields = _compiled_position_fields(item, source_date)
                if coordinate_fields:
                    report["counts"]["coordinates_with_reference"] += 1
                provenance = item.get("provenance") or {}
                duplicate_identity = (provenance.get("duplicate_identity") or {}).get("status") == "duplicate"
                place = Place.objects.filter(code=code).first()
                if place is not None:
                    if place.is_synthetic:
                        raise CommandError(f"{code} 已属于合成命名空间，真实导入已拒绝。")
                    if place.kind != kind:
                        raise CommandError(f"{code} 的现有类型与候选记录不一致，不能改变稳定身份。")
                    if apply:
                        place.dataset = dataset
                        place.name = str(item.get("name") or code)[:80]
                        place.summary = str(item.get("notes") or "")[:200]
                        for field, value in coordinate_fields.items():
                            setattr(place, field, value)
                        if duplicate_identity:
                            place.is_enabled = False
                            place.planning_allowed = False
                            place.verification_status = "pending_verification"
                            report["counts"]["duplicate_records_disabled"] += 1
                        if maintenance.row_differs(place):
                            place.save()
                    if apply and item.get("tags_status") == "known":
                        tags = [
                            Tag.objects.get_or_create(slug=name, defaults={"name": name})[0]
                            for name in tags_by_code[code]
                        ]
                        set_place_tags(place, tags)
                    report["counts"]["places_unchanged"] += 1
                else:
                    if apply:
                        place_values = {
                            "code": code,
                            "name": str(item.get("name") or code)[:80],
                            "kind": kind,
                            "summary": str(item.get("notes") or "")[:200],
                            "is_enabled": False,
                            "is_synthetic": False,
                            "dataset": dataset,
                            "verification_status": "pending_verification",
                            "planning_allowed": False,
                            **coordinate_fields,
                        }
                        if duplicate_identity:
                            place_values["is_enabled"] = False
                            place_values["planning_allowed"] = False
                            place_values["verification_status"] = "pending_verification"
                            report["counts"]["duplicate_records_disabled"] += 1
                        place = Place.objects.create(**place_values)
                        if item.get("tags_status") == "known":
                            tags = [
                                Tag.objects.get_or_create(slug=name, defaults={"name": name})[0]
                                for name in tags_by_code[code]
                            ]
                            set_place_tags(place, tags)
                    else:
                        place = None
                    report["counts"]["places_created"] += 1
                places[code] = place
                latest = place.latest_version() if place is not None else None
                if latest is None:
                    if apply:
                        PlaceVersion.objects.create(place=place, version_no=1, **payload)
                    report["counts"]["versions_created"] += 1
                elif _compiled_version_differs(latest, payload):
                    if apply:
                        PlaceVersion.objects.create(
                            place=place, version_no=latest.version_no + 1, **payload
                        )
                    report["counts"]["versions_appended"] += 1
                else:
                    report["counts"]["versions_kept"] += 1

            for row in legs_raw:
                source_code = str(row["from_node_id"])
                target_code = str(row["to_node_id"])
                source = places[source_code] or Place.objects.filter(code=source_code).first()
                target = places[target_code] or Place.objects.filter(code=target_code).first()
                seconds = int(row["duration_seconds"])
                distance_m = int(row["distance_m"])
                leg_source_date = _parse_date(row.get("source_date"), "路段来源日期")
                latest = (
                    TransportLeg.objects.filter(from_place=source, to_place=target)
                    .order_by("-version_no")
                    .first()
                    if source is not None and target is not None
                    else None
                )
                if latest is None:
                    if apply:
                        if source is None or target is None:
                            raise CommandError(f"路段引用了尚未导入的节点：{source_code} -> {target_code}")
                        TransportLeg.objects.create(
                            from_place=source,
                            to_place=target,
                            version_no=1,
                            seconds=seconds,
                            distance_m=distance_m,
                            source_name=str(row.get("source_name") or "")[:120],
                            source_note=str(row.get("source_note") or "")[:200],
                            source_date=leg_source_date,
                        )
                    report["counts"]["legs_created"] += 1
                elif _compiled_leg_differs(latest, row, leg_source_date):
                    if apply:
                        TransportLeg.objects.create(
                            from_place=source,
                            to_place=target,
                            version_no=latest.version_no + 1,
                            seconds=seconds,
                            distance_m=distance_m,
                            source_name=str(row.get("source_name") or "")[:120],
                            source_note=str(row.get("source_note") or "")[:200],
                            source_date=leg_source_date,
                        )
                    report["counts"]["legs_appended"] += 1
                else:
                    report["counts"]["legs_kept"] += 1

        revision = CatalogState.objects.filter(pk=1).values_list("revision", flat=True).first()
        report["catalog_revision"] = revision
        output = json.dumps(report, ensure_ascii=False, indent=2)
        if options["report"]:
            Path(options["report"]).write_text(output, encoding="utf8")
        self.stdout.write(output)
        if not apply:
            self.stdout.write(self.style.WARNING("dry-run：编译候选未写库；确认后加 --apply。"))

    def handle(self, *args, **options) -> None:
        path = Path(options["path"])
        if not path.exists():
            raise CommandError(f"找不到名录文件：{path}")
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise CommandError(f"名录文件不是合法 JSON：{exc.msg}") from None

        if _is_compiled_records(raw):
            self._handle_compiled(raw, options)
            return
        places = _validate(raw)
        dataset_key = str(raw["dataset_id"]).strip()
        source = raw.get("source") or {}
        source_date = _parse_date(source.get("source_date"), "来源日期")
        checked_at = _parse_date(raw.get("checked_at"), "核验日期")
        if checked_at is None:
            raise CommandError("名录文件缺少核验日期（checked_at）。")

        report: dict = {
            "dataset_key": dataset_key,
            "apply": bool(options["apply"]),
            "dry_run": not bool(options["apply"]),
            "source": {
                "title": str(source.get("title") or ""),
                "url": str(source.get("url") or ""),
                "source_date": str(source_date or ""),
                "checked_at": str(checked_at),
                "date_basis": str(source.get("date_basis") or ""),
                "scope": str(raw.get("scope") or ""),
            },
            "counts": {
                "places_in_file": len(places),
                "places_created": 0,
                "places_unchanged": 0,
                "versions_created": 0,
                "versions_kept": 0,
                # 重导入时已被合法升级核实、本次**未降级**的条目数
                "upgraded_kept": 0,
            },
            "existing_states": [],
            "missing_fields": [],
            "notes": [
                "只证明历史存在性；不证明当前运营、票价、坐标或交通。",
                "导入为待核实/不可规划：不进入候选清单，不参与正式核算。",
                "未核实字段一律保持未知，不补 0、不写“全天开放”。",
                "dry-run 时 places_created/versions_created 表示“将会创建”的数量，库中没有任何写入。",
                "重导入不降级：已核实/已可规划的条目保持现状，只如实报告状态与身份冲突。",
            ],
        }

        apply = bool(options["apply"])
        with transaction.atomic(), maintenance.catalog_maintenance(bump=apply):
            # dry-run **不写任何数据表**：数据集也只在真正应用时创建
            created_now = False
            dataset = CatalogDataset.objects.filter(key=dataset_key).first()
            if dataset is None and apply:
                dataset = CatalogDataset.objects.create(
                    key=dataset_key,
                    title=str(source.get("title") or dataset_key),
                    scope=str(raw.get("scope") or ""),
                    source_url=str(source.get("url") or ""),
                    source_date=source_date,
                    checked_at=checked_at,
                    license_reference=(
                        f"来源：{source.get('title', '')}；保存许可范围尚未确认"
                    ),
                    is_synthetic=False,
                    planning_ready=False,
                )
                created_now = True
            report["dataset_created"] = created_now
            report["dataset_exists"] = dataset is not None
            report["dataset_is_synthetic"] = bool(dataset.is_synthetic) if dataset else False

            for row in places:
                code = str(row["code"]).strip()
                missing = _missing_report(row)
                report["missing_fields"].append(
                    {"code": code, "name": str(row.get("name") or code), "missing": missing}
                )
                place = Place.objects.filter(code=code).first()
                if place is None:
                    if apply:
                        place = Place.objects.create(
                            code=code,
                            name=str(row.get("name") or code)[:80],
                            kind="attraction",
                            summary=str(row.get("note") or "")[:200],
                            is_enabled=False,
                            is_synthetic=False,
                            dataset=dataset,
                            verification_status="pending_verification",
                            planning_allowed=False,
                        )
                    report["counts"]["places_created"] += 1
                else:
                    conflict = place.is_synthetic or dataset is None or place.dataset_id != dataset.pk
                    if conflict:
                        raise CommandError(
                            f"{code} 已存在于其它数据集（{place.dataset_id}）或属于合成命名空间；"
                            "真实与合成不得混用，已拒绝。"
                        )
                    # 重导入**不降级、不覆盖**：已核实/已可规划的条目保持现状，只如实报告
                    state = {
                        "verified": "已核实",
                        "pending_verification": "待核实",
                        "synthetic_fixture": "合成夹具",
                    }.get(place.verification_status, place.verification_status)
                    report["counts"]["places_unchanged"] += 1
                    report["existing_states"].append(
                        {
                            "code": code,
                            "verification_status": place.verification_status,
                            "verification_label": state,
                            "planning_allowed": bool(place.planning_allowed),
                            "is_enabled": bool(place.is_enabled),
                            "kept": True,
                        }
                    )
                    if place.verification_status != "pending_verification" or place.planning_allowed:
                        report["counts"]["upgraded_kept"] += 1
                if place is None:
                    # dry-run：不写库，版本计数按“将创建”统计
                    report["counts"]["versions_created"] += 1
                    continue
                if place.versions.exists():
                    report["counts"]["versions_kept"] += 1
                    continue
                if apply:
                    PlaceVersion.objects.create(
                        place=place,
                        version_no=1,
                        ticket_status="unknown",
                        ticket_cents=None,
                        duration_status="unknown",
                        visit_duration_seconds=None,
                        window_status="unknown",
                        open_windows=[],
                        requires_reservation=False,
                        rest_allowed=False,
                        requires_reservation_status="unknown",
                        rest_allowed_status="unknown",
                        duration_source_kind="unknown",
                        closure_rules={"note": "未核实：未登记闭馆/停开规则"},
                        source_name=str(source.get("title") or "")[:120],
                        source_note="仅历史存在性记录；票价/时窗/时长/规则/坐标均未核实。",
                        source_date=source_date,
                    )
                report["counts"]["versions_created"] += 1

        report["catalog_revision"] = CatalogState.current()
        text = json.dumps(report, ensure_ascii=False, indent=2)
        if options["report"]:
            Path(options["report"]).write_text(text, encoding="utf8")
        self.stdout.write(text)
        if not options["apply"]:
            self.stdout.write(self.style.WARNING("dry-run：没有写入任何行；确认后加 --apply。"))
