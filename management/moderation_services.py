"""/manage/routes/ 与 /manage/comments/ 内容审核板块服务。

严守业务与隐私边界：
- 仅读取公开路线摘要、评论正文与行内留痕所需理由/时间，不访问或展开任何私人行程、AI 对话或执行记录；
- 所有下架/隐藏复用 `sharing/services.py` 审计接口并强制 ≤200 字处理理由校验，继续写入 `ReviewLog`。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlencode

from django.core.exceptions import ObjectDoesNotExist
from django.core.paginator import Paginator
from django.db.models import Count, Q

from catalog.models import PlaceReview, ReviewStatus
from planning.errors import DomainError
from sharing import services as sharing_services
from sharing.models import (
    CommentStatus,
    PublicRoute,
    PublicRouteComment,
    PublicStatus,
    ReviewLog,
)

TAB_ROUTES = "routes"
TAB_COMMENTS = "comments"
COMMENT_TAB_ROUTES = "route_comments"
COMMENT_TAB_PLACE_REVIEWS = "place_reviews"

MAX_REVIEW_REASON_LENGTH = 200
DEFAULT_MODERATION_PAGE_SIZE = 20

ROUTE_STATUS_OPTIONS: tuple[tuple[str, str], ...] = (
    ("all", "全部状态"),
    (PublicStatus.PUBLISHED, "已公开"),
    (PublicStatus.HIDDEN, "已被管理员下架"),
    (PublicStatus.WITHDRAWN, "已撤回"),
    (PublicStatus.DELETED, "已删除"),
)
COMMENT_STATUS_OPTIONS: tuple[tuple[str, str], ...] = (
    ("all", "全部状态"),
    (CommentStatus.VISIBLE, "可见"),
    (CommentStatus.HIDDEN, "已被管理员隐藏"),
    (CommentStatus.DELETED, "已删除"),
)

VALID_ROUTE_STATUSES = {key for key, _label in ROUTE_STATUS_OPTIONS}
VALID_COMMENT_STATUSES = {key for key, _label in COMMENT_STATUS_OPTIONS}

ROUTE_STATUS_LABELS: dict[str, str] = {
    PublicStatus.PUBLISHED: "已公开",
    PublicStatus.WITHDRAWN: "已撤回",
    PublicStatus.HIDDEN: "已被管理员下架",
    PublicStatus.DELETED: "已删除",
}
COMMENT_STATUS_LABELS: dict[str, str] = {
    CommentStatus.VISIBLE: "可见",
    CommentStatus.HIDDEN: "已被管理员隐藏",
    CommentStatus.DELETED: "已删除",
}


@dataclass(frozen=True)
class RouteModerationRow:
    """公开路线列表行。"""

    id: int
    title: str
    summary_excerpt: str
    author_display: str
    status: str
    status_label: str
    moderation_reason: str
    moderation_at: datetime | None
    published_at: datetime
    version_no: int | None
    can_takedown: bool
    status_hint: str


@dataclass(frozen=True)
class CommentModerationRow:
    """用户评论列表行。"""

    id: int
    route_id: int
    route_title: str
    body_excerpt: str
    author_display: str
    status: str
    status_label: str
    moderation_reason: str
    moderation_at: datetime | None
    created_at: datetime
    can_hide: bool
    status_hint: str


@dataclass(frozen=True)
class PlaceReviewModerationRow:
    """景点评价列表行。"""

    id: int
    place_code: str
    place_name: str
    body_excerpt: str
    author_display: str
    status: str
    status_label: str
    moderation_reason: str
    moderation_at: datetime | None
    created_at: datetime
    can_hide: bool
    status_hint: str


def _truncate_text(text: str, limit: int) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= limit:
        return clean
    return f"{clean[: limit - 1]}…"


def _safe_user_display(user) -> str:
    if user is None:
        return "未知用户"
    try:
        profile = user.profile
    except ObjectDoesNotExist:
        profile = None
    nickname = (getattr(profile, "nickname", "") or "").strip() if profile is not None else ""
    if nickname:
        return nickname
    return (getattr(user, "username", "") or "").strip() or f"用户 #{user.pk}"


def _latest_review_logs(*, target_type: str, target_ids: list[int]) -> dict[int, tuple[str, datetime]]:
    """批量查询每个审核对象最新一条处理理由与时间（不返回操作人）。"""

    if not target_ids:
        return {}
    latest_by_target: dict[int, tuple[str, datetime]] = {}
    logs = (
        ReviewLog.objects.filter(target_type=target_type, target_id__in=target_ids)
        .order_by("-created_at", "-id")
        .values_list("target_id", "reason", "created_at")
    )
    for target_id, reason, created_at in logs:
        if target_id not in latest_by_target:
            latest_by_target[target_id] = ((reason or "").strip(), created_at)
    return latest_by_target


def _normalize_list_filters(
    *,
    status_filter: str = "all",
    query: str = "",
    valid_statuses: set[str],
) -> tuple[str, str]:
    clean_status = (status_filter or "all").strip().lower()
    if clean_status not in valid_statuses:
        clean_status = "all"
    clean_query = (query or "").strip()
    return clean_status, clean_query


def _build_list_query_string(
    *,
    status_filter: str = "all",
    query: str = "",
    page: int | str | None = None,
    valid_statuses: set[str],
) -> str:
    clean_status, clean_query = _normalize_list_filters(
        status_filter=status_filter,
        query=query,
        valid_statuses=valid_statuses,
    )
    params: list[tuple[str, str]] = []
    if clean_status != "all":
        params.append(("status", clean_status))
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


def build_routes_query_string(
    *,
    status_filter: str = "all",
    query: str = "",
    page: int | str | None = None,
) -> str:
    return _build_list_query_string(
        status_filter=status_filter,
        query=query,
        page=page,
        valid_statuses=VALID_ROUTE_STATUSES,
    )


def normalize_comments_tab(tab: str | None = None) -> str:
    clean = (tab or "").strip().lower()
    if clean == COMMENT_TAB_PLACE_REVIEWS:
        return COMMENT_TAB_PLACE_REVIEWS
    return COMMENT_TAB_ROUTES


def build_comments_query_string(
    *,
    tab: str = COMMENT_TAB_ROUTES,
    status_filter: str = "all",
    query: str = "",
    page: int | str | None = None,
) -> str:
    clean_tab = normalize_comments_tab(tab)
    base = _build_list_query_string(
        status_filter=status_filter,
        query=query,
        page=page,
        valid_statuses=VALID_COMMENT_STATUSES,
    )
    if clean_tab != COMMENT_TAB_PLACE_REVIEWS:
        return base
    prefix = urlencode([("tab", COMMENT_TAB_PLACE_REVIEWS)])
    return f"{prefix}&{base}" if base else prefix


def _build_route_rows(
    *,
    status_filter: str,
    query: str,
    page_number: int | str | None,
    page_size: int,
):
    qs = (
        PublicRoute.objects.select_related("owner", "owner__profile", "latest_version")
        .only(
            "id",
            "title",
            "summary",
            "author_nickname",
            "status",
            "published_at",
            "owner__id",
            "owner__username",
            "owner__profile__nickname",
            "latest_version__version_no",
        )
        .order_by("-published_at", "-id")
    )
    if status_filter != "all":
        qs = qs.filter(status=status_filter)
    if query:
        qs = qs.filter(
            Q(title__icontains=query)
            | Q(summary__icontains=query)
            | Q(author_nickname__icontains=query)
            | Q(owner__username__icontains=query)
        )

    page_obj = Paginator(qs, page_size).get_page(page_number)
    routes = list(page_obj.object_list)
    hidden_ids = [route.pk for route in routes if route.status == PublicStatus.HIDDEN]
    latest_logs = _latest_review_logs(target_type="public_route", target_ids=hidden_ids)

    rows: list[RouteModerationRow] = []
    for route in routes:
        author_display = (route.author_nickname or "").strip() or _safe_user_display(route.owner)
        can_takedown = route.status == PublicStatus.PUBLISHED
        moderation_reason = ""
        moderation_at = None
        if route.status == PublicStatus.HIDDEN:
            status_hint = "已被管理员下架"
            if route.pk in latest_logs:
                moderation_reason, moderation_at = latest_logs[route.pk]
        elif route.status == PublicStatus.WITHDRAWN:
            status_hint = "作者已撤回，当前未公开"
        elif route.status == PublicStatus.DELETED:
            status_hint = "作者已删除"
        else:
            status_hint = ""
        rows.append(
            RouteModerationRow(
                id=route.pk,
                title=route.title,
                summary_excerpt=_truncate_text(route.summary, 80),
                author_display=author_display,
                status=route.status,
                status_label=ROUTE_STATUS_LABELS.get(route.status, route.get_status_display()),
                moderation_reason=moderation_reason,
                moderation_at=moderation_at,
                published_at=route.published_at,
                version_no=route.latest_version.version_no if route.latest_version is not None else None,
                can_takedown=can_takedown,
                status_hint=status_hint,
            )
        )
    return rows, page_obj


def _build_comment_rows(
    *,
    status_filter: str,
    query: str,
    page_number: int | str | None,
    page_size: int,
):
    qs = (
        PublicRouteComment.objects.select_related("public_route", "author", "author__profile")
        .only(
            "id",
            "body",
            "status",
            "hidden_reason",
            "created_at",
            "public_route__id",
            "public_route__title",
            "author__id",
            "author__username",
            "author__profile__nickname",
        )
        .order_by("-created_at", "-id")
    )
    if status_filter != "all":
        qs = qs.filter(status=status_filter)
    if query:
        qs = qs.filter(
            Q(body__icontains=query)
            | Q(public_route__title__icontains=query)
            | Q(author__username__icontains=query)
            | Q(author__profile__nickname__icontains=query)
        )

    page_obj = Paginator(qs, page_size).get_page(page_number)
    comments = list(page_obj.object_list)
    traced_ids = [
        comment.pk
        for comment in comments
        if comment.status in (CommentStatus.HIDDEN, CommentStatus.DELETED)
    ]
    latest_logs = _latest_review_logs(target_type="comment", target_ids=traced_ids)

    rows: list[CommentModerationRow] = []
    for comment in comments:
        can_hide = comment.status == CommentStatus.VISIBLE
        moderation_reason = ""
        moderation_at = None
        if comment.status == CommentStatus.HIDDEN:
            status_hint = "已被管理员隐藏"
            if comment.pk in latest_logs:
                moderation_reason, moderation_at = latest_logs[comment.pk]
            else:
                moderation_reason = (comment.hidden_reason or "").strip()
        elif comment.status == CommentStatus.DELETED:
            status_hint = "已删除"
            if comment.pk in latest_logs:
                moderation_reason, moderation_at = latest_logs[comment.pk]
        else:
            status_hint = ""
        rows.append(
            CommentModerationRow(
                id=comment.pk,
                route_id=comment.public_route_id,
                route_title=comment.public_route.title,
                body_excerpt=_truncate_text(comment.body, 110),
                author_display=_safe_user_display(comment.author),
                status=comment.status,
                status_label=COMMENT_STATUS_LABELS.get(comment.status, comment.get_status_display()),
                moderation_reason=moderation_reason,
                moderation_at=moderation_at,
                created_at=comment.created_at,
                can_hide=can_hide,
                status_hint=status_hint,
            )
        )
    return rows, page_obj


def _build_place_review_rows(
    *,
    status_filter: str,
    query: str,
    page_number: int | str | None,
    page_size: int,
):
    qs = (
        PlaceReview.objects.select_related("place", "author", "author__profile")
        .only(
            "id",
            "body",
            "status",
            "hidden_reason",
            "created_at",
            "place__code",
            "place__name",
            "author__id",
            "author__username",
            "author__profile__nickname",
        )
        .order_by("-created_at", "-id")
    )
    if status_filter != "all":
        qs = qs.filter(status=status_filter)
    if query:
        qs = qs.filter(
            Q(body__icontains=query)
            | Q(place__name__icontains=query)
            | Q(author__username__icontains=query)
            | Q(author__profile__nickname__icontains=query)
        )

    page_obj = Paginator(qs, page_size).get_page(page_number)
    reviews = list(page_obj.object_list)
    traced_ids = [
        item.pk
        for item in reviews
        if item.status in (ReviewStatus.HIDDEN, ReviewStatus.DELETED)
    ]
    latest_logs = _latest_review_logs(target_type="place_review", target_ids=traced_ids)

    rows: list[PlaceReviewModerationRow] = []
    for item in reviews:
        can_hide = item.status == ReviewStatus.VISIBLE
        moderation_reason = ""
        moderation_at = None
        if item.status == ReviewStatus.HIDDEN:
            status_hint = "已被管理员隐藏"
            if item.pk in latest_logs:
                moderation_reason, moderation_at = latest_logs[item.pk]
            else:
                moderation_reason = (item.hidden_reason or "").strip()
        elif item.status == ReviewStatus.DELETED:
            status_hint = "已删除"
            if item.pk in latest_logs:
                moderation_reason, moderation_at = latest_logs[item.pk]
        else:
            status_hint = ""
        rows.append(
            PlaceReviewModerationRow(
                id=item.pk,
                place_code=item.place.code,
                place_name=item.place.name,
                body_excerpt=_truncate_text(item.body, 110),
                author_display=_safe_user_display(item.author),
                status=item.status,
                status_label=COMMENT_STATUS_LABELS.get(item.status, item.get_status_display()),
                moderation_reason=moderation_reason,
                moderation_at=moderation_at,
                created_at=item.created_at,
                can_hide=can_hide,
                status_hint=status_hint,
            )
        )
    return rows, page_obj


def build_routes_context(
    *,
    status_filter: str = "all",
    query: str = "",
    page_number: int | str | None = None,
    page_size: int = DEFAULT_MODERATION_PAGE_SIZE,
) -> dict:
    """构建 /manage/routes/ 公开路线板块上下文。"""

    clean_status, clean_query = _normalize_list_filters(
        status_filter=status_filter,
        query=query,
        valid_statuses=VALID_ROUTE_STATUSES,
    )
    route_stats = PublicRoute.objects.aggregate(
        total=Count("pk"),
        published=Count("pk", filter=Q(status=PublicStatus.PUBLISHED)),
        hidden=Count("pk", filter=Q(status=PublicStatus.HIDDEN)),
    )
    rows, page_obj = _build_route_rows(
        status_filter=clean_status,
        query=clean_query,
        page_number=page_number,
        page_size=page_size,
    )
    return {
        "rows": rows,
        "page_obj": page_obj,
        "current_page": page_obj.number,
        "summary": {
            "routes_total": int(route_stats["total"] or 0),
            "routes_published": int(route_stats["published"] or 0),
            "routes_hidden": int(route_stats["hidden"] or 0),
        },
        "filters": {
            "status": clean_status,
            "query": clean_query,
            "status_options": ROUTE_STATUS_OPTIONS,
            "has_active_filters": bool(clean_query or clean_status != "all"),
        },
        "filter_query": build_routes_query_string(status_filter=clean_status, query=clean_query),
        "max_reason_length": MAX_REVIEW_REASON_LENGTH,
    }


def build_comments_context(
    *,
    tab: str = COMMENT_TAB_ROUTES,
    status_filter: str = "all",
    query: str = "",
    page_number: int | str | None = None,
    page_size: int = DEFAULT_MODERATION_PAGE_SIZE,
) -> dict:
    """构建 /manage/comments/ 用户评论与景点评价审核上下文。"""

    clean_tab = normalize_comments_tab(tab)
    clean_status, clean_query = _normalize_list_filters(
        status_filter=status_filter,
        query=query,
        valid_statuses=VALID_COMMENT_STATUSES,
    )
    comment_stats = PublicRouteComment.objects.aggregate(
        total=Count("pk"),
        visible=Count("pk", filter=Q(status=CommentStatus.VISIBLE)),
        hidden=Count("pk", filter=Q(status=CommentStatus.HIDDEN)),
    )
    review_stats = PlaceReview.objects.aggregate(
        total=Count("pk"),
        visible=Count("pk", filter=Q(status=ReviewStatus.VISIBLE)),
        hidden=Count("pk", filter=Q(status=ReviewStatus.HIDDEN)),
    )
    comment_tabs = [
        {
            "key": COMMENT_TAB_ROUTES,
            "label": "公开路线评论",
            "count": int(comment_stats["total"] or 0),
            "query_string": "",
            "active": clean_tab == COMMENT_TAB_ROUTES,
        },
        {
            "key": COMMENT_TAB_PLACE_REVIEWS,
            "label": "景点评价",
            "count": int(review_stats["total"] or 0),
            "query_string": urlencode([("tab", COMMENT_TAB_PLACE_REVIEWS)]),
            "active": clean_tab == COMMENT_TAB_PLACE_REVIEWS,
        },
    ]

    if clean_tab == COMMENT_TAB_PLACE_REVIEWS:
        rows, page_obj = _build_place_review_rows(
            status_filter=clean_status,
            query=clean_query,
            page_number=page_number,
            page_size=page_size,
        )
    else:
        rows, page_obj = _build_comment_rows(
            status_filter=clean_status,
            query=clean_query,
            page_number=page_number,
            page_size=page_size,
        )

    return {
        "active_tab": clean_tab,
        "is_place_reviews_tab": clean_tab == COMMENT_TAB_PLACE_REVIEWS,
        "comment_tabs": comment_tabs,
        "rows": rows,
        "page_obj": page_obj,
        "current_page": page_obj.number,
        "summary": {
            "comments_total": int(comment_stats["total"] or 0),
            "comments_visible": int(comment_stats["visible"] or 0),
            "comments_hidden": int(comment_stats["hidden"] or 0),
            "reviews_total": int(review_stats["total"] or 0),
            "reviews_visible": int(review_stats["visible"] or 0),
            "reviews_hidden": int(review_stats["hidden"] or 0),
        },
        "filters": {
            "status": clean_status,
            "query": clean_query,
            "status_options": COMMENT_STATUS_OPTIONS,
            "has_active_filters": bool(clean_query or clean_status != "all"),
        },
        "filter_query": build_comments_query_string(
            tab=clean_tab,
            status_filter=clean_status,
            query=clean_query,
        ),
        "max_reason_length": MAX_REVIEW_REASON_LENGTH,
    }


def _validate_moderation_input(
    *,
    target_id: int | str,
    reason: str,
    empty_reason_message: str,
) -> tuple[int | None, str, str]:
    try:
        pk = int(str(target_id).strip())
    except (TypeError, ValueError):
        return None, "", "无效的审核对象标识。"
    if pk <= 0:
        return None, "", "无效的审核对象标识。"

    clean_reason = str(reason or "").strip()
    if not clean_reason:
        return None, "", empty_reason_message
    if len(clean_reason) > MAX_REVIEW_REASON_LENGTH:
        return None, "", f"处理理由最多填写 {MAX_REVIEW_REASON_LENGTH} 个字。"
    return pk, clean_reason, ""


def moderate_route(
    *,
    actor,
    action: str,
    target_id: int | str,
    reason: str,
) -> tuple[bool, str]:
    """执行公开路线下架操作，校验理由长度并记录处理理由与时间。"""

    if (action or "").strip() != "takedown_route":
        return False, "不支持的审核操作。"

    pk, clean_reason, err = _validate_moderation_input(
        target_id=target_id,
        reason=reason,
        empty_reason_message="请填写下架理由。",
    )
    if pk is None:
        return False, err

    route = PublicRoute.objects.filter(pk=pk).first()
    if route is None:
        return False, "未找到对应的公开路线。"
    if route.status == PublicStatus.HIDDEN:
        return False, "该公开路线当前已是下架状态，无需重复下架。"
    if route.status == PublicStatus.DELETED:
        return False, "已删除的公开路线不能再下架。"
    try:
        sharing_services.review_takedown_route(actor=actor, route=route, reason=clean_reason)
    except DomainError as exc:
        return False, exc.message
    return True, f"已下架公开路线「{route.title}」，已记录处理理由与时间。"


def moderate_comment(
    *,
    actor,
    action: str,
    target_id: int | str,
    reason: str,
) -> tuple[bool, str]:
    """执行用户评论隐藏操作，校验理由长度并记录处理理由与时间。"""

    if (action or "").strip() != "hide_comment":
        return False, "不支持的审核操作。"

    pk, clean_reason, err = _validate_moderation_input(
        target_id=target_id,
        reason=reason,
        empty_reason_message="请填写处理理由。",
    )
    if pk is None:
        return False, err

    comment = PublicRouteComment.objects.filter(pk=pk).first()
    if comment is None:
        return False, "未找到对应的用户评论。"
    if comment.status == CommentStatus.HIDDEN:
        return False, "该评论当前已是隐藏状态，无需重复隐藏。"
    if comment.status == CommentStatus.DELETED:
        return False, "已删除的评论无需再隐藏。"

    try:
        sharing_services.review_hide_comment(
            actor=actor,
            comment=comment,
            reason=clean_reason,
            delete=False,
        )
    except DomainError as exc:
        return False, exc.message
    return True, f"已隐藏评论 #{comment.pk}，已记录处理理由与时间。"


def moderate_place_review(
    *,
    actor,
    action: str,
    target_id: int | str,
    reason: str,
) -> tuple[bool, str]:
    """执行景点评价隐藏操作，校验理由长度并记录处理理由与时间。"""

    if (action or "").strip() != "hide_place_review":
        return False, "不支持的审核操作。"

    pk, clean_reason, err = _validate_moderation_input(
        target_id=target_id,
        reason=reason,
        empty_reason_message="请填写处理理由。",
    )
    if pk is None:
        return False, err

    review = PlaceReview.objects.filter(pk=pk).first()
    if review is None:
        return False, "未找到对应的景点评价。"
    if review.status == ReviewStatus.HIDDEN:
        return False, "该评价当前已是隐藏状态，无需重复隐藏。"
    if review.status == ReviewStatus.DELETED:
        return False, "已删除的评价无需再隐藏。"

    try:
        sharing_services.review_hide_place_review(
            actor=actor,
            review=review,
            reason=clean_reason,
        )
    except DomainError as exc:
        return False, exc.message
    return True, f"已隐藏景点评价 #{review.pk}，已记录处理理由与时间。"
