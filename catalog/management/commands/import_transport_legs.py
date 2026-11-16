"""手工录入「预设起点与精确有向路段」的合法导入流程。

设计要点：
- **方向独立**：文件里逐条登记有向路段；本命令**不**自动补反向，也不生成 n(n-1) 全矩阵；
- **非自身**：`from == to` 一律拒绝；
- **整分整秒**：耗时必须是**整数秒**且大于 0；浮点、字符串、0 或负数一律拒绝
  （未知不能填 0 冒充“零耗时”）；
- **来源身份**：必须有数据集标识、来源标题、来源日期与非空的许可/引用说明；
  供应商来源（`provider_data=true`）还必须同时给出保存许可引用，否则拒绝——
  没有许可就不把供应商结果落库；
- **幂等**：同一 (from, to, version_no) 重复导入不新增行；同版本号但耗时不同一律拒绝
  （路段版本一经创建不可修改，要改就换新版本号）；
- **只新增版本**：已存在的路段版本行永不被改写或删除；
- **原子**：先整体校验，任一行非法则整份文件拒绝，库中零写入；
- 默认 **dry-run**，只有显式 `--apply` 才写库。

本轮只以**明确标记的合成夹具**验证（`fixture: true`），不导入任何虚构的真实矩阵。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from catalog import maintenance
from catalog.models import CatalogDataset, Place, TransportLeg

DEFAULT_PATH = settings.BASE_DIR / "data" / "transport" / "legs-fixture-synthetic.json"


def _parse_date(value, label: str):
    text = str(value or "").strip()
    if not text:
        raise CommandError(f"{label}不能为空（路段必须有来源日期）。")
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        raise CommandError(f"{label}必须是 YYYY-MM-DD：{text}") from None


def _validate(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise CommandError("路段文件必须是 JSON 对象。")
    for field in ("dataset_id", "license_reference", "version_no", "legs"):
        if raw.get(field) in (None, "", []):
            raise CommandError(f"路段文件缺少 {field}。")
    source = raw.get("source") or {}
    if not str(source.get("title") or "").strip():
        raise CommandError("路段文件缺少来源标题（source.title）。")
    source_date = _parse_date(source.get("source_date"), "来源日期")
    fixture = bool(raw.get("fixture"))
    provider_data = bool(raw.get("provider_data"))
    if provider_data and not str(raw.get("storage_permission_reference") or "").strip():
        raise CommandError(
            "该文件声明来自供应商，但缺少保存许可引用；按未授权处理，已拒绝写入。"
        )
    url = str(source.get("url") or "").strip()
    if not fixture and not url.lower().startswith(("http://", "https://")):
        raise CommandError(
            "非合成夹具的路段文件必须有可核查的来源链接（source.url 必须是 http/https）。"
        )
    version_no = raw.get("version_no")
    if isinstance(version_no, bool) or not isinstance(version_no, int) or version_no < 1:
        raise CommandError("version_no 必须是大于等于 1 的整数。")

    legs = raw.get("legs")
    if not isinstance(legs, list) or not legs:
        raise CommandError("legs 必须是非空数组。")
    seen: set[tuple[str, str]] = set()
    cleaned: list[dict] = []
    for index, item in enumerate(legs, start=1):
        if not isinstance(item, dict):
            raise CommandError(f"第 {index} 条路段不是对象。")
        from_code = str(item.get("from") or "").strip()
        to_code = str(item.get("to") or "").strip()
        if not from_code or not to_code:
            raise CommandError(f"第 {index} 条路段缺少 from/to。")
        if from_code == to_code:
            raise CommandError(f"第 {index} 条路段 from 与 to 相同（{from_code}），不允许自身路段。")
        if (from_code, to_code) in seen:
            raise CommandError(f"第 {index} 条路段重复登记：{from_code}->{to_code}。")
        seen.add((from_code, to_code))
        seconds = item.get("seconds")
        if isinstance(seconds, bool) or not isinstance(seconds, int):
            raise CommandError(
                f"第 {index} 条路段耗时必须是整数秒：{from_code}->{to_code}={seconds!r}"
                "（不接受小数或字符串；未知不能填 0）。"
            )
        if seconds <= 0:
            raise CommandError(f"第 {index} 条路段耗时必须大于 0：{from_code}->{to_code}={seconds}。")
        leg_date = item.get("source_date") or source.get("source_date")
        cleaned.append(
            {
                "from": from_code,
                "to": to_code,
                "seconds": int(seconds),
                "source_date": _parse_date(leg_date, f"第 {index} 条路段的来源日期"),
            }
        )

    missing_places = [
        item
        for item in cleaned
        if not Place.objects.filter(code=item["from"]).exists()
        or not Place.objects.filter(code=item["to"]).exists()
    ]
    if missing_places:
        names = "、".join(f"{item['from']}->{item['to']}" for item in missing_places)
        raise CommandError(f"路段引用了不存在的节点：{names}")

    # 合成与真实**不得混用**：文件声明的类别必须与每个端点的类别一致，
    # 不能把合成夹具的时长写到真实节点上，也不能拿真实节点冒充合成夹具。
    codes = {item["from"] for item in cleaned} | {item["to"] for item in cleaned}
    places = {place.code: place for place in Place.objects.filter(code__in=codes)}
    mismatched = sorted(code for code, place in places.items() if bool(place.is_synthetic) != fixture)
    if mismatched:
        raise CommandError(
            "路段端点与文件声明的数据集类别不一致（合成/真实不得混用）："
            + "、".join(mismatched)
            + f"；文件声明为{'合成夹具' if fixture else '真实数据'}。"
        )

    return {
        "dataset_id": str(raw["dataset_id"]).strip(),
        "source_title": str(source["title"]).strip(),
        "source_url": url,
        "source_date": source_date,
        "license_reference": str(raw["license_reference"]).strip(),
        "version_no": int(version_no),
        "fixture": fixture,
        "provider_data": provider_data,
        "legs": cleaned,
    }


class Command(BaseCommand):
    help = "导入手工录入的有向路段（默认 dry-run；方向独立、整分整秒、幂等、只新增版本）。"

    def add_arguments(self, parser) -> None:
        parser.add_argument("--path", default=str(DEFAULT_PATH), help="路段 JSON 路径。")
        parser.add_argument("--apply", action="store_true", help="真正写库（默认只预检）。")
        parser.add_argument("--report", default="", help="把 JSON 报告写到该路径。")

    def handle(self, *args, **options) -> None:
        path = Path(options["path"])
        if not path.exists():
            raise CommandError(f"找不到路段文件：{path}")
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise CommandError(f"路段文件不是合法 JSON：{exc.msg}") from None

        data = _validate(raw)
        report: dict = {
            "dataset_id": data["dataset_id"],
            "fixture": data["fixture"],
            "provider_data": data["provider_data"],
            "apply": bool(options["apply"]),
            "dry_run": not bool(options["apply"]),
            "source": {
                "title": data["source_title"],
                "url": data["source_url"],
                "source_date": str(data["source_date"]),
            },
            "license_reference": data["license_reference"],
            "version_no": data["version_no"],
            "counts": {"listed": len(data["legs"]), "created": 0, "skipped_existing": 0},
            "directions": [],
            "reverse_missing": [],
            "notes": [
                "方向独立：只导入文件里列出的方向，不自动补反向，也不生成 n(n-1) 全矩阵。",
                "只新增版本：已存在的路段版本行不会被改写或删除。",
                "本轮只以明确标记的合成夹具验证；不导入任何虚构真实矩阵。",
            ],
        }

        apply = bool(options["apply"])
        with transaction.atomic(), maintenance.catalog_maintenance(bump=apply):
            # dry-run **不写任何数据表**：数据集也只在真正应用时创建
            dataset = CatalogDataset.objects.filter(key=data["dataset_id"]).first()
            if dataset is not None and bool(dataset.is_synthetic) != data["fixture"]:
                raise CommandError(
                    f"数据集 {data['dataset_id']} 已存在且类别为"
                    f"{'合成' if dataset.is_synthetic else '真实'}，本次文件声明为"
                    f"{'合成夹具' if data['fixture'] else '真实数据'}；"
                    "已有 key 不能被重解释为相反类别。"
                )
            if dataset is None and apply:
                dataset = CatalogDataset.objects.create(
                    key=data["dataset_id"],
                    title=data["source_title"],
                    scope="手工录入的有向路段数据集（方向独立）。",
                    source_url=data["source_url"],
                    source_date=data["source_date"],
                    checked_at=data["source_date"],
                    license_reference=data["license_reference"],
                    is_synthetic=data["fixture"],
                    planning_ready=data["fixture"],
                )
            report["dataset_exists"] = dataset is not None
            report["dataset_is_synthetic"] = bool(dataset.is_synthetic) if dataset else data["fixture"]

            expected_note = f"手工录入；许可/引用：{data['license_reference']}"
            expected_name = data["source_title"][:120]
            for item in data["legs"]:
                source = Place.objects.get(code=item["from"])
                target = Place.objects.get(code=item["to"])
                key = f"{item['from']}->{item['to']}"
                report["directions"].append(key)
                existing_same = TransportLeg.objects.filter(
                    from_place=source, to_place=target, version_no=data["version_no"]
                ).first()
                if existing_same is not None:
                    # 幂等要求**完整来源与事实一致**：耗时、来源标题、来源日期、许可/引用都相同
                    # 才算同一份重投；任一不同都必须换新版本号，不能假报成功而保留旧来源。
                    same = (
                        int(existing_same.seconds) == int(item["seconds"])
                        and existing_same.source_name == expected_name
                        and existing_same.source_date == item["source_date"]
                        and existing_same.source_note == expected_note
                    )
                    if not same:
                        raise CommandError(
                            f"{key} 的版本 v{data['version_no']} 已存在但来源/事实不一致："
                            f"耗时 {existing_same.seconds} vs {item['seconds']}、"
                            f"来源 {existing_same.source_name!r} vs {expected_name!r}、"
                            f"来源日期 {existing_same.source_date} vs {item['source_date']}、"
                            "或许可/引用不同。完整来源与事实一致才是幂等重投，请改用新的 version_no。"
                        )
                    report["counts"]["skipped_existing"] += 1
                    continue
                latest = (
                    TransportLeg.objects.filter(from_place=source, to_place=target)
                    .order_by("-version_no")
                    .first()
                )
                if latest is not None and latest.version_no > data["version_no"]:
                    raise CommandError(
                        f"{key} 已有更高版本 v{latest.version_no}；拒绝导入更旧的 v{data['version_no']}。"
                    )
                if apply:
                    TransportLeg.objects.create(
                        from_place=source,
                        to_place=target,
                        version_no=data["version_no"],
                        seconds=item["seconds"],
                        source_name=expected_name,
                        source_note=expected_note,
                        source_date=item["source_date"],
                    )
                report["counts"]["created"] += 1

            reverse_missing = [
                f"{item['to']}->{item['from']}"
                for item in data["legs"]
                if not TransportLeg.objects.filter(
                    from_place__code=item["to"], to_place__code=item["from"]
                ).exists()
            ]
            report["reverse_missing"] = reverse_missing
            report["note_reverse"] = (
                "以下方向没有对应反向路段；这是允许的（方向独立），本命令不会自动补："
                if reverse_missing
                else "所列方向均有反向路段。"
            )

        text = json.dumps(report, ensure_ascii=False, indent=2)
        if options["report"]:
            Path(options["report"]).write_text(text, encoding="utf8")
        self.stdout.write(text)
        if not apply:
            self.stdout.write(self.style.WARNING("dry-run：没有写入任何行；确认后加 --apply。"))
