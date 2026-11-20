"""T5 分享服务：发布、更新、撤回、删除、独立复制、评论与审核。

事务与保护：
- 发布/更新前**重新统一核算**本人选定的完整 initial 计划（tripcalc 是唯一裁判），
  检查行程状态、条件/资料依赖（含公共资料修订号与逐项资料/路段依据）、当前启用状态
  与完整通过，不只信旧 `result_snapshot`；
- 公开版本绑定的是**这次核算**的 `used_versions`/`used_legs`，不出现「用最新值核算、
  却按旧计划依据投影」的混合依据；投影缺版本依据时直接拒绝，不静默取最新；
- 确认契约在**服务端强制**（预览页与提交用同一组确认项），不依赖 HTML required；
- 模型/核算**不放长事务**；写入阶段用**预期版本 CAS** 与**幂等**（请求标识 + 载荷指纹），
  并在写入前复查「准备之后发生的变化」（行程修订号、确认条件、公共资料、资料依据）；
- 失败不生成公开版本；私人编辑不自动同步已公开副本；
- 不使用 PROTECT 造成 500，也不级联删他人草稿。
"""

from __future__ import annotations

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from catalog.models import CatalogState, Place, PlaceKind, PlaceVersion
from catalog.presentation import dataset_public_note
from planning import calc_adapter
from planning import services as planning_services
from planning.calc_adapter import result_to_dict, run_calculation
from planning.errors import InvalidInput, NotFoundOrForbidden, StaleRevision, StateNotAllowed
from planning.idempotency import run_idempotent
from planning.models import CandidateEntry, PlanKind, PlanMode, Trip, TripStatus

from .models import (
    CommentStatus,
    OriginKind,
    PublicRoute,
    PublicRouteComment,
    PublicRouteVersion,
    PublicStatus,
    ReviewAction,
    ReviewLog,
)
from .projection import build_projection, metadata_projection, projection_is_safe

#: 合成数据说明（T0 数据集的固定标识，不随行程变化）
DATASET_NOTE = "资料与道路口径以路线选用的数据来源为准。"

#: 发布必须显式确认的两项：将要公开的字段清单、本次重新核算的结论。
PUBLISH_CONFIRMATIONS = ("fields", "review")
#: 更新公开计划时的确认项：在发布确认之外还要确认「按当前依据重算计划」。
PLAN_UPDATE_CONFIRMATIONS = ("plan", "fields", "review")
#: 剩余方案另存为完整草稿时的确认项：另存不等于已确认，之后仍要重新确认并核算。
FULL_DRAFT_CONFIRMATIONS = ("conditions",)

#: 确认项的中文说明；预览页与提交用同一组取值
CONFIRMATION_LABELS = {
    "fields": "我已确认将要公开的字段清单",
    "review": "我理解发布依据的是本次重新核算的结论",
    "plan": "我确认按当前条件与资料重新核算并更新公开计划",
    "conditions": "我确认另存后需要按最新有效资料重新确认条件并重新核算",
}


def dataset_metadata_for_origin(origin: Place) -> tuple[str, str]:
    kind = OriginKind.SYNTHETIC if origin.is_synthetic else OriginKind.REAL
    return kind, dataset_public_note(origin.dataset)


def missing_confirmations(confirmed, required) -> list[str]:
    given = {str(item) for item in (confirmed or ())}
    return [item for item in required if item not in given]


def require_confirmations(confirmed, required) -> None:
    """服务端强制确认契约：缺项直接拒绝，不靠页面上的勾选框。"""

    missing = missing_confirmations(confirmed, required)
    if missing:
        raise InvalidInput(
            "请先在页面上确认以下事项再提交："
            + "、".join(CONFIRMATION_LABELS.get(item, item) for item in missing)
        )


# --------------------------------------------------------------------------- #
# 查询与归属
# --------------------------------------------------------------------------- #


def visible_routes():
    """所有访客可见的公开路线（只查公开表，不借私有 FK 取数）。"""

    return PublicRoute.objects.filter(status=PublicStatus.PUBLISHED)


def own_public_route(user, route_id) -> PublicRoute:
    route = PublicRoute.objects.filter(pk=route_id, owner=user).first()
    if route is None:
        raise NotFoundOrForbidden("公开路线不存在或不属于当前用户。")
    return route


def get_visible_route(route_id) -> PublicRoute:
    route = visible_routes().filter(pk=route_id).first()
    if route is None:
        raise NotFoundOrForbidden("公开路线不存在或当前不可见。")
    return route


def own_comment(user, comment_id) -> PublicRouteComment:
    comment = PublicRouteComment.objects.filter(pk=comment_id, author=user).first()
    if comment is None:
        raise NotFoundOrForbidden("评论不存在或不属于当前用户。")
    return comment


# --------------------------------------------------------------------------- #
# 发布前复核
# --------------------------------------------------------------------------- #


def publishable_plan(trip: Trip, *, plan_id=None):
    """选择当前采用的完整计划或本行程的完整草稿。"""

    if trip.multiday_id:
        raise InvalidInput("跨日行程暂不支持公开分享。")
    adopted = trip.adopted_plan
    if (
        adopted and adopted.trip_id == trip.pk and adopted.mode == PlanMode.INITIAL
        and (plan_id is None or plan_id == adopted.pk)
    ):
        return adopted
    plans = trip.plans.filter(kind=PlanKind.DRAFT, mode=PlanMode.INITIAL)
    if plan_id is not None:
        plan = plans.filter(pk=plan_id).first()
        if plan is None:
            raise InvalidInput("请选择本行程已采用的完整路线或完整草稿。")
    else:
        plan = plans.order_by("-version_no").first()
    if plan is None:
        raise InvalidInput("还没有可发布的完整初始计划；请先生成或采用一份初始方案。")
    return plan


def review_for_publish(trip: Trip, plan) -> tuple[dict, list[str]]:
    """发布前复核：重新统一核算 + 条件/资料依赖/启用检查。返回 (结果字典, 阻断原因)。

    返回的 `used_versions`/`used_legs` 来自**本次重新核算的快照**，因此公开版本绑定的是
    这次核算真正用到的资料与路段，不会出现混合依据。有阻断项时不做核算，也不给依据。
    """

    blockers: list[str] = []
    if trip.status == TripStatus.FINISHED:
        blockers.append("已结束行程不能发布公开路线。")
    condition = trip.current_condition
    if condition is None:
        blockers.append("请先确认条件再发布。")
    elif plan.condition_version_id != condition.pk:
        blockers.append("计划依据的条件版本已不是当前确认条件，请重新确认并核算。")
    if not plan.order:
        blockers.append("计划没有景点顺序，不能发布。")

    # 资料依赖：计划记录的资料修订号必须还是当前修订号，且逐项依据仍是最新有效依据。
    current_catalog = int(CatalogState.current())
    if int(plan.catalog_revision or 0) != current_catalog:
        blockers.append(
            f"计划依据的公共资料修订号已变化（{plan.catalog_revision} → {current_catalog}）："
            "请按最新有效资料重新确认条件并重新核算后再发布。"
        )
    if plan.used_versions or plan.used_legs:
        problems = calc_adapter.dependency_problems(
            trip=trip,
            used_versions=plan.used_versions,
            used_legs=plan.used_legs,
            mode=PlanMode.INITIAL,
            order=list(plan.order),
            origin_code=condition.origin.code if condition is not None else None,
        )
        if problems:
            blockers.append("计划记录的资料依据已不是当前有效依据：" + "；".join(problems))

    disabled = set(
        Place.objects.filter(code__in=list(plan.order), is_enabled=False).values_list("code", flat=True)
    )
    if disabled:
        blockers.append("以下景点已停用，不能发布：" + "、".join(sorted(disabled)))

    reviewed: dict = {
        "result": {},
        "basis": {},
        "plan": plan,
        "used_versions": {},
        "used_legs": {},
        "catalog_revision": current_catalog,
    }
    if not blockers:
        result, snapshot, extra = run_calculation(
            trip=trip, condition=condition, order=list(plan.order), mode=PlanMode.INITIAL
        )
        result_snapshot = result_to_dict(result, extra_conflicts=extra)
        reviewed["result"] = result_snapshot
        reviewed["used_versions"] = {str(code): int(pk) for code, pk in (snapshot.used_versions or {}).items()}
        reviewed["used_legs"] = {str(key): int(pk) for key, pk in (snapshot.used_legs or {}).items()}
        reviewed["catalog_revision"] = int(snapshot.catalog_revision)
        if not result_snapshot.get("formally_passed"):
            reasons = "、".join(item["message"] for item in result_snapshot.get("conflicts", [])[:3])
            blockers.append("重新核算未通过，不能发布" + (f"：{reasons}" if reasons else "。"))
        reviewed["basis"] = {
            "trip_revision": trip.revision,
            "trip_status": trip.status,
            "plan_id": plan.pk,
            "plan_version_no": plan.version_no,
            "condition_version_id": plan.condition_version_id,
            "catalog_revision": int(snapshot.catalog_revision),
            # 内部保存**精确**依据：访客投影里不出现这些私有 id
            "used_versions": dict(reviewed["used_versions"]),
            "used_legs": dict(reviewed["used_legs"]),
            "formally_passed": bool(result_snapshot.get("formally_passed")),
            "fully_calculable": bool(result_snapshot.get("fully_calculable")),
            "checked_at": timezone.now().isoformat(),
        }
    return reviewed, blockers


def _plan_basis_problems(*, trip: Trip, plan, reviewed: dict) -> list[str]:
    """比对「本次准备依据」与**当前**行程状态：条件、修订、状态与资料依据。

    这是提交点的唯一复查入口。读一次 `trip`（调用方必须在事务内传入**刚读出的行**），
    逐项与 `reviewed["basis"]` 比对；调用方随后还要用 `claim_write(basis.trip_revision)`
    对行程修订号做一次 CAS，作为线性化点。
    """

    basis = reviewed.get("basis") or {}
    problems: list[str] = []
    if int(basis.get("trip_revision", -1)) != int(trip.revision):
        problems.append("行程修订号已变化")
    if basis.get("condition_version_id") != plan.condition_version_id:
        problems.append("本次准备依据的条件版本与计划不一致")
    if trip.current_condition_id != plan.condition_version_id:
        problems.append("当前确认条件已不是该计划依据的条件版本")
    if basis.get("trip_status") != trip.status:
        problems.append("行程状态已变化")
    if int(basis.get("catalog_revision", -1)) != int(CatalogState.current()):
        problems.append("公共资料在准备之后发生变化")
    problems += calc_adapter.dependency_problems(
        trip=trip,
        used_versions=reviewed.get("used_versions") or {},
        used_legs=reviewed.get("used_legs") or {},
        mode=PlanMode.INITIAL,
        order=list(plan.order),
        origin_code=plan.condition_version.origin.code,
    )
    return problems


def _basis_from_previous(previous: PublicRouteVersion) -> dict:
    """从上一个公开版本恢复**精确**依据。

    旧格式的公开版本 basis 里可能没有 `used_versions`；此时按投影里保存的
    「景点编码 + 版本号」回查精确版本，**不猜最新**，因此仍是精确依据。
    """

    basis = dict(previous.basis or {})
    used = {str(code): int(pk) for code, pk in (basis.get("used_versions") or {}).items()}
    for stop in (previous.projection or {}).get("stops") or []:
        code = str(stop.get("code") or "")
        version_no = stop.get("version_no")
        if not code or code in used or version_no is None:
            continue
        pk = (
            PlaceVersion.objects.filter(place__code=code, version_no=version_no)
            .values_list("pk", flat=True)
            .first()
        )
        if pk is not None:
            used[code] = int(pk)
    if used:
        basis["used_versions"] = used
    return basis


# --------------------------------------------------------------------------- #
# 发布 / 更新
# --------------------------------------------------------------------------- #


def publish_route(
    *,
    user,
    trip: Trip,
    expected_revision: int,
    request_key: str,
    title: str,
    summary: str,
    plan_id=None,
    confirmed_fields=(),
) -> tuple[dict, bool]:
    """首次发布：完整复核后生成不可变公开版本。

    确认契约在**服务端强制**：`confirmed_fields` 必须包含 `PUBLISH_CONFIRMATIONS`
    （字段清单 + 核算结论），与预览页展示的内容一一对应。
    """

    confirmed = sorted(str(item) for item in (confirmed_fields or ()))
    payload = {
        "action": "publish",
        "trip": trip.pk,
        "plan": int(plan_id) if plan_id else None,
        "title": str(title),
        "summary": str(summary),
        "fields": confirmed,
    }

    def prepare() -> dict:
        require_confirmations(confirmed, PUBLISH_CONFIRMATIONS)
        trip.refresh_from_db()
        if trip.owner_id != user.pk:
            raise NotFoundOrForbidden("行程不存在或不属于当前用户。")
        if expected_revision != trip.revision:
            raise InvalidInput("页面已过期，请刷新后重试。")
        plan = publishable_plan(trip, plan_id=plan_id)
        reviewed, blockers = review_for_publish(trip, plan)
        if blockers:
            raise StateNotAllowed("；".join(blockers))
        clean_title = str(title or "").strip()
        if not clean_title:
            raise InvalidInput("请填写公开标题。")
        clean_title = clean_title[:80]
        clean_summary = str(summary or "").strip()[:2000]
        nickname = _public_nickname(user)
        origin = plan.condition_version.origin
        origin_kind, dataset_note = dataset_metadata_for_origin(origin)
        projection = build_projection(
            title=clean_title,
            summary=clean_summary,
            author_nickname=nickname,
            origin_kind=origin_kind,
            dataset_note=dataset_note,
            order=list(plan.order),
            origin_code=plan.condition_version.origin.code,
            depart_sod=plan.condition_version.depart_sod,
            deadline_sod=plan.condition_version.deadline_sod,
            used_versions=reviewed["used_versions"],
            catalog_revision=reviewed["catalog_revision"],
        )
        unsafe = projection_is_safe(projection)
        if unsafe:
            raise InvalidInput("公开字段自检未通过：" + "、".join(unsafe))
        return {
            "trip": trip,
            "plan": plan,
            "reviewed": reviewed,
            "projection": projection,
            "title": clean_title,
            "summary": clean_summary,
            "nickname": nickname,
            "user": user,
            "origin_kind": origin_kind,
            "dataset_note": dataset_note,
        }

    def action(prepared) -> dict:
        trip_row = prepared["trip"]
        plan = prepared["plan"]
        reviewed = prepared["reviewed"]
        with transaction.atomic():
            # 提交点：读**当前**行程行，逐项比对本次准备依据，再用 claim_write 的 CAS 兜底。
            fresh = (
                Trip.objects.filter(pk=trip_row.pk)
                .values("revision", "status", "current_condition_id")
                .first()
            )
            if fresh is None:
                raise NotFoundOrForbidden("行程不存在或不属于当前用户。")
            if fresh["current_condition_id"] != plan.condition_version_id:
                raise InvalidInput("准备发布之后确认条件已变化，请重新复核后再发布。")
            problems = _plan_basis_problems(trip=trip_row, plan=plan, reviewed=reviewed)
            if problems:
                raise InvalidInput("准备发布之后依据已变化，请重新复核后再发布：" + "；".join(problems))
            # 线性化点：带预期修订号的条件更新；期间的行程写入会使它失败。
            trip_row.claim_write(reviewed["basis"]["trip_revision"])
            route = PublicRoute.objects.create(
                owner=prepared["user"],
                source_trip=trip_row,
                source_plan=plan,
                title=prepared["title"],
                summary=prepared["summary"],
                author_nickname=prepared["nickname"],
                status=PublicStatus.PUBLISHED,
                origin_kind=prepared["origin_kind"],
                dataset_note=prepared["dataset_note"],
            )
            version = PublicRouteVersion.objects.create(
                public_route=route,
                version_no=1,
                projection=prepared["projection"],
                basis=reviewed["basis"],
            )
            route.latest_version = version
            route.revision = 1
            route.save(update_fields=["latest_version", "revision"])
        return {"ok": True, "route_id": route.pk, "version_no": 1, "title": route.title}

    return run_idempotent(
        owner=user, scope="publish", key=request_key, payload=payload, prepare=prepare, action=action
    )


def update_public_route(
    *,
    user,
    route: PublicRoute,
    expected_revision: int,
    request_key: str,
    title: str | None = None,
    summary: str | None = None,
    plan_id=None,
    confirmed_fields=(),
) -> tuple[dict, bool]:
    """更新公开副本。

    - **只改标题介绍**：同样生成新的不可变公开版本。公开页读的是「最新版本投影」，
      只改主表会让访客继续看到旧文本；新版本以**上一个公开版本**为基准替换文本字段，
      计划内容原样保留，也不重读任何私人数据（不会把私人编辑悄悄同步到公开副本）。
    - **更新计划**：必须确认 `PLAN_UPDATE_CONFIRMATIONS`；按当前条件与资料重新核算，
      通过后生成新的不可变公开版本，并在写入前复查准备之后发生的变化。
    """

    confirmed = sorted(str(item) for item in (confirmed_fields or ()))
    # 指定了 plan_id，或确认项里含 "plan"，都算「要更新计划」；
    # 只改标题介绍时两者都不给。这样不会因为漏勾确认项就把计划更新悄悄降级成改文本。
    plan_update = plan_id is not None or "plan" in confirmed
    payload = {
        "action": "update-public",
        "route": route.pk,
        "title": title,
        "summary": summary,
        "plan": int(plan_id) if plan_id else None,
        "fields": confirmed,
    }

    def prepare() -> dict:
        route.refresh_from_db()
        if route.owner_id != user.pk:
            raise NotFoundOrForbidden("公开路线不存在或不属于当前用户。")
        if route.status not in {PublicStatus.PUBLISHED, PublicStatus.HIDDEN}:
            raise StateNotAllowed("只有已公开或已被下架的副本可以更新。")
        if expected_revision != route.revision:
            raise InvalidInput("页面已过期，请刷新后重试。")
        clean_title = (route.title if title is None else str(title).strip())[:80]
        clean_summary = (route.summary if summary is None else str(summary).strip())[:2000]
        if not clean_title:
            raise InvalidInput("公开标题不能为空。")

        data = {
            "title": clean_title,
            "summary": clean_summary,
            "plan": None,
            "trip": None,
            "reviewed": None,
            "projection": None,
        }
        if plan_update:
            require_confirmations(confirmed, PLAN_UPDATE_CONFIRMATIONS)
            if route.source_trip is None:
                raise InvalidInput("该公开副本已与私人行程解除关联，无法再更新计划。")
            trip = route.source_trip
            if trip.owner_id != user.pk:
                raise NotFoundOrForbidden("源行程不属于当前用户。")
            plan = publishable_plan(trip, plan_id=plan_id)
            reviewed, blockers = review_for_publish(trip, plan)
            if blockers:
                raise StateNotAllowed("；".join(blockers))
            origin_kind, dataset_note = dataset_metadata_for_origin(plan.condition_version.origin)
            projection = build_projection(
                title=clean_title,
                summary=clean_summary,
                author_nickname=route.author_nickname or _public_nickname(user),
                origin_kind=origin_kind,
                dataset_note=dataset_note,
                order=list(plan.order),
                origin_code=plan.condition_version.origin.code,
                depart_sod=plan.condition_version.depart_sod,
                deadline_sod=plan.condition_version.deadline_sod,
                used_versions=reviewed["used_versions"],
                catalog_revision=reviewed["catalog_revision"],
            )
            unsafe = projection_is_safe(projection)
            if unsafe:
                raise InvalidInput("公开字段自检未通过：" + "、".join(unsafe))
            data.update({
                "plan": plan,
                "trip": trip,
                "reviewed": reviewed,
                "projection": projection,
                "origin_kind": origin_kind,
                "dataset_note": dataset_note,
            })
        return data

    def action(prepared) -> dict:
        with transaction.atomic():
            # 公开副本修订号 CAS：条件更新同时取得写锁，使并发更新可线性化。
            if not PublicRoute.objects.filter(pk=route.pk, revision=expected_revision).update(
                revision=expected_revision + 1
            ):
                raise InvalidInput("页面已过期，请刷新后重试。")
            fresh = PublicRoute.objects.get(pk=route.pk)
            previous = fresh.versions.order_by("-version_no").first()
            next_no = (previous.version_no + 1) if previous is not None else 1
            if prepared["plan"] is not None:
                # 计划更新：提交点复查行程条件、修订、状态和资料依据，
                # 并用行程修订号 CAS 兜底。任一不成立都拒绝，且**不产生**新的公开版本。
                trip_row = prepared["trip"]
                trip_fresh = (
                    Trip.objects.filter(pk=trip_row.pk)
                    .values("revision", "status", "current_condition_id")
                    .first()
                )
                if trip_fresh is None:
                    raise NotFoundOrForbidden("源行程不属于当前用户。")
                problems = _plan_basis_problems(
                    trip=trip_row, plan=prepared["plan"], reviewed=prepared["reviewed"]
                )
                if problems:
                    raise InvalidInput("准备更新之后依据已变化，请重新复核后再更新：" + "；".join(problems))
                trip_row.claim_write(prepared["reviewed"]["basis"]["trip_revision"])
                projection = prepared["projection"]
                basis = dict(prepared["reviewed"]["basis"], change="plan")
            else:
                if previous is None:
                    raise InvalidInput("该公开副本还没有公开版本，无法只改标题介绍。")
                projection = metadata_projection(
                    previous.projection,
                    title=prepared["title"],
                    summary=prepared["summary"],
                    author_nickname=fresh.author_nickname or _public_nickname(user),
                    dataset_note=fresh.dataset_note,
                    origin_kind=fresh.origin_kind,
                )
                unsafe = projection_is_safe(projection)
                if unsafe:
                    raise InvalidInput("公开字段自检未通过：" + "、".join(unsafe))
                basis = _basis_from_previous(previous)
                basis.update(
                    {
                        "change": "metadata-only",
                        "based_on_version_no": previous.version_no,
                        "checked_at": timezone.now().isoformat(),
                    }
                )
            version = PublicRouteVersion.objects.create(
                public_route=fresh, version_no=next_no, projection=projection, basis=basis
            )
            fresh.latest_version = version
            fresh.title = prepared["title"]
            fresh.summary = prepared["summary"]
            # revision 已由上面的 CAS 更新语句推进，这里不再重复加一。
            fields = ["title", "summary", "updated_at", "latest_version"]
            if prepared["plan"] is not None:
                fresh.source_plan = prepared["plan"]
                fresh.origin_kind = prepared["origin_kind"]
                fresh.dataset_note = prepared["dataset_note"]
                fields.extend(["source_plan", "origin_kind", "dataset_note"])
            fresh.save(update_fields=fields)
        return {
            "ok": True,
            "route_id": fresh.pk,
            "revision": fresh.revision,
            "version_no": version.version_no,
            "plan_updated": prepared["plan"] is not None,
        }

    return run_idempotent(
        owner=user, scope=f"public:{route.pk}", key=request_key, payload=payload, prepare=prepare, action=action
    )


def withdraw_route(*, user, route: PublicRoute, expected_revision: int, request_key: str) -> tuple[dict, bool]:
    def action(_prepared=None) -> dict:
        with transaction.atomic():
            fresh = PublicRoute.objects.get(pk=route.pk)
            if fresh.owner_id != user.pk:
                raise NotFoundOrForbidden("公开路线不存在或不属于当前用户。")
            if fresh.revision != expected_revision:
                raise InvalidInput("页面已过期，请刷新后重试。")
            if fresh.status != PublicStatus.PUBLISHED:
                raise StateNotAllowed("只有发布中的公开路线可以撤回。")
            fresh.status = PublicStatus.WITHDRAWN
            fresh.withdrawn_at = timezone.now()
            fresh.revision += 1
            fresh.save(update_fields=["status", "withdrawn_at", "revision", "updated_at"])
        return {"ok": True, "route_id": fresh.pk, "status": fresh.status}

    return run_idempotent(
        owner=user,
        scope=f"public:{route.pk}",
        key=request_key,
        payload={"action": "withdraw", "route": route.pk, "revision": int(expected_revision)},
        action=action,
    )


def delete_route(*, user, route: PublicRoute, expected_revision: int, request_key: str) -> tuple[dict, bool]:
    """本人逻辑删除公开副本；他人已生成的草稿不受影响。"""

    def action(_prepared=None) -> dict:
        with transaction.atomic():
            fresh = PublicRoute.objects.get(pk=route.pk)
            if fresh.owner_id != user.pk:
                raise NotFoundOrForbidden("公开路线不存在或不属于当前用户。")
            if fresh.revision != expected_revision:
                raise InvalidInput("页面已过期，请刷新后重试。")
            if fresh.status == PublicStatus.DELETED:
                raise StateNotAllowed("该公开路线已经删除。")
            fresh.status = PublicStatus.DELETED
            fresh.deleted_at = timezone.now()
            fresh.revision += 1
            fresh.save(update_fields=["status", "deleted_at", "revision", "updated_at"])
        return {"ok": True, "route_id": fresh.pk, "status": fresh.status}

    return run_idempotent(
        owner=user,
        scope=f"public:{route.pk}",
        key=request_key,
        payload={"action": "delete-public", "route": route.pk, "revision": int(expected_revision)},
        action=action,
    )


def _public_nickname(user) -> str:
    profile = getattr(user, "profile", None)
    nickname = (getattr(profile, "nickname", "") or "").strip()
    return (nickname or "旅行者")[:40]


# --------------------------------------------------------------------------- #
# 独立复制
# --------------------------------------------------------------------------- #


def copy_public_route(*, user, route: PublicRoute, request_key: str) -> tuple[dict, bool]:
    """把可见公开路线复制为本人**未开始、未通过**的新草稿（使用最新有效资料）。

    复制做三件可核查的事，让新用户真能走通流程，而不是只拿到一个空壳：

    1. 写下**参考顺序**（`Trip.reference_order`），工作台用它预填编排框；
    2. 把其中**当前启用**的景点加入本人的候选清单（可自行移除）——
       `save_draft_order` 只接受本人已确认的候选，不加入就永远存不下草稿；
    3. 明确列出**已停用或缺少资料**的景点，缺什么显示什么。

    不继承原通过标记、实际付款、预算、休息/预约或任何执行事实。
    """

    payload = {"action": "copy", "route": route.pk}

    def prepare() -> dict:
        route.refresh_from_db()
        if not route.is_visible:
            raise NotFoundOrForbidden("公开路线不存在或当前不可见。")
        version = route.latest_version
        if version is None:
            raise InvalidInput("该公开路线没有可复制的版本。")
        stops = [item for item in (version.projection.get("stops") or []) if item.get("code")]
        if not stops:
            raise InvalidInput("该公开路线没有景点顺序，无法复制。")
        codes = [str(item["code"]) for item in stops]
        enabled = list(Place.objects.filter(code__in=codes, is_enabled=True))
        enabled_codes = {place.code for place in enabled}
        missing = [code for code in codes if code not in enabled_codes]
        return {
            "route": route,
            "codes": codes,
            "missing": missing,
            "enabled": enabled,
            "stops": [
                {
                    "code": str(item["code"]),
                    "name": str(item.get("name") or item["code"]),
                    "standard_ticket_cents": item.get("standard_ticket_cents"),
                    "available": str(item["code"]) in enabled_codes,
                }
                for item in stops
            ],
        }

    def action(prepared) -> dict:
        codes = prepared["codes"]
        missing = prepared["missing"]
        with transaction.atomic():
            trip = Trip.objects.create(
                owner=user,
                name=f"复制：{prepared['route'].title}"[:80],
                trip_date=timezone.localdate(),
                # 只保留参考顺序：条件、预算、休息与预约都要本人重新确认
                reference_order=codes,
            )
            added: list[str] = []
            for place in prepared["enabled"]:
                if place.kind != PlaceKind.ATTRACTION:
                    continue
                _entry, created = CandidateEntry.objects.get_or_create(owner=user, place=place)
                if created:
                    added.append(place.code)
        return {
            "ok": True,
            "trip_id": trip.pk,
            "reference_order": codes,
            "reference_stops": prepared["stops"],
            "missing_or_disabled": missing,
            "candidates_added": sorted(added),
            "next_steps": [
                "在工作台按你自己的日期、起返、预算、兴趣与休息重新确认条件",
                "用预填的参考顺序保存草稿，再核算生成预览",
                "核算通过后才决定是否采用；发布前还会再核算一次",
            ],
            "note": "复制的是公开路线的顺序与公开计划信息；日期、起返、预算、休息与预约需要你重新确认，"
                    "不继承原通过标记、实际付款或历史事实。",
        }

    return run_idempotent(
        owner=user, scope="copy", key=request_key, payload=payload, prepare=prepare, action=action
    )


def save_remaining_as_draft(
    *, user, trip: Trip, expected_revision: int, request_key: str, confirmed_fields=()
) -> tuple[dict, bool]:
    """剩余方案「另存完整草稿用于发布」→ 本人**新的未开始行程**。

    为什么必须是新行程：执行中的行程不能独立改日期与起点（`planning` 已有该约束），
    在原行程上建 INITIAL 草稿既补不齐新的完整单日条件，也可能直接沿用旧条件发布。
    因此这里另存为本人新的 `not_started` 行程：只保留**参考顺序**与最新资料状态，
    不继承 `current_condition`/`adopted`/实际付款/执行事实；之后由本人用工作台或复制落地页
    重新填写日期、起点与全部条件，再生成完整初始草稿与核算。原行程与事实一律不动。

    另存**不等于**已确认：仍要显式确认「之后按最新有效资料重新确认条件并重新核算」。
    """

    confirmed = sorted(str(item) for item in (confirmed_fields or ()))
    payload = {"action": "save-full-draft", "trip": trip.pk, "fields": confirmed}

    def prepare() -> dict:
        require_confirmations(confirmed, FULL_DRAFT_CONFIRMATIONS)
        trip.refresh_from_db()
        if trip.owner_id != user.pk:
            raise NotFoundOrForbidden("行程不存在或不属于当前用户。")
        if expected_revision != trip.revision:
            raise InvalidInput("页面已过期，请刷新后重试。")
        # 剩余方案可能是 GA 生成的预览（还没有落成计划版本）：
        # 优先用已保存的剩余计划版本，没有则退回当前待执行顺序（pending_order）。
        plan = trip.plans.filter(mode=PlanMode.REMAINING).order_by("-version_no").first()
        order = list(plan.order) if plan is not None and plan.order else list(planning_services.pending_order(trip))
        if not order:
            raise InvalidInput("还没有可用的剩余顺序可以另存；请先生成剩余方案或手工编排。")
        places = {place.code: place for place in Place.objects.filter(code__in=order)}
        missing = [code for code in order if code not in places or not places[code].is_enabled]
        enabled = [places[code] for code in order if code in places and places[code].is_enabled]
        return {"trip": trip, "plan": plan, "order": order, "missing": missing, "enabled": enabled}

    def action(prepared) -> dict:
        trip_row = prepared["trip"]
        order = list(prepared["order"])
        with transaction.atomic():
            new_trip = Trip.objects.create(
                owner=user,
                name=f"{trip_row.name}（另存完整草稿）"[:80],
                trip_date=timezone.localdate(),
                # 只保留参考顺序：条件、日期、起点、预算、休息与预约都要本人重新确认
                reference_order=order,
            )
            added: list[str] = []
            for place in prepared["enabled"]:
                if place.kind != PlaceKind.ATTRACTION:
                    continue
                _entry, created = CandidateEntry.objects.get_or_create(owner=user, place=place)
                if created:
                    added.append(place.code)
        return {
            "ok": True,
            "trip_id": new_trip.pk,
            "source_trip_id": trip_row.pk,
            "reference_order": order,
            "missing_or_disabled": prepared["missing"],
            "candidates_added": sorted(added),
            "next_steps": [
                "打开这份新行程，按你自己的日期、起点、预算、兴趣与休息重新确认条件",
                "用预填的参考顺序保存草稿，再核算生成预览",
                "发布时还会再按最新有效资料核算一次",
            ],
            "note": "已另存为你自己的新行程（未开始）：请重新填写日期、起点与全部条件后再核算与发布；"
                    "不继承原行程的条件版本、采用计划、实际付款与执行事实。",
        }

    return run_idempotent(
        owner=user, scope=f"remaining:{trip.pk}", key=request_key, payload=payload, prepare=prepare, action=action
    )


# --------------------------------------------------------------------------- #
# 评论
# --------------------------------------------------------------------------- #


def add_comment(*, user, route: PublicRoute, body: str, request_key: str) -> tuple[dict, bool]:
    def prepare() -> dict:
        route.refresh_from_db()
        if not route.is_visible:
            raise NotFoundOrForbidden("公开路线不存在或当前不可见。")
        text = str(body or "").strip()
        if not text:
            raise InvalidInput("评论内容不能为空。")
        return {"route": route, "body": text[:1000]}

    def action(prepared) -> dict:
        comment = PublicRouteComment.objects.create(
            public_route=prepared["route"], author=user, body=prepared["body"]
        )
        return {"ok": True, "comment_id": comment.pk}

    return run_idempotent(
        owner=user, scope=f"comment:{route.pk}", key=request_key, payload={"body": str(body)}, prepare=prepare, action=action
    )


def edit_comment(*, user, comment: PublicRouteComment, body: str, expected_revision: int, request_key: str) -> tuple[dict, bool]:
    """作者独立编辑；被管理员隐藏的评论**不能**借此恢复公开。"""

    def prepare() -> dict:
        comment.refresh_from_db()
        if comment.author_id != user.pk:
            raise NotFoundOrForbidden("评论不存在或不属于当前用户。")
        if comment.status == CommentStatus.DELETED:
            raise StateNotAllowed("已删除的评论不能编辑。")
        if comment.revision != expected_revision:
            raise InvalidInput("页面已过期，请刷新后重试。")
        text = str(body or "").strip()
        if not text:
            raise InvalidInput("评论内容不能为空。")
        return {"comment": comment, "body": text[:1000]}

    def action(prepared) -> dict:
        row = prepared["comment"]
        with transaction.atomic():
            fresh = PublicRouteComment.objects.get(pk=row.pk)
            if fresh.revision != expected_revision:
                raise InvalidInput("页面已过期，请刷新后重试。")
            fresh.body = prepared["body"]
            fresh.edited_at = timezone.now()
            fresh.revision += 1
            # 状态保持原样：被隐藏的评论编辑后仍然是隐藏
            fresh.save(update_fields=["body", "edited_at", "revision"])
        return {"ok": True, "comment_id": fresh.pk, "status": fresh.status}

    return run_idempotent(
        owner=user,
        scope=f"comment:{comment.pk}",
        key=request_key,
        payload={"action": "edit", "body": str(body), "revision": int(expected_revision)},
        prepare=prepare,
        action=action,
    )


def delete_comment(
    *,
    user,
    comment: PublicRouteComment,
    request_key: str,
    expected_revision: int | None = None,
) -> tuple[dict, bool]:
    payload: dict[str, object] = {"action": "delete-comment", "comment": comment.pk}
    if expected_revision is not None:
        payload["revision"] = int(expected_revision)

    def action(_prepared=None) -> dict:
        with transaction.atomic():
            fresh = PublicRouteComment.objects.get(pk=comment.pk)
            if fresh.author_id != user.pk:
                raise NotFoundOrForbidden("评论不存在或不属于当前用户。")
            if expected_revision is not None:
                if fresh.status == CommentStatus.DELETED:
                    raise StateNotAllowed("该评论已经删除。")
                if fresh.revision != expected_revision:
                    raise StaleRevision("页面已过期，请刷新后重试。")
            fresh.status = CommentStatus.DELETED
            fresh.revision += 1
            fresh.save(update_fields=["status", "revision"])
        return {"ok": True, "comment_id": fresh.pk, "status": fresh.status}

    return run_idempotent(
        owner=user,
        scope=f"comment:{comment.pk}",
        key=request_key,
        payload=payload,
        action=action,
    )


def route_comments(route: PublicRoute, *, include_hidden: bool = False):
    """公开评论读取；父路线不可见时关闭读取。"""

    if not route.is_visible:
        raise NotFoundOrForbidden("公开路线不存在或当前不可见。")
    query = route.comments.all()
    if not include_hidden:
        query = query.filter(status=CommentStatus.VISIBLE)
    return query


def public_route_comment_context(
    *,
    route: PublicRoute,
    user,
    page_number: int | str | None = None,
    query_dict=None,
) -> dict:
    """构造公开路线详情页评论区渲染上下文（倒序分页、本人可见隐藏评论与理由）。"""

    from catalog.reviews import build_comment_feed_context

    if not route.is_visible:
        raise NotFoundOrForbidden("公开路线不存在或当前不可见。")

    visible_count = PublicRouteComment.objects.filter(
        public_route=route,
        status=CommentStatus.VISIBLE,
    ).count()

    is_authenticated = bool(getattr(user, "is_authenticated", False))
    if is_authenticated:
        qs = PublicRouteComment.objects.filter(public_route=route).filter(
            Q(status=CommentStatus.VISIBLE) | Q(status=CommentStatus.HIDDEN, author=user)
        )
    else:
        qs = PublicRouteComment.objects.filter(public_route=route, status=CommentStatus.VISIBLE)

    qs = qs.select_related("author", "author__profile").order_by("-created_at", "-id")
    feed = build_comment_feed_context(
        queryset=qs,
        user=user,
        page_number=page_number,
        query_dict=query_dict,
        can_post=True,
        readonly=False,
        hidden_status=CommentStatus.HIDDEN,
        deleted_status=CommentStatus.DELETED,
    )
    return {
        "public_comment_count": visible_count,
        "comment_rows": feed["rows"],
        "comment_page_obj": feed["page_obj"],
        "comment_base_query": feed["base_query"],
        "comment_request_key": feed["request_key"],
        "comment_max_length": feed["max_length"],
        "comment_needs_nickname_hint": feed["needs_nickname_hint"],
    }


# --------------------------------------------------------------------------- #
# 审核（管理员）
# --------------------------------------------------------------------------- #


def review_takedown_route(*, actor, route: PublicRoute, reason: str) -> dict:
    """下架路线：只改可见状态并留审计，不冒写标题/路线。"""

    text = str(reason or "").strip()
    if not text:
        raise InvalidInput("请填写下架理由。")
    with transaction.atomic():
        fresh = PublicRoute.objects.get(pk=route.pk)
        before = fresh.status
        if before == PublicStatus.DELETED:
            raise StateNotAllowed("已删除的公开路线不能再下架。")
        fresh.status = PublicStatus.HIDDEN
        fresh.revision += 1
        fresh.save(update_fields=["status", "revision", "updated_at"])
        ReviewLog.objects.create(
            actor=actor,
            target_type="public_route",
            target_id=fresh.pk,
            action=ReviewAction.TAKEDOWN_ROUTE,
            reason=text[:200],
            before_status=before,
            after_status=fresh.status,
        )
    return {"ok": True, "route_id": fresh.pk, "before": before, "after": fresh.status}


def review_hide_comment(*, actor, comment: PublicRouteComment, reason: str, delete: bool = False) -> dict:
    text = str(reason or "").strip()
    if not text:
        raise InvalidInput("请填写处理理由。")
    action_kind = ReviewAction.DELETE_COMMENT if delete else ReviewAction.HIDE_COMMENT
    target_status = CommentStatus.DELETED if delete else CommentStatus.HIDDEN
    with transaction.atomic():
        fresh = PublicRouteComment.objects.get(pk=comment.pk)
        before = fresh.status
        fresh.status = target_status
        fresh.hidden_reason = text[:200]
        fresh.revision += 1
        fresh.save(update_fields=["status", "hidden_reason", "revision"])
        ReviewLog.objects.create(
            actor=actor,
            target_type="comment",
            target_id=fresh.pk,
            action=action_kind,
            reason=text[:200],
            before_status=before,
            after_status=fresh.status,
        )
    return {"ok": True, "comment_id": fresh.pk, "before": before, "after": fresh.status}


def review_hide_place_review(*, actor, review, reason: str) -> dict:
    """管理员隐藏景点评价，并写入 ReviewLog 留痕。"""

    from catalog.models import PlaceReview, ReviewStatus

    text = str(reason or "").strip()
    if not text:
        raise InvalidInput("请填写处理理由。")
    if len(text) > 200:
        raise InvalidInput("处理理由最多填写 200 个字。")
    with transaction.atomic():
        fresh = PlaceReview.objects.get(pk=review.pk)
        before = fresh.status
        if before == ReviewStatus.HIDDEN:
            raise StateNotAllowed("该评价当前已是隐藏状态，无需重复隐藏。")
        if before == ReviewStatus.DELETED:
            raise StateNotAllowed("已删除的评价无需再隐藏。")
        fresh.status = ReviewStatus.HIDDEN
        fresh.hidden_reason = text
        fresh.revision += 1
        fresh.save(update_fields=["status", "hidden_reason", "revision"])
        ReviewLog.objects.create(
            actor=actor,
            target_type="place_review",
            target_id=fresh.pk,
            action=ReviewAction.HIDE_PLACE_REVIEW,
            reason=text,
            before_status=before,
            after_status=fresh.status,
        )
    return {"ok": True, "review_id": fresh.pk, "before": before, "after": fresh.status}


def review_logs(limit: int = 50):
    return ReviewLog.objects.order_by("-created_at", "-id")[:limit]


def active_public_routes(trip: Trip):
    return trip.public_routes.filter(status=PublicStatus.PUBLISHED)
