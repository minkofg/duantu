"""/manage/places/ 景点与预设起点精简维护服务（严守不可变版本与 catalog_maintenance 协议）。"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
import re
from urllib.parse import urlencode
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Max, Prefetch, Q
from django.utils import timezone

from catalog import maintenance
from catalog.models import (
    DurationSourceKind,
    Place,
    PlaceKind,
    PlaceVersion,
    Tag,
    ValueStatus,
    VerificationStatus,
    set_place_tags,
)

DEFAULT_PLACES_PAGE_SIZE = 20
MAX_TICKET_YUAN = Decimal("100000.00")
MAX_VISIT_MINUTES = 1440
SOD_MAX = 86400

KIND_FILTER_OPTIONS: tuple[tuple[str, str], ...] = (
    ("all", "全部"),
    (PlaceKind.ATTRACTION, "景点"),
    (PlaceKind.ORIGIN, "预设起点"),
)
VALID_KIND_FILTERS = {key for key, _label in KIND_FILTER_OPTIONS}
TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")


@dataclass(frozen=True)
class PlaceListRow:
    """精简景点列表行，对应 5 列展示。"""

    id: int
    code: str
    name: str
    kind: str
    kind_label: str
    reference_summary: str
    is_enabled: bool
    status_label: str
    updated_at: datetime
    latest_version_no: int | None
    tags: tuple[str, ...]


def normalize_place_filters(*, kind_filter: str = "all", query: str = "") -> tuple[str, str]:
    clean_kind = (kind_filter or "all").strip().lower()
    if clean_kind not in VALID_KIND_FILTERS:
        clean_kind = "all"
    clean_query = (query or "").strip()
    return clean_kind, clean_query


def build_places_query_string(
    *,
    kind_filter: str = "all",
    query: str = "",
    page: int | str | None = None,
) -> str:
    clean_kind, clean_query = normalize_place_filters(kind_filter=kind_filter, query=query)
    params: list[tuple[str, str]] = []
    if clean_kind != "all":
        params.append(("kind", clean_kind))
    if clean_query:
        params.append(("q", clean_query))
    if page is not None:
        try:
            page_num = int(page)
        except (TypeError, ValueError):
            page_num = 1
        if page_num > 1:
            params.append(("page", str(page_num)))
    return urlencode(params)


def _format_ticket_summary(version: PlaceVersion | None) -> str:
    if version is None:
        return "门票未登记"
    if version.ticket_status == ValueStatus.KNOWN and version.ticket_cents is not None:
        return f"¥{version.ticket_cents / 100:.2f}"
    if version.ticket_status == ValueStatus.NOT_APPLICABLE:
        return "门票不适用"
    return "门票未知"


def _format_duration_summary(version: PlaceVersion | None) -> str:
    if version is None:
        return "时长未登记"
    if version.duration_status == ValueStatus.KNOWN and version.visit_duration_seconds is not None:
        total = int(version.visit_duration_seconds)
        if total % 60 == 0:
            return f"{total // 60} 分钟"
        return f"{total // 60} 分 {total % 60} 秒"
    if version.duration_status == ValueStatus.NOT_APPLICABLE:
        return "时长不适用"
    return "时长未知"


def format_reference_summary(place: Place, version: PlaceVersion | None) -> str:
    if version is None:
        return "资料未登记"
    if (
        place.kind == PlaceKind.ORIGIN
        and version.ticket_status in (ValueStatus.NOT_APPLICABLE, ValueStatus.UNKNOWN)
        and version.duration_status in (ValueStatus.NOT_APPLICABLE, ValueStatus.UNKNOWN)
    ):
        if (
            version.ticket_status == ValueStatus.NOT_APPLICABLE
            and version.duration_status == ValueStatus.NOT_APPLICABLE
        ):
            return "不适用"
    return f"{_format_ticket_summary(version)} · {_format_duration_summary(version)}"


def build_places_context(
    *,
    kind_filter: str = "all",
    query: str = "",
    page_number: int | str | None = None,
    page_size: int = DEFAULT_PLACES_PAGE_SIZE,
) -> dict:
    """构建精简景点列表上下文，默认并强制过滤掉合成测试数据（is_synthetic=False）。"""

    clean_kind, clean_query = normalize_place_filters(kind_filter=kind_filter, query=query)

    base_qs = Place.objects.filter(is_synthetic=False)
    summary = base_qs.aggregate(
        total_count=Count("pk"),
        attraction_count=Count("pk", filter=Q(kind=PlaceKind.ATTRACTION)),
        origin_count=Count("pk", filter=Q(kind=PlaceKind.ORIGIN)),
        enabled_count=Count("pk", filter=Q(is_enabled=True)),
    )

    filtered_qs = base_qs.prefetch_related(
        "tags",
        Prefetch(
            "versions",
            queryset=PlaceVersion.objects.order_by("-version_no"),
            to_attr="prefetched_versions",
        ),
    )
    if clean_kind != "all":
        filtered_qs = filtered_qs.filter(kind=clean_kind)
    if clean_query:
        filtered_qs = filtered_qs.filter(name__icontains=clean_query)

    filtered_qs = filtered_qs.order_by("kind", "-updated_at", "code")
    page_obj = Paginator(filtered_qs, page_size).get_page(page_number)

    rows: list[PlaceListRow] = []
    for place in page_obj.object_list:
        versions = getattr(place, "prefetched_versions", None)
        latest = versions[0] if versions else place.latest_version()
        rows.append(
            PlaceListRow(
                id=place.pk,
                code=place.code,
                name=place.name,
                kind=place.kind,
                kind_label="预设起点" if place.kind == PlaceKind.ORIGIN else "景点",
                reference_summary=format_reference_summary(place, latest),
                is_enabled=bool(place.is_enabled),
                status_label="已启用" if place.is_enabled else "已停用",
                updated_at=place.updated_at,
                latest_version_no=latest.version_no if latest is not None else None,
                tags=tuple(tag.name for tag in place.tags.all()),
            )
        )

    tab_counts = {
        "all": int(summary["total_count"] or 0),
        PlaceKind.ATTRACTION: int(summary["attraction_count"] or 0),
        PlaceKind.ORIGIN: int(summary["origin_count"] or 0),
    }
    kind_tabs = [
        {
            "key": key,
            "label": label,
            "count": tab_counts[key],
            "active": clean_kind == key,
            "query_string": build_places_query_string(kind_filter=key, query=clean_query),
        }
        for key, label in KIND_FILTER_OPTIONS
    ]

    return {
        "rows": rows,
        "page_obj": page_obj,
        "summary": {
            "total_count": int(summary["total_count"] or 0),
            "attraction_count": int(summary["attraction_count"] or 0),
            "origin_count": int(summary["origin_count"] or 0),
            "enabled_count": int(summary["enabled_count"] or 0),
        },
        "kind_tabs": kind_tabs,
        "filters": {
            "kind": clean_kind,
            "query": clean_query,
            "has_active_filters": bool(clean_query or clean_kind != "all"),
        },
        "filter_query": build_places_query_string(kind_filter=clean_kind, query=clean_query),
        "current_page": page_obj.number,
    }


def toggle_place_enabled(*, place_id: int | str, action: str) -> tuple[bool, str]:
    """列表页一键启用/停用真实节点，走 catalog_maintenance() 协议。"""

    if action not in {"enable", "disable"}:
        return False, "不支持的景点操作。"
    try:
        pk = int(str(place_id).strip())
    except (TypeError, ValueError):
        return False, "无效的节点标识。"
    if pk <= 0:
        return False, "无效的节点标识。"

    want_enabled = action == "enable"
    with transaction.atomic(), maintenance.catalog_maintenance():
        place = Place.objects.select_for_update().filter(pk=pk, is_synthetic=False).first()
        if place is None:
            return False, "未找到对应的真实景点或预设起点。"
        if place.is_enabled == want_enabled:
            state_text = "启用" if want_enabled else "停用"
            return True, f"「{place.name}」当前已处于{state_text}状态，未发生变更。"
        place.is_enabled = want_enabled
        place.save()

    action_label = "启用" if want_enabled else "停用"
    return True, f"已{action_label}「{place.name}」。"


def _sod_to_hhmm(sod: int) -> str:
    hours = sod // 3600
    minutes = (sod % 3600) // 60
    seconds = sod % 60
    if seconds:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{hours:02d}:{minutes:02d}"


def _parse_time_to_sod(raw: str) -> int | None:
    text = (raw or "").strip()
    if not text:
        return None
    match = TIME_RE.match(text)
    if not match:
        raise ValueError("时间格式须为 HH:MM。")
    hour = int(match.group(1))
    minute = int(match.group(2))
    second = int(match.group(3) or 0)
    if hour > 23 or minute > 59 or second > 59:
        raise ValueError("时间必须在 00:00 到 23:59 之间。")
    sod = hour * 3600 + minute * 60 + second
    if not 0 <= sod < SOD_MAX:
        raise ValueError("时间必须在 00:00 到 23:59 之间。")
    return sod


def _parse_open_window_pairs(starts: list[str], ends: list[str]) -> tuple[list[list[int]], list[dict[str, str]], list[str]]:
    errors: list[str] = []
    windows: list[list[int]] = []
    rows: list[dict[str, str]] = []
    length = max(len(starts), len(ends))

    for index in range(length):
        s_raw = (starts[index] if index < len(starts) else "").strip()
        e_raw = (ends[index] if index < len(ends) else "").strip()
        if not s_raw and not e_raw:
            continue
        rows.append({"start": s_raw, "end": e_raw})
        if not s_raw or not e_raw:
            errors.append(f"第 {len(rows)} 个开放时间段请同时填写开始与结束时间。")
            continue
        try:
            start_sod = _parse_time_to_sod(s_raw)
            end_sod = _parse_time_to_sod(e_raw)
        except ValueError as exc:
            errors.append(f"第 {len(rows)} 个开放时间段{exc}")
            continue
        assert start_sod is not None and end_sod is not None
        if start_sod >= end_sod:
            errors.append(f"第 {len(rows)} 个开放时间段的结束时间必须晚于开始时间。")
            continue
        windows.append([start_sod, end_sod])

    if not rows:
        rows = [{"start": "", "end": ""}]
    return windows, rows, errors


def _generate_place_code(kind: str) -> str:
    prefix = "CS-MANAGE-O-" if kind == PlaceKind.ORIGIN else "CS-MANAGE-A-"
    while True:
        candidate = f"{prefix}{uuid4().hex[:8].upper()}"
        if not Place.objects.filter(code=candidate).exists():
            return candidate


def build_place_form_context(*, place: Place | None = None, post_data=None) -> dict:
    """构建一步新增 / 快捷更新单页表单上下文。"""

    latest = place.latest_version() if place is not None else None
    kind_locked = bool(place is not None and place.is_referenced())
    active_tags = list(Tag.objects.filter(is_active=True).order_by("slug"))

    if post_data is not None:
        selected_tag_ids = []
        for raw_id in post_data.getlist("tags"):
            try:
                selected_tag_ids.append(int(raw_id))
            except (TypeError, ValueError):
                continue
        starts = list(post_data.getlist("window_start"))
        ends = list(post_data.getlist("window_end"))
        _parsed, window_rows, _errs = _parse_open_window_pairs(starts, ends)
        form_values = {
            "name": (post_data.get("name") or "").strip(),
            "kind": place.kind if kind_locked and place is not None else (post_data.get("kind") or PlaceKind.ATTRACTION),
            "ticket_yuan": (post_data.get("ticket_yuan") or "").strip(),
            "visit_duration_minutes": (post_data.get("visit_duration_minutes") or "").strip(),
            "is_enabled": post_data.get("is_enabled") in {"on", "true", "1", "yes"},
            "selected_tag_ids": set(selected_tag_ids),
            "window_rows": window_rows,
        }
    elif place is not None:
        ticket_yuan = ""
        if latest is not None and latest.ticket_status == ValueStatus.KNOWN and latest.ticket_cents is not None:
            ticket_yuan = f"{latest.ticket_cents / 100:.2f}"
        duration_minutes = ""
        if latest is not None and latest.duration_status == ValueStatus.KNOWN and latest.visit_duration_seconds is not None:
            duration_minutes = str(round(latest.visit_duration_seconds / 60))
        window_rows = []
        if latest is not None and latest.window_status == ValueStatus.KNOWN and latest.open_windows:
            for pair in latest.open_windows:
                if isinstance(pair, (list, tuple)) and len(pair) == 2:
                    window_rows.append(
                        {"start": _sod_to_hhmm(int(pair[0])), "end": _sod_to_hhmm(int(pair[1]))}
                    )
        if not window_rows:
            window_rows = [{"start": "", "end": ""}]
        form_values = {
            "name": place.name,
            "kind": place.kind,
            "ticket_yuan": ticket_yuan,
            "visit_duration_minutes": duration_minutes,
            "is_enabled": bool(place.is_enabled),
            "selected_tag_ids": set(place.tags.values_list("pk", flat=True)),
            "window_rows": window_rows,
        }
    else:
        form_values = {
            "name": "",
            "kind": PlaceKind.ATTRACTION,
            "ticket_yuan": "0.00",
            "visit_duration_minutes": "60",
            "is_enabled": True,
            "selected_tag_ids": set(),
            "window_rows": [{"start": "", "end": ""}],
        }

    return {
        "is_create": place is None,
        "place": place,
        "latest_version": latest,
        "kind_locked": kind_locked,
        "kind_choices": PlaceKind.choices,
        "available_tags": active_tags,
        "form_values": form_values,
    }


def _parse_ticket_field(raw_yuan: str, *, kind: str, latest: PlaceVersion | None) -> tuple[str, int | None, str | None]:
    if not raw_yuan:
        if kind == PlaceKind.ORIGIN:
            return ValueStatus.NOT_APPLICABLE, None, None
        if latest is not None and latest.ticket_status in {ValueStatus.UNKNOWN, ValueStatus.NOT_APPLICABLE}:
            return latest.ticket_status, None, None
        return "", None, "请填写参考门票（元），免费景点请填写 0。"

    try:
        amount = Decimal(raw_yuan)
    except InvalidOperation:
        return "", None, "参考门票（元）格式无效，请输入非负数字（例如 40.50）。"
    if not amount.is_finite() or amount < 0:
        return "", None, "参考门票（元）不能为负数。"
    if amount > MAX_TICKET_YUAN:
        return "", None, f"参考门票（元）不能超过 {MAX_TICKET_YUAN} 元。"
    if amount.as_tuple().exponent < -2:
        return "", None, "参考门票（元）最多保留两位小数。"

    cents = int((amount * 100).to_integral_value())
    return ValueStatus.KNOWN, cents, None


def _parse_duration_field(
    raw_minutes: str, *, kind: str, latest: PlaceVersion | None
) -> tuple[str, int | None, str, str | None]:
    if not raw_minutes:
        if kind == PlaceKind.ORIGIN:
            return ValueStatus.NOT_APPLICABLE, None, DurationSourceKind.UNKNOWN, None
        if latest is not None and latest.duration_status in {ValueStatus.UNKNOWN, ValueStatus.NOT_APPLICABLE}:
            return latest.duration_status, None, DurationSourceKind.UNKNOWN, None
        return "", None, DurationSourceKind.UNKNOWN, "请填写建议游玩分钟数（整数）。"

    if not re.fullmatch(r"\d+", raw_minutes):
        return "", None, DurationSourceKind.UNKNOWN, "游玩分钟数必须是大于等于 0 的整数。"
    minutes = int(raw_minutes)
    if minutes > MAX_VISIT_MINUTES:
        return "", None, DurationSourceKind.UNKNOWN, f"游玩分钟数不能超过 {MAX_VISIT_MINUTES} 分钟。"

    seconds = minutes * 60
    if (
        latest is not None
        and latest.duration_status == ValueStatus.KNOWN
        and latest.visit_duration_seconds == seconds
        and latest.duration_source_kind != DurationSourceKind.UNKNOWN
    ):
        source_kind = latest.duration_source_kind
    else:
        source_kind = DurationSourceKind.ENGINEERING_PARAMETER
    return ValueStatus.KNOWN, seconds, source_kind, None


def save_place_from_form(*, place: Place | None, post_data) -> tuple[bool, Place | None, list[str]]:
    """校验并保存单页表单，创建/新增不可变 PlaceVersion 并在真实变更时推进 revision。"""

    is_create = place is None
    latest_before = place.latest_version() if place is not None else None
    kind_locked = bool(place is not None and place.is_referenced())

    errors: list[str] = []
    name = (post_data.get("name") or "").strip()
    if not name:
        errors.append("请填写景点或起点名称。")
    elif len(name) > 80:
        errors.append("名称长度不能超过 80 个字符。")

    submitted_kind = (post_data.get("kind") or "").strip()
    if kind_locked and place is not None:
        if submitted_kind and submitted_kind != place.kind:
            errors.append("该节点已被行程或计划引用，不能变更类型。")
        kind = place.kind
    else:
        if submitted_kind not in {PlaceKind.ATTRACTION, PlaceKind.ORIGIN}:
            errors.append("请选择有效的节点类型（景点或预设起点）。")
            kind = PlaceKind.ATTRACTION
        else:
            kind = submitted_kind

    ticket_status, ticket_cents, ticket_err = _parse_ticket_field(
        (post_data.get("ticket_yuan") or "").strip(), kind=kind, latest=latest_before
    )
    if ticket_err:
        errors.append(ticket_err)

    duration_status, duration_seconds, duration_source_kind, duration_err = _parse_duration_field(
        (post_data.get("visit_duration_minutes") or "").strip(), kind=kind, latest=latest_before
    )
    if duration_err:
        errors.append(duration_err)

    open_windows, _window_rows, window_errors = _parse_open_window_pairs(
        list(post_data.getlist("window_start")),
        list(post_data.getlist("window_end")),
    )
    errors.extend(window_errors)

    raw_tag_ids = [item.strip() for item in post_data.getlist("tags") if item.strip()]
    parsed_tag_ids: list[int] = []
    for raw_id in raw_tag_ids:
        if not raw_id.isdigit():
            errors.append("包含无效的兴趣标签选项。")
            break
        parsed_tag_ids.append(int(raw_id))

    selected_tags = list(Tag.objects.filter(pk__in=parsed_tag_ids, is_active=True).order_by("slug"))
    if len(selected_tags) != len(set(parsed_tag_ids)):
        errors.append("部分所选兴趣标签不存在或已停用。")

    is_enabled = post_data.get("is_enabled") in {"on", "true", "1", "yes"}

    if errors:
        return False, place, errors

    if open_windows:
        window_status = ValueStatus.KNOWN
    elif kind == PlaceKind.ORIGIN:
        window_status = (
            latest_before.window_status
            if latest_before is not None and latest_before.window_status in {ValueStatus.UNKNOWN, ValueStatus.NOT_APPLICABLE}
            else ValueStatus.NOT_APPLICABLE
        )
    else:
        window_status = ValueStatus.UNKNOWN

    try:
        with transaction.atomic(), maintenance.catalog_maintenance():
            if is_create:
                created_place = Place.objects.create(
                    code=_generate_place_code(kind),
                    name=name,
                    kind=kind,
                    is_enabled=is_enabled,
                    is_synthetic=False,
                    verification_status=VerificationStatus.PENDING,
                    planning_allowed=False,
                )
                set_place_tags(created_place, selected_tags)
                new_version = PlaceVersion.objects.create(
                    place=created_place,
                    version_no=1,
                    ticket_status=ticket_status,
                    ticket_cents=ticket_cents,
                    duration_status=duration_status,
                    visit_duration_seconds=duration_seconds,
                    duration_source_kind=duration_source_kind,
                    window_status=window_status,
                    open_windows=open_windows,
                    requires_reservation=False,
                    requires_reservation_status=ValueStatus.UNKNOWN,
                    rest_allowed=False,
                    rest_allowed_status=(
                        ValueStatus.NOT_APPLICABLE if kind == PlaceKind.ORIGIN else ValueStatus.UNKNOWN
                    ),
                    source_name="管理端手动录入",
                    source_date=timezone.localdate(),
                )
                return True, created_place, [f"已新增「{created_place.name}」，并生成资料版本 v{new_version.version_no}。"]

            assert place is not None
            locked_place = Place.objects.select_for_update().get(pk=place.pk, is_synthetic=False)
            latest = locked_place.latest_version()

            place_changed = (
                locked_place.name != name
                or locked_place.kind != kind
                or locked_place.is_enabled != is_enabled
            )
            current_tag_ids = sorted(locked_place.tags.values_list("pk", flat=True))
            desired_tag_ids = sorted(tag.pk for tag in selected_tags)
            tags_changed = current_tag_ids != desired_tag_ids
            version_changed = (
                latest is None
                or latest.ticket_status != ticket_status
                or latest.ticket_cents != ticket_cents
                or latest.duration_status != duration_status
                or latest.visit_duration_seconds != duration_seconds
                or latest.duration_source_kind != duration_source_kind
                or latest.window_status != window_status
                or list(latest.open_windows or []) != list(open_windows)
            )

            if not (place_changed or tags_changed or version_changed):
                return True, locked_place, ["未检测到内容变更，已保留当前资料与版本。"]

            if place_changed:
                locked_place.name = name
                locked_place.kind = kind
                locked_place.is_enabled = is_enabled
                locked_place.save()

            if tags_changed:
                set_place_tags(locked_place, selected_tags)

            if version_changed:
                max_no = locked_place.versions.aggregate(max_no=Max("version_no"))["max_no"] or 0
                new_version = PlaceVersion.objects.create(
                    place=locked_place,
                    version_no=max_no + 1,
                    source_metadata=deepcopy(latest.source_metadata) if latest is not None else {},
                    ticket_status=ticket_status,
                    ticket_cents=ticket_cents,
                    duration_status=duration_status,
                    visit_duration_seconds=duration_seconds,
                    duration_source_kind=duration_source_kind,
                    window_status=window_status,
                    open_windows=open_windows,
                    requires_reservation=latest.requires_reservation if latest is not None else False,
                    requires_reservation_status=(
                        latest.requires_reservation_status if latest is not None else ValueStatus.UNKNOWN
                    ),
                    rest_allowed=latest.rest_allowed if latest is not None else False,
                    rest_allowed_status=(
                        latest.rest_allowed_status
                        if latest is not None
                        else (ValueStatus.NOT_APPLICABLE if kind == PlaceKind.ORIGIN else ValueStatus.UNKNOWN)
                    ),
                    closure_rules=deepcopy(latest.closure_rules) if latest is not None else {},
                    last_entry_sod=latest.last_entry_sod if latest is not None else None,
                    entry_window_start_sod=latest.entry_window_start_sod if latest is not None else None,
                    entry_window_end_sod=latest.entry_window_end_sod if latest is not None else None,
                    source_name=(latest.source_name if latest is not None and latest.source_name else "管理端快捷更新"),
                    source_note=latest.source_note if latest is not None else "",
                    source_date=timezone.localdate(),
                )
                return True, locked_place, [
                    f"已保存「{locked_place.name}」的新资料版本 v{new_version.version_no}（历史引用版本不受影响）。"
                ]

            return True, locked_place, [f"已更新「{locked_place.name}」的基础信息与标签。"]
    except ValidationError as exc:
        return False, place, list(exc.messages)
