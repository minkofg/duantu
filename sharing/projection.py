"""公开白名单投影：只逐字段取用允许公开的内容。

这里是**唯一的公开出口**。任何公开页面、访客接口与复制入口都只能读本模块产出的投影，
不通过私有外键取数、不做对象序列化，因此不会懒加载泄露执行事实、付款、聊天或未选候选。
"""

from __future__ import annotations

from dataclasses import dataclass

from catalog.models import Place, PlaceVersion
from planning.errors import InvalidInput

#: 明确列出**允许**公开的字段名，便于测试逐项核对
PUBLIC_FIELDS = (
    "title",
    "summary",
    "author_nickname",
    "origin_kind",
    "dataset_note",
    "stops",
    "depart",
    "deadline",
    "origin_name",
    "origin_code",
    "standard_ticket_cents",
    "catalog_revision",
    "version_date",
    "source_note",
    # 地图适配只读公开投影：坐标与核实状态本身是公共资料，不是私人数据
    "latitude",
    "longitude",
    "coordinate_status",
    "coordinate_source_name",
    "coordinate_source_url",
    "coordinate_source_date",
    "coordinate_system",
    "position_role",
    "position_note",
    "entrance_verified",
    "synthetic",
)

#: 明确列出**禁止**公开的字段/概念（隐私哨兵按此逐项检查）
FORBIDDEN_FIELDS = (
    "visits",
    "payments",
    "reported_current_sod",
    "reported_location",
    "current_activity",
    "estimated_leave_sod",
    "estimated_leave",
    "chat",
    "ai_response",
    "request_key",
    "intent_digest",
    "input_snapshot",
    "snapshot_key",
    "interest_tags",
    "budget_cents",
    "candidate_codes",
    "must_visit_codes",
    "reservation_statements",
    "frozen_versions",
    "trip_id",
    "plan_id",
)


@dataclass(frozen=True)
class StopView:
    code: str
    name: str
    standard_ticket_cents: int | None


def _hhmm(sod) -> str:
    try:
        total = int(sod)
    except (TypeError, ValueError):
        return ""
    return f"{total // 3600:02d}:{total % 3600 // 60:02d}"


def _place_index() -> tuple[dict[str, str], dict[str, Place]]:
    names: dict[str, str] = {}
    places: dict[str, Place] = {}
    for place in Place.objects.all():
        names[place.code] = place.name
        places[place.code] = place
    return names, places


def _standard_ticket(place: Place | None, version: PlaceVersion | None) -> int | None:
    """引用版本的**标准票价**；未知保持 None（不补 0）。"""

    if version is None or version.ticket_cents is None or version.ticket_status != "known":
        return None
    return int(version.ticket_cents)


def _resolve_version(place: Place | None, version_id) -> PlaceVersion | None:
    """按**核算时记录**的资料版本 id 取版本；取不到就返回 None，不回退到最新版本。"""

    if place is None or not version_id:
        return None
    return PlaceVersion.objects.filter(pk=version_id, place=place).first()


def build_projection(
    *,
    title: str,
    summary: str,
    author_nickname: str,
    origin_kind: str,
    dataset_note: str,
    order: list[str],
    origin_code: str,
    depart_sod: int,
    deadline_sod: int,
    used_versions: dict,
    catalog_revision: int,
) -> dict:
    """构造公开投影。

    `used_versions` 必须是**本次核算真正引用**的资料版本。缺失或对不上时**不会**
    退回「取最新版本」——那会把旧核算结论配上新资料，形成混合依据。这种情况直接拒绝，
    由调用方先按最新有效资料重新核算。
    """

    names, places = _place_index()
    unresolved = [
        str(code)
        for code in (order or [])
        if _resolve_version(places.get(str(code)), (used_versions or {}).get(str(code))) is None
    ]
    if unresolved:
        raise InvalidInput(
            "以下景点没有可核对的资料版本依据，不能生成公开内容：" + "、".join(sorted(set(unresolved)))
        )

    stops = []
    total: int | None = 0
    version_dates = []
    for code in order or []:
        place = places.get(str(code))
        version = _resolve_version(place, (used_versions or {}).get(str(code)))
        ticket = _standard_ticket(place, version)
        if ticket is None:
            total = None
        elif total is not None:
            total += ticket
        if version is not None and getattr(version, "source_date", None):
            version_dates.append(str(version.source_date))
        provenance = (version.source_metadata or {}).get("provenance") or {}
        position = provenance.get("position") or {}
        coordinate_status = getattr(place, "coordinate_status", "unknown")
        coordinate_source_url = position.get("source_url") or getattr(place, "coordinate_source_url", "") or ""
        coordinate_source_date = (
            position.get("source_date")
            or str(getattr(place, "coordinate_source_date", "") or "")
        )
        coordinate_system = str(position.get("crs") or "")
        if not coordinate_system and str(position.get("source_kind") or "").startswith(
            ("osm_", "wikidata_", "researcher_preset")
        ):
            coordinate_system = "WGS84"
        if not coordinate_system:
            coordinate_system = "GCJ-02"
        stops.append(
            {
                "code": str(code),
                "name": names.get(str(code), str(code)),
                "standard_ticket_cents": ticket,
                "version_no": getattr(version, "version_no", None),
                "source_name": getattr(version, "source_name", "") or "",
                "source_date": str(getattr(version, "source_date", "") or ""),
                # Only a verified reference coordinate enters the public map payload.
                "latitude": place.latitude if place is not None and coordinate_status == "verified" else None,
                "longitude": place.longitude if place is not None and coordinate_status == "verified" else None,
                "coordinate_status": coordinate_status,
                "coordinate_source_name": getattr(place, "coordinate_source_name", "") or "",
                "coordinate_source_url": coordinate_source_url,
                "coordinate_source_date": str(coordinate_source_date or ""),
                "coordinate_system": coordinate_system,
                "position_role": str(position.get("point_role") or ""),
                "position_note": str(position.get("note") or ""),
                "entrance_verified": position.get("entrance_verified"),
                "synthetic": bool(getattr(place, "is_synthetic", True)),
            }
        )

    origin = places.get(str(origin_code))
    if origin is None:
        raise InvalidInput(f"起点资料缺失：{origin_code}；请先修好公共资料再发布。")
    return {
        "title": str(title)[:80],
        "summary": str(summary)[:2000],
        "author_nickname": str(author_nickname)[:40],
        "origin_kind": str(origin_kind),
        "dataset_note": str(dataset_note)[:120],
        "stops": stops,
        "origin_code": str(origin_code),
        "origin_name": names.get(str(origin_code), str(origin_code)),
        "depart": _hhmm(depart_sod),
        "deadline": _hhmm(deadline_sod),
        "standard_ticket_cents": total,
        "catalog_revision": int(catalog_revision),
        "version_date": max(version_dates) if version_dates else "",
        "source_note": str(dataset_note or "资料来源见景点详情")[:200],
    }


def metadata_projection(
    previous: dict,
    *,
    title: str,
    summary: str,
    author_nickname: str,
    dataset_note: str,
    origin_kind: str,
) -> dict:
    """只改标题/介绍时的新公开版本内容：以**上一个公开版本**为基准替换文本字段。

    公开计划内容（景点顺序、时间、标准票价、资料日期）保持不变，也不重读任何私人数据，
    因此不会把私人计划悄悄同步到公开副本。
    """

    payload = dict(previous or {})
    payload["title"] = str(title)[:80]
    payload["summary"] = str(summary)[:2000]
    payload["author_nickname"] = str(author_nickname)[:40]
    payload["dataset_note"] = str(dataset_note)[:120]
    payload["origin_kind"] = str(origin_kind)
    return payload


def projection_is_safe(payload: dict) -> list[str]:
    """返回投影里出现的**禁止字段**路径（空列表表示安全）；供测试与发布前自检使用。"""

    found: list[str] = []

    def walk(node, path: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                key_text = str(key)
                if key_text in FORBIDDEN_FIELDS:
                    found.append(f"{path}.{key_text}" if path else key_text)
                walk(value, f"{path}.{key_text}" if path else key_text)
        elif isinstance(node, (list, tuple)):
            for index, value in enumerate(node):
                walk(value, f"{path}[{index}]")

    walk(payload, "")
    return found


def public_stops(projection: dict) -> list[StopView]:
    return [
        StopView(
            code=str(item.get("code", "")),
            name=str(item.get("name", "")),
            standard_ticket_cents=item.get("standard_ticket_cents"),
        )
        for item in (projection.get("stops") or [])
    ]
