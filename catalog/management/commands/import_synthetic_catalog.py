"""从 T0 合成样例导入公共资料。

可重复执行：数据未变时不新建版本、不重复造数据、不虚增 catalog revision；
数据变化时按新版本追加，绝不覆盖已引用的历史版本。
整段导入在统一资料变更协议内执行，退出时最多推进一次 revision。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from catalog import maintenance
from catalog.models import (
    CatalogDataset,
    CatalogState,
    Place,
    PlaceVersion,
    Tag,
    TransportLeg,
    set_place_tags,
)

SOURCE_NAME = "T0 合成样例"
SOURCE_NOTE = "本项目自建合成测试数据；不是真实景点资料，不得作为真实资料验收依据。"
SOURCE_DATE = date(2026, 10, 24)
SYNTHETIC_DATASET_KEY = "SYN-DS-T0/1.0.0"

VERSION_FIELDS = (
    "ticket_status",
    "ticket_cents",
    "duration_status",
    "visit_duration_seconds",
    "window_status",
    "open_windows",
    "requires_reservation",
    "rest_allowed",
    "requires_reservation_status",
    "rest_allowed_status",
    "duration_source_kind",
    "closure_rules",
    "last_entry_sod",
    "entry_window_start_sod",
    "entry_window_end_sod",
    "source_name",
    "source_note",
    "source_date",
    "unit_note",
)


def synthetic_dataset() -> CatalogDataset:
    dataset, _created = CatalogDataset.objects.get_or_create(
        key=SYNTHETIC_DATASET_KEY,
        defaults={
            "title": "T0 合成测试数据集",
            "scope": "本地合成夹具：6 个节点、30 条有向路段；仅用于毕业设计演示与回归。",
            "license_reference": "内部合成夹具，无外部许可要求",
            "is_synthetic": True,
            "planning_ready": True,
        },
    )
    return dataset


def _version_payload(node: dict) -> dict:
    window_status = node["open_window_status"]
    windows = []
    raw_window = node.get("open_window")
    if window_status == "known" and isinstance(raw_window, dict):
        windows = [[int(raw_window["open_start_sod"]), int(raw_window["open_end_sod"])]]
    # 合成夹具的两个规则是**显式编写**的：景点为 known，起点为 not_applicable。
    # 游览时长是本项目的人工工程参数，来源类型如实标注，不冒称官方实测。
    is_origin = str(node["kind"]) == "origin"
    rule_status = "not_applicable" if is_origin else "known"
    return {
        "ticket_status": node["ticket_price_status"],
        "ticket_cents": node["ticket_price_cents"],
        "duration_status": node["visit_duration_status"],
        "visit_duration_seconds": node["visit_duration_seconds"],
        "window_status": window_status,
        "open_windows": windows,
        "requires_reservation": bool(node.get("requires_reservation", False)),
        "rest_allowed": bool(node.get("rest_allowed", False)),
        "requires_reservation_status": rule_status,
        "rest_allowed_status": rule_status,
        "duration_source_kind": "engineering_parameter",
        "closure_rules": {},
        "last_entry_sod": None,
        "entry_window_start_sod": None,
        "entry_window_end_sod": None,
        "source_name": SOURCE_NAME,
        "source_note": SOURCE_NOTE,
        "source_date": SOURCE_DATE,
        "unit_note": "金额整数分；时长整数秒；时刻当日整数秒；区间半开 [start, end)",
    }


def _differs(version: PlaceVersion, payload: dict) -> bool:
    for field in VERSION_FIELDS:
        current = getattr(version, field)
        expected = payload[field]
        if field == "open_windows":
            current = [list(item) for item in (current or [])]
        if current != expected:
            return True
    return False


def _leg_differs(leg: TransportLeg, seconds: int) -> bool:
    return leg.seconds != seconds or leg.source_name != SOURCE_NAME


class Command(BaseCommand):
    help = "导入 T0 合成样例中的景点、资料版本与有向路段（可重复执行）。"

    def add_arguments(self, parser) -> None:
        parser.add_argument("--path", default=None, help="样例 JSON 路径，默认使用设置中的 T0 样例。")
        parser.add_argument(
            "--sync-enabled",
            action="store_true",
            help="同时把样例中的启用状态同步到 Place.is_enabled（默认不覆盖管理员的手工停用）。",
        )

    def handle(self, *args, **options) -> None:
        path = Path(options["path"]) if options["path"] else Path(settings.SYNTHETIC_SAMPLE_PATH)
        if not path.exists():
            raise CommandError(f"找不到样例文件：{path}")
        raw = json.loads(path.read_text(encoding="utf-8"))

        created_places = created_versions = created_legs = updated_versions = updated_legs = 0
        dataset = synthetic_dataset()

        with transaction.atomic(), maintenance.catalog_maintenance():
            for node in raw["nodes"]:
                code = str(node["node_id"])
                place, place_created = Place.objects.get_or_create(
                    code=code,
                    defaults={
                        "name": str(node["name"]),
                        "kind": str(node["kind"]),
                        "summary": str(node.get("notes", ""))[:200],
                        "is_synthetic": True,
                        "is_enabled": bool(node.get("enabled", True)),
                        "dataset": dataset,
                        "verification_status": "synthetic_fixture",
                        "planning_allowed": True,
                    },
                )
                if place_created:
                    created_places += 1
                else:
                    place.name = str(node["name"])
                    place.kind = str(node["kind"])
                    place.summary = str(node.get("notes", ""))[:200]
                    if options["sync_enabled"]:
                        place.is_enabled = bool(node.get("enabled", True))
                    # 合成导入只认领合成身份，不把真实数据集的行改写成合成
                    if place.is_synthetic and place.dataset_id is None:
                        place.dataset = dataset
                    place.save(
                        update_fields=[
                            "name", "kind", "summary", "is_enabled", "dataset", "updated_at",
                        ]
                    )

                tags = []
                for tag_name in node.get("tags", []):
                    tag, _ = Tag.objects.get_or_create(slug=str(tag_name), defaults={"name": str(tag_name)})
                    tags.append(tag)
                # 样例里没有标签时也要能清空，不能留下后台残留
                set_place_tags(place, tags)

                payload = _version_payload(node)
                latest = place.latest_version()
                if latest is None:
                    PlaceVersion.objects.create(place=place, version_no=1, **payload)
                    created_versions += 1
                elif _differs(latest, payload):
                    PlaceVersion.objects.create(place=place, version_no=latest.version_no + 1, **payload)
                    updated_versions += 1

            for item in raw["transport"]:
                source = Place.objects.filter(code=str(item["from_node_id"])).first()
                target = Place.objects.filter(code=str(item["to_node_id"])).first()
                if source is None or target is None:
                    raise CommandError(f"路段引用了不存在的节点：{item}")
                seconds = int(item["duration_seconds"])
                latest = (
                    TransportLeg.objects.filter(from_place=source, to_place=target)
                    .order_by("-version_no")
                    .first()
                )
                if latest is None:
                    TransportLeg.objects.create(
                        from_place=source,
                        to_place=target,
                        version_no=1,
                        seconds=seconds,
                        source_name=SOURCE_NAME,
                        source_note=SOURCE_NOTE,
                        source_date=SOURCE_DATE,
                    )
                    created_legs += 1
                elif _leg_differs(latest, seconds):
                    TransportLeg.objects.create(
                        from_place=source,
                        to_place=target,
                        version_no=latest.version_no + 1,
                        seconds=seconds,
                        source_name=SOURCE_NAME,
                        source_note=SOURCE_NOTE,
                        source_date=SOURCE_DATE,
                    )
                    updated_legs += 1

        self.stdout.write(
            self.style.SUCCESS(
                "导入完成："
                f"新增景点 {created_places}、新增资料版本 {created_versions}、"
                f"新增版本（数据变化）{updated_versions}、新增路段 {created_legs}、"
                f"新增路段版本 {updated_legs}；catalog revision={CatalogState.current()}"
            )
        )
