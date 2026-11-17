"""/manage/moderation/ 内容审核合并工作台服务（路线审核、评论审核与审核日志）。

严守业务与隐私边界：
- 仅读取公开路线摘要、评论正文与审核日志，不访问或展开任何私人行程、AI 对话或执行记录；
- 所有下架/隐藏/逻辑删除复用 `sharing/services.py` 审计接口并强制 ≤200 字审核理由校验。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlencode

from django.core.exceptions import ObjectDoesNotExist
from django.core.paginator import Paginator
from django.db.models import Count, Q

from planning.errors import DomainError
from sharing import services as sharing_services
from sharing.models import (
    CommentStatus,
    PublicRoute,
    PublicRouteComment,
    PublicStatus,
    ReviewAction,
    ReviewLog,
)

TAB_ROUTES = "routes"
TAB_COMMENTS = "comments"
VALID_TABS = {TAB_ROUTES, TAB_COMMENTS}

MAX_REVIEW_REASON_LENGTH = 200
DEFAULT_MODERATION_PAGE_SIZE = 20
DEFAULT_LOG_DRAWER_LIMIT = 50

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
    """公开路线审核列表行。"""

    id: int
    title: str
    summary_excerpt: str
    author_display: str
    status: str
    status_label: str
    published_at: datetime
    version_no: int | None
    can_takedown: bool
    status_hint: str


@dataclass(frozen=True)
class CommentModerationRow:
    """用户评论审核列表行。"""

    id: int
    route_id: int
    route_title: str
    body_excerpt: str
    author_display: str
    status: str
    status_label: str
    hidden_reason: str
    created_at: datetime
    can_hide: bool
    can_delete: bool
    status_hint: str


@dataclass(frozen=True)
class ReviewLogRow:
    """审核日志抽屉行。"""

    id: int
    action: str
    action_label: str
    target_type: str
    target_type_label: str
    target_id: int
    target_summary: str
    before_label: str
    after_label: str
    reason: str
    actor_username: str
    created_at: datetime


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


def normalize_moderation_filters(
    *,
    tab: str = TAB_ROUTES,
    status_filter: str = "all",
    query: str = "",
) -> tuple[str, str, str]:
    clean_tab = (tab or TAB_ROUTES).strip().lower()
    if clean_tab not in VALID_TABS:
        clean_tab = TAB_ROUTES

    valid_statuses = {
        key for key, _label in (ROUTE_STATUS_OPTIONS if clean_tab == TAB_ROUTES else COMMENT_STATUS_OPTIONS)
    }
    clean_status = (status_filter or "all").strip().lower()
    if clean_status not in valid_statuses:
        clean_status = "all"

    clean_query = (query or "").strip()
    return clean_tab, clean_status, clean_query


def build_moderation_query_string(
    *,
    tab: str = TAB_ROUTES,
    status_filter: str = "all",
    query: str = "",
    page: int | str | None = None,
) -> str:
    clean_tab, clean_status, clean_query = normalize_moderation_filters(
        tab=tab, status_filter=status_filter, query=query
    )
    params: list[tuple[str, str]] = []
    if clean_tab != TAB_ROUTES:
        params.append(("tab", clean_tab))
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
    rows: list[RouteModerationRow] = []
    for route in page_obj.object_list:
        author_display = (route.author_nickname or "").strip() or _safe_user_display(route.owner)
        can_takedown = route.status == PublicStatus.PUBLISHED
        if route.status == PublicStatus.HIDDEN:
            status_hint = "已被管理员下架"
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
    rows: list[CommentModerationRow] = []
    for comment in page_obj.object_list:
        can_hide = comment.status == CommentStatus.VISIBLE
        can_delete = comment.status in (CommentStatus.VISIBLE, CommentStatus.HIDDEN)
        if comment.status == CommentStatus.DELETED:
            status_hint = "已删除"
        elif comment.status == CommentStatus.HIDDEN:
            status_hint = "已隐藏（可进一步逻辑删除）"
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
                hidden_reason=(comment.hidden_reason or "").strip(),
                created_at=comment.created_at,
                can_hide=can_hide,
                can_delete=can_delete,
                status_hint=status_hint,
            )
        )
    return rows, page_obj


def _build_review_log_rows(*, limit: int = DEFAULT_LOG_DRAWER_LIMIT) -> tuple[list[ReviewLogRow], int]:
    total_count = ReviewLog.objects.count()
    logs = list(
        sharing_services.review_logs(limit=limit)
        .select_related("actor")
        .only(
            "id",
            "target_type",
            "target_id",
            "action",
            "reason",
            "before_status",
            "after_status",
            "created_at",
            "actor__id",
            "actor__username",
        )
    )
    route_ids = [log.target_id for log in logs if log.target_type == "public_route"]
    comment_ids = [log.target_id for log in logs if log.target_type == "comment"]

    route_titles = (
        dict(PublicRoute.objects.filter(pk__in=route_ids).values_list("id", "title"))
        if route_ids
        else {}
    )
    comment_info = (
        {
            row["id"]: (row["body"], row["public_route__title"])
            for row in PublicRouteComment.objects.filter(pk__in=comment_ids).values(
                "id", "body", "public_route__title"
            )
        }
        if comment_ids
        else {}
    )

    rows: list[ReviewLogRow] = []
    for log in logs:
        if log.target_type == "public_route":
            type_label = "公开路线"
            title = route_titles.get(log.target_id)
            target_summary = f"{title}" if title else f"公开路线 #{log.target_id}"
            status_map = ROUTE_STATUS_LABELS
        else:
            type_label = "用户评论"
            pair = comment_info.get(log.target_id)
            if pair is not None:
                body_text, route_title = pair
                target_summary = f"「{_truncate_text(body_text, 36)}」（{route_title}）"
            else:
                target_summary = f"评论 #{log.target_id}"
            status_map = COMMENT_STATUS_LABELS

        rows.append(
            ReviewLogRow(
                id=log.pk,
                action=log.action,
                action_label=log.get_action_display(),
                target_type=log.target_type,
                target_type_label=type_label,
                target_id=log.target_id,
                target_summary=target_summary,
                before_label=status_map.get(log.before_status, log.before_status or "未知"),
                after_label=status_map.get(log.after_status, log.after_status or "未知"),
                reason=log.reason,
                actor_username=log.actor.username if log.actor_id else "系统",
                created_at=log.created_at,
            )
        )
    return rows, total_count


def build_moderation_context(
    *,
    tab: str = TAB_ROUTES,
    status_filter: str = "all",
    query: str = "",
    page_number: int | str | None = None,
    page_size: int = DEFAULT_MODERATION_PAGE_SIZE,
) -> dict:
    """构建 /manage/moderation/ 合并工作台上下文。"""

    clean_tab, clean_status, clean_query = normalize_moderation_filters(
        tab=tab, status_filter=status_filter, query=query
    )

    route_stats = PublicRoute.objects.aggregate(
        total=Count("pk"),
        published=Count("pk", filter=Q(status=PublicStatus.PUBLISHED)),
        hidden=Count("pk", filter=Q(status=PublicStatus.HIDDEN)),
    )
    comment_stats = PublicRouteComment.objects.aggregate(
        total=Count("pk"),
        visible=Count("pk", filter=Q(status=CommentStatus.VISIBLE)),
        hidden=Count("pk", filter=Q(status=CommentStatus.HIDDEN)),
    )

    if clean_tab == TAB_COMMENTS:
        rows, page_obj = _build_comment_rows(
            status_filter=clean_status,
            query=clean_query,
            page_number=page_number,
            page_size=page_size,
        )
        status_options = COMMENT_STATUS_OPTIONS
    else:
        rows, page_obj = _build_route_rows(
            status_filter=clean_status,
            query=clean_query,
            page_number=page_number,
            page_size=page_size,
        )
        status_options = ROUTE_STATUS_OPTIONS

    log_rows, logs_total_count = _build_review_log_rows()

    tabs = (
        {
            "key": TAB_ROUTES,
            "label": "公开路线",
            "count": int(route_stats["total"] or 0),
            "active": clean_tab == TAB_ROUTES,
            "query_string": build_moderation_query_string(tab=TAB_ROUTES),
        },
        {
            "key": TAB_COMMENTS,
            "label": "用户评论",
            "count": int(comment_stats["total"] or 0),
            "active": clean_tab == TAB_COMMENTS,
            "query_string": build_moderation_query_string(tab=TAB_COMMENTS),
        },
    )

    return {
        "active_tab": clean_tab,
        "tabs": tabs,
        "rows": rows,
        "page_obj": page_obj,
        "current_page": page_obj.number,
        "summary": {
            "routes_total": int(route_stats["total"] or 0),
            "routes_published": int(route_stats["published"] or 0),
            "routes_hidden": int(route_stats["hidden"] or 0),
            "comments_total": int(comment_stats["total"] or 0),
            "comments_visible": int(comment_stats["visible"] or 0),
            "comments_hidden": int(comment_stats["hidden"] or 0),
            "logs_total": logs_total_count,
        },
        "filters": {
            "tab": clean_tab,
            "status": clean_status,
            "query": clean_query,
            "status_options": status_options,
            "has_active_filters": bool(clean_query or clean_status != "all"),
        },
        "filter_query": build_moderation_query_string(
            tab=clean_tab, status_filter=clean_status, query=clean_query
        ),
        "reset_query": build_moderation_query_string(tab=clean_tab),
        "review_logs": log_rows,
        "logs_total_count": logs_total_count,
        "max_reason_length": MAX_REVIEW_REASON_LENGTH,
    }


def moderate_content(
    *,
    actor,
    action: str,
    target_id: int | str,
    reason: str,
) -> tuple[bool, str]:
    """执行内容审核动作（下架路线 / 隐藏评论 / 逻辑删除评论），严格校验理由长度并写审计。"""

    clean_action = (action or "").strip()
    if clean_action not in {"takedown_route", "hide_comment", "delete_comment"}:
        return False, "不支持的审核操作。"

    try:
        pk = int(str(target_id).strip())
    except (TypeError, ValueError):
        return False, "无效的审核对象标识。"
    if pk <= 0:
        return False, "无效的审核对象标识。"

    clean_reason = str(reason or "").strip()
    if not clean_reason:
        return False, "请填写下架理由。" if clean_action == "takedown_route" else "请填写处理理由。"
    if len(clean_reason) > MAX_REVIEW_REASON_LENGTH:
        return False, f"审核理由最多填写 {MAX_REVIEW_REASON_LENGTH} 个字。"

    if clean_action == "takedown_route":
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
        return True, f"已下架公开路线「{route.title}」，并写入审核日志。"

    comment = PublicRouteComment.objects.filter(pk=pk).first()
    if comment is None:
        return False, "未找到对应的用户评论。"
    delete_flag = clean_action == "delete_comment"
    if not delete_flag:
        if comment.status == CommentStatus.HIDDEN:
            return False, "该评论当前已是隐藏状态，无需重复隐藏。"
        if comment.status == CommentStatus.DELETED:
            return False, "已删除的评论无需再隐藏。"
    elif comment.status == CommentStatus.DELETED:
        return False, "该评论当前已是删除状态，无需重复操作。"

    try:
        sharing_services.review_hide_comment(
            actor=actor,
            comment=comment,
            reason=clean_reason,
            delete=delete_flag,
        )
    except DomainError as exc:
        return False, exc.message

    if delete_flag:
        return True, f"已逻辑删除评论 #{comment.pk}，并写入审核日志。"
    return True, f"已隐藏评论 #{comment.pk}，并写入审核日志。"
