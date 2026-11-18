"""/manage/users/ 用户账号增删改查与防自锁守卫服务（严守隐私边界，不读取或展示私人业务内容）。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, models, transaction
from django.db.models import Count, Q

from accounts.forms import PASSWORD_HELP_TEXT
from accounts.models import Profile
from catalog.models import PlaceReview
from planning.models import CandidateEntry, GenerationRequest, IdempotencyRecord, MultiDayPlan, Trip
from planning.services import purge_trip
from sharing.models import PublicRoute, PublicRouteComment, PublicRouteVersion, ReviewLog

DEFAULT_USERS_PAGE_SIZE = 20

ROLE_NORMAL = "normal"
ROLE_ADMIN = "admin"

ROLE_FILTER_OPTIONS: tuple[tuple[str, str], ...] = (
    ("all", "全部角色"),
    (ROLE_NORMAL, "普通用户"),
    (ROLE_ADMIN, "管理员"),
)
ROLE_CHOICES: tuple[tuple[str, str], ...] = (
    (ROLE_NORMAL, "普通用户"),
    (ROLE_ADMIN, "管理员"),
)
VALID_ROLE_FILTERS = {key for key, _label in ROLE_FILTER_OPTIONS}
VALID_ROLE_CHOICES = {key for key, _label in ROLE_CHOICES}

STATUS_FILTER_OPTIONS: tuple[tuple[str, str], ...] = (
    ("all", "全部状态"),
    ("active", "仅启用"),
    ("inactive", "仅停用"),
)
VALID_STATUS_FILTERS = {key for key, _label in STATUS_FILTER_OPTIONS}


@dataclass(frozen=True)
class UserAccountRow:
    """脱敏后的极简账号展示行，仅包含基础账号与两档角色状态字段。"""

    id: int
    username: str
    nickname: str
    role_key: str
    role_label: str
    is_admin: bool
    is_active: bool
    status_label: str
    date_joined: datetime
    is_self: bool
    is_last_active_admin: bool
    can_delete: bool
    guard_reason: str


def _safe_nickname(user) -> str:
    try:
        profile = user.profile
    except ObjectDoesNotExist:
        return ""
    if profile is None:
        return ""
    return (profile.nickname or "").strip()


def _is_admin_user(user) -> bool:
    return bool(user.is_staff or user.is_superuser)


def _role_key(user) -> str:
    return ROLE_ADMIN if _is_admin_user(user) else ROLE_NORMAL


def _role_label(user) -> str:
    return "管理员" if _is_admin_user(user) else "普通用户"


def _admin_q() -> Q:
    return Q(is_staff=True) | Q(is_superuser=True)


def _active_admin_q() -> Q:
    return Q(is_active=True) & _admin_q()


def _active_admin_count(User, *, lock: bool = False) -> int:
    qs = User.objects.filter(_active_admin_q())
    if lock:
        qs = qs.select_for_update()
    return qs.count()


def _parse_bool_flag(raw_value) -> bool:
    return str(raw_value or "").strip().lower() in {"on", "true", "1", "yes"}


def normalize_user_filters(
    *,
    query: str = "",
    role_filter: str = "all",
    status_filter: str = "all",
) -> tuple[str, str, str]:
    clean_query = (query or "").strip()
    clean_role = (role_filter or "all").strip().lower()
    if clean_role not in VALID_ROLE_FILTERS:
        clean_role = "all"
    clean_status = (status_filter or "all").strip().lower()
    if clean_status not in VALID_STATUS_FILTERS:
        clean_status = "all"
    return clean_query, clean_role, clean_status


def build_users_query_string(
    *,
    query: str = "",
    role_filter: str = "all",
    status_filter: str = "all",
    page: int | str | None = None,
) -> str:
    clean_query, clean_role, clean_status = normalize_user_filters(
        query=query,
        role_filter=role_filter,
        status_filter=status_filter,
    )
    params: list[tuple[str, str]] = []
    if clean_query:
        params.append(("q", clean_query))
    if clean_role != "all":
        params.append(("role", clean_role))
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
    role_filter: str = "all",
    status_filter: str = "all",
    page_number: int | str | None = None,
    page_size: int = DEFAULT_USERS_PAGE_SIZE,
) -> dict:
    """构建用户管理列表上下文，仅查询 auth_user 与 accounts_profile。"""

    User = get_user_model()
    clean_query, clean_role, clean_status = normalize_user_filters(
        query=query,
        role_filter=role_filter,
        status_filter=status_filter,
    )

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
        admin_count=Count("pk", filter=_admin_q()),
        active_admin_count=Count("pk", filter=_active_admin_q()),
    )
    active_admin_count = int(summary["active_admin_count"] or 0)

    filtered_qs = base_qs
    if clean_role == ROLE_ADMIN:
        filtered_qs = filtered_qs.filter(_admin_q())
    elif clean_role == ROLE_NORMAL:
        filtered_qs = filtered_qs.filter(is_staff=False, is_superuser=False)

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
        is_admin = _is_admin_user(account)
        is_last_active_admin = is_admin and bool(account.is_active) and active_admin_count <= 1
        if is_self:
            guard_reason = "当前登录账号不可删除"
        elif is_last_active_admin:
            guard_reason = "最后一个可用管理员不可删除"
        else:
            guard_reason = ""
        rows.append(
            UserAccountRow(
                id=account.pk,
                username=account.username,
                nickname=_safe_nickname(account),
                role_key=_role_key(account),
                role_label=_role_label(account),
                is_admin=is_admin,
                is_active=bool(account.is_active),
                status_label="启用" if account.is_active else "停用",
                date_joined=account.date_joined,
                is_self=is_self,
                is_last_active_admin=is_last_active_admin,
                can_delete=not is_self and not is_last_active_admin,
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
            "role": clean_role,
            "status": clean_status,
            "has_active_filters": bool(clean_query or clean_role != "all" or clean_status != "all"),
            "role_options": ROLE_FILTER_OPTIONS,
            "status_options": STATUS_FILTER_OPTIONS,
        },
        "filter_query": build_users_query_string(
            query=clean_query,
            role_filter=clean_role,
            status_filter=clean_status,
        ),
        "current_page": page_obj.number,
    }


def _account_guard_flags(*, actor, target_user) -> tuple[bool, bool, str]:
    User = get_user_model()
    is_self = target_user.pk == actor.pk
    is_last_active_admin = (
        _is_admin_user(target_user)
        and bool(target_user.is_active)
        and _active_admin_count(User) <= 1
    )
    if is_self:
        reason = "当前登录账号不可停用、降权或删除。"
    elif is_last_active_admin:
        reason = "最后一个可用管理员不可停用、降权或删除。"
    else:
        reason = ""
    return is_self, is_last_active_admin, reason


def build_user_form_context(*, actor, target_user=None, post_data=None) -> dict:
    """构建新增/编辑用户表单上下文（仅读取基础账号与昵称）。"""

    is_create = target_user is None
    if is_create:
        is_self = False
        is_last_active_admin = False
        guard_locked = False
        lock_reason = ""
        account_overview = None
    else:
        is_self, is_last_active_admin, lock_reason = _account_guard_flags(actor=actor, target_user=target_user)
        guard_locked = is_self or is_last_active_admin
        account_overview = {
            "id": target_user.pk,
            "date_joined": target_user.date_joined,
            "last_login": target_user.last_login,
            "is_active": bool(target_user.is_active),
            "status_label": "启用" if target_user.is_active else "停用",
            "role_label": _role_label(target_user),
            "is_self": is_self,
        }

    if post_data is not None:
        raw_role = (post_data.get("role") or ROLE_NORMAL).strip().lower()
        if raw_role not in VALID_ROLE_CHOICES:
            raw_role = _role_key(target_user) if target_user is not None else ROLE_NORMAL
        form_values = {
            "username": (post_data.get("username") or "").strip(),
            "nickname": (post_data.get("nickname") or "").strip(),
            "role": _role_key(target_user) if guard_locked else raw_role,
            "is_active": bool(target_user.is_active) if guard_locked else _parse_bool_flag(post_data.get("is_active")),
        }
    elif is_create:
        form_values = {
            "username": "",
            "nickname": "",
            "role": ROLE_NORMAL,
            "is_active": True,
        }
    else:
        form_values = {
            "username": target_user.username,
            "nickname": _safe_nickname(target_user),
            "role": _role_key(target_user),
            "is_active": bool(target_user.is_active),
        }

    return {
        "is_create": is_create,
        "target_user": target_user,
        "account_overview": account_overview,
        "form_values": form_values,
        "role_choices": ROLE_CHOICES,
        "password_help_text": PASSWORD_HELP_TEXT,
        "role_locked": guard_locked,
        "active_locked": guard_locked,
        "lock_reason": lock_reason,
    }


def _validate_username(User, raw_username: str, *, exclude_pk: int | None = None) -> tuple[str, list[str]]:
    username = (raw_username or "").strip()
    if not username:
        return "", ["请填写用户名。"]
    errors: list[str] = []
    username_field = User._meta.get_field("username")
    try:
        username_field.run_validators(username)
    except ValidationError as exc:
        errors.extend(exc.messages)
    qs = User.objects.filter(username=username)
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)
    if qs.exists():
        errors.append(f"用户名「{username}」已被占用，请更换。")
    return username, errors


def _validate_nickname(raw_nickname: str) -> tuple[str, list[str]]:
    nickname = (raw_nickname or "").strip()
    max_len = Profile._meta.get_field("nickname").max_length or 40
    if len(nickname) > max_len:
        return nickname, [f"昵称最多填写 {max_len} 个字符。"]
    return nickname, []


def _validate_role(raw_role: str) -> tuple[str, list[str]]:
    role = (raw_role or "").strip().lower()
    if role not in VALID_ROLE_CHOICES:
        return ROLE_NORMAL, ["请选择有效的账号角色。"]
    return role, []


def _validate_passwords(
    raw_password1: str,
    raw_password2: str,
    *,
    required: bool,
    candidate_user=None,
) -> tuple[bool, list[str]]:
    password1 = raw_password1 or ""
    password2 = raw_password2 or ""
    if not required and password1 == "" and password2 == "":
        return False, []
    if required and password1 == "" and password2 == "":
        return False, ["请填写初始密码与确认密码。"]
    if password1 != password2:
        return False, ["两次输入的密码不一致。"]
    try:
        validate_password(password1, user=candidate_user)
    except ValidationError as exc:
        return False, list(exc.messages)
    return True, []


def create_user_from_form(*, post_data) -> tuple[bool, object | None, list[str]]:
    """校验并创建用户账号与基础 Profile。"""

    User = get_user_model()
    username, username_errors = _validate_username(User, post_data.get("username", ""))
    nickname, nickname_errors = _validate_nickname(post_data.get("nickname", ""))
    role, role_errors = _validate_role(post_data.get("role", ROLE_NORMAL))
    is_active = _parse_bool_flag(post_data.get("is_active"))

    candidate = User(username=username)
    _pwd_ok, pwd_errors = _validate_passwords(
        post_data.get("password1", ""),
        post_data.get("password2", ""),
        required=True,
        candidate_user=candidate,
    )

    errors = [*username_errors, *nickname_errors, *role_errors, *pwd_errors]
    if errors:
        return False, None, errors

    is_admin = role == ROLE_ADMIN
    try:
        with transaction.atomic():
            if User.objects.filter(username=username).exists():
                return False, None, [f"用户名「{username}」已被占用，请更换。"]
            user = User.objects.create_user(
                username=username,
                password=post_data.get("password1", ""),
                is_staff=is_admin,
                is_superuser=is_admin,
                is_active=is_active,
            )
            profile = Profile.for_user(user)
            profile.nickname = nickname
            profile.save(update_fields=["nickname"])
    except IntegrityError:
        return False, None, [f"用户名「{username}」已被占用，请更换。"]

    return True, user, [f"已创建用户账号「{user.username}」。"]


def update_user_from_form(
    *,
    actor,
    target_user_id: int | str,
    post_data,
) -> tuple[bool, object | None, bool, list[str]]:
    """原子更新用户账号、角色、启停状态与可选重置密码，并执行防自锁守卫。"""

    try:
        user_id = int(str(target_user_id).strip())
    except (TypeError, ValueError):
        return False, None, False, ["无效的用户标识。"]
    if user_id <= 0:
        return False, None, False, ["无效的用户标识。"]

    User = get_user_model()
    existing = User.objects.filter(pk=user_id).first()
    if existing is None:
        return False, None, False, ["未找到对应的用户账号。"]

    username, username_errors = _validate_username(User, post_data.get("username", ""), exclude_pk=existing.pk)
    nickname, nickname_errors = _validate_nickname(post_data.get("nickname", ""))
    role, role_errors = _validate_role(post_data.get("role", _role_key(existing)))
    want_active = _parse_bool_flag(post_data.get("is_active"))

    candidate = User(pk=existing.pk, username=username)
    password_changed, pwd_errors = _validate_passwords(
        post_data.get("new_password1", ""),
        post_data.get("new_password2", ""),
        required=False,
        candidate_user=candidate,
    )

    errors = [*username_errors, *nickname_errors, *role_errors, *pwd_errors]
    if errors:
        return False, None, False, errors

    want_admin = role == ROLE_ADMIN
    try:
        with transaction.atomic():
            target = User.objects.select_for_update().filter(pk=user_id).first()
            if target is None:
                return False, None, False, ["未找到对应的用户账号。"]

            if User.objects.filter(username=username).exclude(pk=target.pk).exists():
                return False, None, False, [f"用户名「{username}」已被占用，请更换。"]

            is_self = target.pk == actor.pk
            was_admin = _is_admin_user(target)
            was_active_admin = was_admin and bool(target.is_active)

            if was_admin and not want_admin:
                if is_self:
                    return False, None, False, ["不能将当前登录的管理员账号自身降权为普通用户。"]
                if was_active_admin and _active_admin_count(User, lock=True) <= 1:
                    return False, None, False, ["不能将最后一个可用管理员账号降权为普通用户，以免系统无人可管。"]

            if target.is_active and not want_active:
                if is_self:
                    return False, None, False, ["不能停用当前登录的管理员账号自身。"]
                if was_active_admin and _active_admin_count(User, lock=True) <= 1:
                    return False, None, False, ["不能停用最后一个可用管理员账号，以免系统无人可管。"]

            target.username = username
            target.is_staff = want_admin
            target.is_superuser = want_admin
            target.is_active = want_active
            if password_changed:
                target.set_password(post_data.get("new_password1", ""))
            target.save()

            profile = Profile.for_user(target)
            profile.nickname = nickname
            profile.save(update_fields=["nickname"])
    except IntegrityError:
        return False, None, False, [f"用户名「{username}」已被占用，请更换。"]

    return True, target, password_changed, [f"已更新用户账号「{target.username}」。"]


def build_user_delete_context(*, actor, target_user) -> dict:
    """构建独立删号确认页上下文（仅展示账号基础信息，不查询或展示私人业务内容）。"""

    is_self, is_last_active_admin, guard_reason = _account_guard_flags(actor=actor, target_user=target_user)
    return {
        "target_user": target_user,
        "account_summary": {
            "id": target_user.pk,
            "username": target_user.username,
            "nickname": _safe_nickname(target_user),
            "role_label": _role_label(target_user),
            "is_admin": _is_admin_user(target_user),
            "is_active": bool(target_user.is_active),
            "status_label": "启用" if target_user.is_active else "停用",
            "date_joined": target_user.date_joined,
            "last_login": target_user.last_login,
            "is_self": is_self,
        },
        "is_self": is_self,
        "is_last_active_admin": is_last_active_admin,
        "can_delete": not is_self and not is_last_active_admin,
        "guard_reason": guard_reason,
    }


def _purge_single_user_in_tx(target) -> str:
    """在已加锁的事务内按依赖顺序物理删除单个用户及其关联数据。"""

    username = target.username

    # 保留既有公开内容下架/隐藏审核留痕的理由与时间，仅置空操作人外键。
    ReviewLog.objects.filter(actor=target).update(actor=None)

    # 按依赖顺序拆除私人行程与跨日计划，避免 ConditionVersion / PlanVersion PROTECT 冲突。
    trips_to_purge = list(Trip.objects.filter(Q(owner=target) | Q(multiday__owner=target)).distinct())
    for trip in trips_to_purge:
        purge_trip(trip)
    GenerationRequest.objects.filter(owner=target).delete()
    MultiDayPlan.objects.filter(owner=target).delete()
    CandidateEntry.objects.filter(owner=target).delete()
    IdempotencyRecord.objects.filter(owner=target).delete()

    # 清理本人评论、景点评价、名下公开路线下的全部评论与不可变公开版本，再删除公开路线与账号本体。
    PlaceReview.objects.filter(author=target).delete()
    route_ids = list(PublicRoute.objects.filter(owner=target).values_list("pk", flat=True))
    PublicRouteComment.objects.filter(Q(author=target) | Q(public_route_id__in=route_ids)).delete()
    if route_ids:
        PublicRoute.objects.filter(pk__in=route_ids).update(latest_version=None)
        models.QuerySet(model=PublicRouteVersion).filter(public_route_id__in=route_ids)._raw_delete(
            using=PublicRouteVersion.objects.db
        )
        PublicRoute.objects.filter(pk__in=route_ids).delete()

    Profile.objects.filter(user=target).delete()
    target.delete()
    return username


def delete_user_account(*, actor, target_user_id: int | str) -> tuple[bool, str]:
    """在事务内安全执行用户物理级联删除，并执行防自锁与最后管理员守卫。"""

    try:
        user_id = int(str(target_user_id).strip())
    except (TypeError, ValueError):
        return False, "无效的用户标识。"
    if user_id <= 0:
        return False, "无效的用户标识。"

    User = get_user_model()
    with transaction.atomic():
        target = User.objects.select_for_update().filter(pk=user_id).first()
        if target is None:
            return False, "未找到对应的用户账号。"

        if target.pk == actor.pk:
            return False, "不能删除当前登录的管理员账号自身。"

        if _is_admin_user(target) and target.is_active and _active_admin_count(User, lock=True) <= 1:
            return False, "不能删除最后一个可用管理员账号，以免系统无人可管。"

        username = _purge_single_user_in_tx(target)

    return True, f"已永久删除用户账号「{username}」及其关联数据。"


def parse_user_id_list(raw_values) -> tuple[list[int], bool]:
    """解析并去重多选用户 ID 列表，返回 (id列表, 是否存在非法输入)。"""

    if not raw_values:
        return [], False
    seen: set[int] = set()
    clean_ids: list[int] = []
    for raw in raw_values:
        text = str(raw or "").strip()
        if not text:
            continue
        try:
            uid = int(text)
        except (TypeError, ValueError):
            return [], True
        if uid <= 0:
            return [], True
        if uid not in seen:
            seen.add(uid)
            clean_ids.append(uid)
    return clean_ids, False


def build_users_batch_delete_context(*, actor, raw_user_ids) -> dict:
    """构建批量删号确认页上下文（仅读取账号基础信息与昵称）。"""

    clean_ids, has_invalid = parse_user_id_list(raw_user_ids)
    User = get_user_model()
    accounts = []
    if clean_ids and not has_invalid:
        by_id = {
            item.pk: item
            for item in User.objects.select_related("profile")
            .only(
                "id",
                "username",
                "is_staff",
                "is_superuser",
                "is_active",
                "date_joined",
                "last_login",
                "profile__nickname",
            )
            .filter(pk__in=clean_ids)
        }
        accounts = [by_id[uid] for uid in clean_ids if uid in by_id]

    total_active_admins = _active_admin_count(User)
    selected_active_admins = sum(1 for item in accounts if _is_admin_user(item) and item.is_active)
    contains_self = any(item.pk == actor.pk for item in accounts)
    would_leave_no_admin = selected_active_admins > 0 and (total_active_admins - selected_active_admins < 1)

    guard_reason = ""
    if contains_self:
        guard_reason = "所选账号包含当前登录账号自身，不可删除。"
    elif would_leave_no_admin:
        guard_reason = "所选账号包含最后一个可用管理员，系统至少需保留一位可用管理员。"

    items = [
        {
            "id": item.pk,
            "username": item.username,
            "nickname": _safe_nickname(item),
            "role_label": _role_label(item),
            "is_admin": _is_admin_user(item),
            "is_active": bool(item.is_active),
            "status_label": "启用" if item.is_active else "停用",
            "date_joined": item.date_joined,
            "is_self": item.pk == actor.pk,
        }
        for item in accounts
    ]
    return {
        "items": items,
        "selected_ids": [item["id"] for item in items],
        "has_invalid": has_invalid,
        "missing_count": max(0, len(clean_ids) - len(items)) if not has_invalid else 0,
        "can_delete": bool(items) and not has_invalid and not guard_reason,
        "guard_reason": guard_reason,
    }


def delete_users_batch(*, actor, raw_user_ids) -> tuple[bool, str]:
    """在单一事务内安全批量物理删除多个用户账号，严守防自锁与最后管理员守卫。"""

    clean_ids, has_invalid = parse_user_id_list(raw_user_ids)
    if has_invalid:
        return False, "包含无效的用户标识。"
    if not clean_ids:
        return False, "请先选择至少一个要删除的用户账号。"

    User = get_user_model()
    with transaction.atomic():
        targets = list(User.objects.select_for_update().filter(pk__in=clean_ids).order_by("pk"))
        if len(targets) != len(clean_ids):
            return False, "部分选中的用户账号不存在或已被删除，请刷新列表后重试。"

        if any(target.pk == actor.pk for target in targets):
            return False, "不能删除当前登录的管理员账号自身。"

        selected_active_admins = sum(1 for target in targets if _is_admin_user(target) and target.is_active)
        if selected_active_admins > 0:
            total_active_admins = _active_admin_count(User, lock=True)
            if total_active_admins - selected_active_admins < 1:
                return False, "不能删除最后一个可用管理员账号，以免系统无人可管。"

        for target in targets:
            _purge_single_user_in_tx(target)

    return True, f"已永久删除 {len(targets)} 个用户账号及其关联数据。"
