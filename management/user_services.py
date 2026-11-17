"""/manage/users/ 极简用户账号管理与启停守卫服务（严守隐私边界，不读取私人业务表）。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q

DEFAULT_USERS_PAGE_SIZE = 20

STATUS_FILTER_OPTIONS: tuple[tuple[str, str], ...] = (
    ("all", "全部状态"),
    ("active", "仅启用"),
    ("inactive", "仅停用"),
)
VALID_STATUS_FILTERS = {key for key, _label in STATUS_FILTER_OPTIONS}


@dataclass(frozen=True)
class UserAccountRow:
    """脱敏后的极简账号展示行，仅包含基础账号与角色状态字段。"""

    id: int
    username: str
    nickname: str
    role_label: str
    is_admin: bool
    is_superuser: bool
    is_active: bool
    status_label: str
    date_joined: datetime
    is_self: bool
    is_last_active_superuser: bool
    can_deactivate: bool
    guard_reason: str


def _safe_nickname(user) -> str:
    try:
        profile = user.profile
    except ObjectDoesNotExist:
        return ""
    if profile is None:
        return ""
    return (profile.nickname or "").strip()


def _role_label(user) -> str:
    if user.is_superuser:
        return "超级管理员"
    if user.is_staff:
        return "管理员"
    return "普通用户"


def normalize_user_filters(*, query: str = "", status_filter: str = "all") -> tuple[str, str]:
    clean_query = (query or "").strip()
    clean_status = (status_filter or "all").strip().lower()
    if clean_status not in VALID_STATUS_FILTERS:
        clean_status = "all"
    return clean_query, clean_status


def build_users_query_string(*, query: str = "", status_filter: str = "all", page: int | str | None = None) -> str:
    clean_query, clean_status = normalize_user_filters(query=query, status_filter=status_filter)
    params: list[tuple[str, str]] = []
    if clean_query:
        params.append(("q", clean_query))
    if clean_status != "all":
        params.append(("status", clean_status))
    if page is not None:
        try:
            page_num = int(page)
        except (TypeError, ValueError):
            page_num = 1
        if page_num > 1:
            params.append(("page", str(page_num)))
    return urlencode(params)


def build_users_context(
    *,
    actor,
    query: str = "",
    status_filter: str = "all",
    page_number: int | str | None = None,
    page_size: int = DEFAULT_USERS_PAGE_SIZE,
) -> dict:
    """构建用户管理列表上下文，仅查询 auth_user 与 accounts_profile。"""

    User = get_user_model()
    clean_query, clean_status = normalize_user_filters(query=query, status_filter=status_filter)

    base_qs = User.objects.select_related("profile").only(
        "id",
        "username",
        "is_staff",
        "is_superuser",
        "is_active",
        "date_joined",
        "profile__nickname",
    )

    summary = base_qs.aggregate(
        total_count=Count("pk"),
        active_count=Count("pk", filter=Q(is_active=True)),
        inactive_count=Count("pk", filter=Q(is_active=False)),
        admin_count=Count("pk", filter=Q(is_staff=True) | Q(is_superuser=True)),
        active_superuser_count=Count("pk", filter=Q(is_superuser=True, is_active=True)),
    )
    active_superuser_count = int(summary["active_superuser_count"] or 0)

    filtered_qs = base_qs
    if clean_status == "active":
        filtered_qs = filtered_qs.filter(is_active=True)
    elif clean_status == "inactive":
        filtered_qs = filtered_qs.filter(is_active=False)

    if clean_query:
        filtered_qs = filtered_qs.filter(
            Q(username__icontains=clean_query) | Q(profile__nickname__icontains=clean_query)
        )

    filtered_qs = filtered_qs.order_by("-date_joined", "-id")
    page_obj = Paginator(filtered_qs, page_size).get_page(page_number)

    rows: list[UserAccountRow] = []
    for account in page_obj.object_list:
        is_self = account.pk == actor.pk
        is_last_active_superuser = (
            bool(account.is_superuser) and bool(account.is_active) and active_superuser_count <= 1
        )
        if is_self:
            guard_reason = "当前登录账号不可停用"
        elif is_last_active_superuser:
            guard_reason = "最后一个可用超级管理员不可停用"
        else:
            guard_reason = ""
        rows.append(
            UserAccountRow(
                id=account.pk,
                username=account.username,
                nickname=_safe_nickname(account),
                role_label=_role_label(account),
                is_admin=bool(account.is_staff or account.is_superuser),
                is_superuser=bool(account.is_superuser),
                is_active=bool(account.is_active),
                status_label="启用" if account.is_active else "停用",
                date_joined=account.date_joined,
                is_self=is_self,
                is_last_active_superuser=is_last_active_superuser,
                can_deactivate=bool(account.is_active) and not is_self and not is_last_active_superuser,
                guard_reason=guard_reason,
            )
        )

    return {
        "rows": rows,
        "page_obj": page_obj,
        "summary": {
            "total_count": int(summary["total_count"] or 0),
            "active_count": int(summary["active_count"] or 0),
            "inactive_count": int(summary["inactive_count"] or 0),
            "admin_count": int(summary["admin_count"] or 0),
        },
        "filters": {
            "query": clean_query,
            "status": clean_status,
            "has_active_filters": bool(clean_query or clean_status != "all"),
            "status_options": STATUS_FILTER_OPTIONS,
        },
        "filter_query": build_users_query_string(query=clean_query, status_filter=clean_status),
        "current_page": page_obj.number,
    }


def set_user_active_status(*, actor, target_user_id: int | str, action: str) -> tuple[bool, str]:
    """原子更新用户启用/停用状态，服务端强制拦截自停与停用最后超级管理员。"""

    if action not in {"activate", "deactivate"}:
        return False, "不支持的账号操作。"

    try:
        user_id = int(str(target_user_id).strip())
    except (TypeError, ValueError):
        return False, "无效的用户标识。"
    if user_id <= 0:
        return False, "无效的用户标识。"

    want_active = action == "activate"
    User = get_user_model()

    with transaction.atomic():
        target = User.objects.select_for_update().filter(pk=user_id).only(
            "id", "username", "is_active", "is_superuser"
        ).first()
        if target is None:
            return False, "未找到对应的用户账号。"

        if not want_active:
            if target.pk == actor.pk:
                return False, "不能停用当前登录的管理员账号自身。"
            if target.is_superuser and target.is_active:
                active_superusers = User.objects.select_for_update().filter(
                    is_superuser=True, is_active=True
                ).count()
                if active_superusers <= 1:
                    return False, "不能停用最后一个可用超级管理员账号，以免系统无人可管。"

        if target.is_active == want_active:
            state_text = "启用" if want_active else "停用"
            return True, f"账号 {target.username} 当前已是{state_text}状态。"

        target.is_active = want_active
        target.save(update_fields=["is_active"])

    verb = "启用" if want_active else "停用"
    return True, f"已{verb}账号 {target.username}。"
