"""景点纯文字评价领域服务：开放门槛、幂等写入、乐观锁修订与展示上下文。

设计约束：
- 仅对真实、启用且可规划的景点（`kind == "attraction"` 且 `is_synthetic == False` 且
  `is_enabled == True` 且 `planning_allowed == True` 且非待核实）开放发表；
- 若真实景点后续被停用或转为不可规划，已有可见评价只读保留展示，禁止新发评价；
- 评价仅作纯文字参考，不参与兴趣分、路线排序、GA 适应度、AI 上下文或推荐逻辑；
- 写入不推进 `CatalogState.revision`。
"""

from __future__ import annotations

import uuid

from django.core.exceptions import ObjectDoesNotExist
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F, Q
from django.http import QueryDict
from django.utils import timezone

from planning.errors import InvalidInput, NotFoundOrForbidden, StaleRevision, StateNotAllowed
from planning.idempotency import run_idempotent

from .models import Place, PlaceKind, PlaceReview, ReviewStatus, VerificationStatus

MAX_REVIEW_BODY_LENGTH = 1000
REVIEW_PAGE_SIZE = 10


def is_real_attraction(place: Place) -> bool:
    return place.kind == PlaceKind.ATTRACTION and not place.is_synthetic


def can_post_review(place: Place) -> bool:
    return (
        is_real_attraction(place)
        and bool(place.is_enabled)
        and bool(place.planning_allowed)
        and place.verification_status != VerificationStatus.PENDING
    )


def custom_nickname(user) -> str:
    if user is None or not getattr(user, "is_authenticated", False):
        return ""
    try:
        profile = user.profile
    except ObjectDoesNotExist:
        return ""
    if profile is None:
        return ""
    return (getattr(profile, "nickname", "") or "").strip()


def safe_author_nickname(user) -> str:
    return custom_nickname(user) or "旅行者"


def build_comment_feed_context(
    *,
    queryset,
    user,
    page_number: int | str | None = None,
    query_dict=None,
    page_size: int = REVIEW_PAGE_SIZE,
    can_post: bool = True,
    readonly: bool = False,
    hidden_status: str = ReviewStatus.HIDDEN,
    deleted_status: str = ReviewStatus.DELETED,
    max_length: int = MAX_REVIEW_BODY_LENGTH,
) -> dict:
    """为景点评价与公开路线评论构造统一的分页行、匿名昵称与防误操作上下文。"""

    is_authenticated = bool(getattr(user, "is_authenticated", False))
    page_obj = Paginator(queryset, page_size).get_page(page_number)

    rows = []
    for item in page_obj.object_list:
        is_author = bool(is_authenticated and item.author_id == user.pk)
        is_hidden = item.status == hidden_status
        author_nickname = safe_author_nickname(item.author)
        rows.append(
            {
                "id": item.pk,
                "body": item.body,
                "author_nickname": author_nickname,
                "author_initial": (author_nickname or "旅")[:1],
                "is_author": is_author,
                "created_at": item.created_at,
                "edited_at": item.edited_at,
                "is_edited": item.edited_at is not None,
                "status": item.status,
                "is_hidden": is_hidden,
                "hidden_reason": (item.hidden_reason or "").strip() if is_author and is_hidden else "",
                "revision": item.revision,
                "can_manage": is_author and not readonly and item.status != deleted_status,
            }
        )

    preserved = query_dict.copy() if query_dict is not None else QueryDict(mutable=True)
    preserved.pop("page", None)
    return {
        "rows": rows,
        "page_obj": page_obj,
        "base_query": preserved.urlencode(),
        "request_key": uuid.uuid4().hex,
        "max_length": max_length,
        "needs_nickname_hint": bool(can_post and is_authenticated and not custom_nickname(user)),
    }


def _validate_review_body(raw_body: str) -> str:
    text = str(raw_body or "").strip()
    if not text:
        raise InvalidInput("评价内容不能为空。")
    if len(text) > MAX_REVIEW_BODY_LENGTH:
        raise InvalidInput(f"评价内容最多填写 {MAX_REVIEW_BODY_LENGTH} 个字。")
    return text


def own_review(user, *, place: Place, review_id: int) -> PlaceReview:
    review = PlaceReview.objects.filter(pk=review_id, place=place, author=user).first()
    if review is None:
        raise NotFoundOrForbidden("评价不存在或不属于当前用户。")
    return review


def add_review(*, user, place: Place, body: str, request_key: str) -> tuple[dict, bool]:
    def prepare() -> dict:
        place.refresh_from_db()
        if not is_real_attraction(place):
            raise StateNotAllowed("仅真实景点开放评价功能。")
        if not can_post_review(place):
            raise StateNotAllowed("该景点当前未开放或暂不可规划，不能发表新评价。")
        return {"place": place, "body": _validate_review_body(body)}

    def action(prepared) -> dict:
        with transaction.atomic():
            fresh_place = Place.objects.get(pk=prepared["place"].pk)
            if not is_real_attraction(fresh_place):
                raise StateNotAllowed("仅真实景点开放评价功能。")
            if not can_post_review(fresh_place):
                raise StateNotAllowed("该景点当前未开放或暂不可规划，不能发表新评价。")
            review = PlaceReview.objects.create(
                place=fresh_place,
                author=user,
                body=prepared["body"],
            )
        return {"ok": True, "review_id": review.pk}

    return run_idempotent(
        owner=user,
        scope=f"place-review:add:{place.pk}",
        key=request_key,
        payload={"place": place.pk, "body": str(body)},
        prepare=prepare,
        action=action,
    )


def edit_review(
    *,
    user,
    review: PlaceReview,
    body: str,
    expected_revision: int,
    request_key: str,
) -> tuple[dict, bool]:
    """作者编辑本人评价；已被管理员隐藏的评价编辑后仍保持 hidden，不恢复公开。"""

    def prepare() -> dict:
        review.refresh_from_db()
        if review.author_id != user.pk:
            raise NotFoundOrForbidden("评价不存在或不属于当前用户。")
        if not is_real_attraction(review.place):
            raise StateNotAllowed("仅真实景点开放评价功能。")
        if review.status == ReviewStatus.DELETED:
            raise StateNotAllowed("已删除的评价不能编辑。")
        if review.revision != expected_revision:
            raise StaleRevision("页面已过期，请刷新后重试。")
        return {"review": review, "body": _validate_review_body(body)}

    def action(prepared) -> dict:
        row = prepared["review"]
        with transaction.atomic():
            updated = (
                PlaceReview.objects.filter(
                    pk=row.pk,
                    author=user,
                    revision=expected_revision,
                )
                .exclude(status=ReviewStatus.DELETED)
                .update(
                    body=prepared["body"],
                    edited_at=timezone.now(),
                    revision=F("revision") + 1,
                )
            )
            if not updated:
                fresh = PlaceReview.objects.filter(pk=row.pk).first()
                if fresh is None or fresh.author_id != user.pk:
                    raise NotFoundOrForbidden("评价不存在或不属于当前用户。")
                if fresh.status == ReviewStatus.DELETED:
                    raise StateNotAllowed("已删除的评价不能编辑。")
                raise StaleRevision("页面已过期，请刷新后重试。")
            fresh = PlaceReview.objects.get(pk=row.pk)
        return {
            "ok": True,
            "review_id": fresh.pk,
            "status": fresh.status,
            "revision": fresh.revision,
        }

    return run_idempotent(
        owner=user,
        scope=f"place-review:edit:{review.pk}",
        key=request_key,
        payload={"action": "edit", "body": str(body), "revision": int(expected_revision)},
        prepare=prepare,
        action=action,
    )


def delete_review(
    *,
    user,
    review: PlaceReview,
    request_key: str,
    expected_revision: int | None = None,
) -> tuple[dict, bool]:
    payload: dict[str, object] = {"action": "delete", "review": review.pk}
    if expected_revision is not None:
        payload["revision"] = int(expected_revision)

    def action(_prepared=None) -> dict:
        with transaction.atomic():
            fresh = PlaceReview.objects.filter(pk=review.pk).select_related("place").first()
            if fresh is None or fresh.author_id != user.pk:
                raise NotFoundOrForbidden("评价不存在或不属于当前用户。")
            if not is_real_attraction(fresh.place):
                raise StateNotAllowed("仅真实景点开放评价功能。")
            if fresh.status == ReviewStatus.DELETED:
                raise StateNotAllowed("该评价已经删除。")
            if expected_revision is not None and fresh.revision != expected_revision:
                raise StaleRevision("页面已过期，请刷新后重试。")
            updated = (
                PlaceReview.objects.filter(
                    pk=fresh.pk,
                    author=user,
                    revision=fresh.revision,
                )
                .exclude(status=ReviewStatus.DELETED)
                .update(
                    status=ReviewStatus.DELETED,
                    revision=F("revision") + 1,
                )
            )
            if not updated:
                raise StaleRevision("页面已过期，请刷新后重试。")
            fresh.refresh_from_db()
        return {
            "ok": True,
            "review_id": fresh.pk,
            "status": fresh.status,
            "revision": fresh.revision,
        }

    return run_idempotent(
        owner=user,
        scope=f"place-review:del:{review.pk}",
        key=request_key,
        payload=payload,
        action=action,
    )


def place_review_context(
    *,
    place: Place,
    user,
    page_number: int | str | None = None,
    query_dict=None,
) -> dict:
    """构造景点详情页评价模块渲染上下文。"""

    is_real = is_real_attraction(place)
    can_post = can_post_review(place)
    visible_count = (
        PlaceReview.objects.filter(place=place, status=ReviewStatus.VISIBLE).count() if is_real else 0
    )
    show_reviews = is_real and (can_post or visible_count > 0)
    readonly = is_real and not can_post

    if not show_reviews:
        return {
            "show_place_reviews": False,
            "can_post_review": False,
            "reviews_readonly": False,
            "visible_review_count": 0,
            "review_rows": [],
            "review_page_obj": None,
            "review_base_query": "",
            "review_request_key": "",
            "review_max_length": MAX_REVIEW_BODY_LENGTH,
            "review_needs_nickname_hint": False,
        }

    is_authenticated = bool(getattr(user, "is_authenticated", False))
    if readonly:
        qs = PlaceReview.objects.filter(place=place, status=ReviewStatus.VISIBLE)
    elif is_authenticated:
        qs = PlaceReview.objects.filter(place=place).filter(
            Q(status=ReviewStatus.VISIBLE) | Q(status=ReviewStatus.HIDDEN, author=user)
        )
    else:
        qs = PlaceReview.objects.filter(place=place, status=ReviewStatus.VISIBLE)

    qs = qs.select_related("author", "author__profile").order_by("-created_at", "-id")
    feed = build_comment_feed_context(
        queryset=qs,
        user=user,
        page_number=page_number,
        query_dict=query_dict,
        can_post=can_post,
        readonly=readonly,
        hidden_status=ReviewStatus.HIDDEN,
        deleted_status=ReviewStatus.DELETED,
    )
    return {
        "show_place_reviews": True,
        "can_post_review": can_post,
        "reviews_readonly": readonly,
        "visible_review_count": visible_count,
        "review_rows": feed["rows"],
        "review_page_obj": feed["page_obj"],
        "review_base_query": feed["base_query"],
        "review_request_key": feed["request_key"],
        "review_max_length": feed["max_length"],
        "review_needs_nickname_hint": feed["needs_nickname_hint"],
    }
