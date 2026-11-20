"""轻量化管理门户视图：统一受 staff_member_required 保护。"""

from __future__ import annotations

from dataclasses import dataclass

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth import get_user_model, update_session_auth_hash
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from catalog.models import Place

from . import experiment_services, moderation_services, place_services, services, stats_services, user_services


@dataclass(frozen=True)
class PortalSection:
    key: str
    nav_label: str
    title: str
    summary: str
    empty_title: str
    empty_description: str
    icon: str


PORTAL_SECTIONS: tuple[PortalSection, ...] = (
    PortalSection(
        key="overview",
        nav_label="总览",
        title="日常运营概览",
        summary="集中查看景点资料、公开内容、规划运行与 AI 预算摘要。",
        empty_title="概览面板已就绪",
        empty_description="日常运营概览与 AI 预算面板正在接入，后续将在此展示核心业务摘要与系统状态。",
        icon="chart",
    ),
    PortalSection(
        key="places",
        nav_label="景点管理",
        title="景点管理",
        summary="维护真实景点与预设起点的票价、游玩时长、开放时段和启用状态。",
        empty_title="景点维护工作台待接入",
        empty_description="即将提供精简景点列表、快捷启停与不可变新版本表单；如需维护底表，可使用页脚备用入口。",
        icon="pin",
    ),
    PortalSection(
        key="routes",
        nav_label="公开路线",
        title="公开路线",
        summary="查看用户发布的公开路线列表与状态，对违规路线执行下架并记录处理理由与时间。",
        empty_title="公开路线工作台已就绪",
        empty_description="展示公开路线摘要与状态，支持关键词搜索、状态筛选与下架留痕。",
        icon="shield",
    ),
    PortalSection(
        key="comments",
        nav_label="用户评论",
        title="用户评论",
        summary="查看公开路线下的用户评论列表与状态，对违规评论执行隐藏并记录处理理由与时间。",
        empty_title="用户评论工作台已就绪",
        empty_description="展示用户评论正文摘要与状态，支持关键词搜索、状态筛选与隐藏留痕。",
        icon="message",
    ),
    PortalSection(
        key="stats",
        nav_label="运行统计",
        title="运行统计",
        summary="查看单日、跨日与 AI 助手规划的成功率、耗时与人民币估算花费。",
        empty_title="合并运行统计页待接入",
        empty_description="即将整合单日、跨日与 AI 助手规划统计及热门景点标签排行。",
        icon="chart",
    ),
    PortalSection(
        key="experiments",
        nav_label="算法对比",
        title="算法对比",
        summary="只读回看冻结实验批次中纯遗传算法与 AI 初始化的对照结论。",
        empty_title="算法对照结论页待接入",
        empty_description="即将只读展示冻结实验批次的纯遗传算法与 AI 初始化对照结论。",
        icon="search",
    ),
    PortalSection(
        key="users",
        nav_label="用户管理",
        title="用户管理",
        summary="维护普通用户与管理员账号的创建、编辑、启停与删除，不查看任何私人行程或对话。",
        empty_title="用户账号管理页已就绪",
        empty_description="提供普通用户与管理员账号的增删改查及防自锁守卫；如需核对底表，可使用页脚备用入口。",
        icon="person",
    ),
)

SECTION_BY_KEY = {item.key: item for item in PORTAL_SECTIONS}


@staff_member_required(login_url="accounts:admin_login")
@require_http_methods(["GET", "POST"])
def overview(request):
    budget_error = ""
    budget_input = ""
    if request.method == "POST":
        action = request.POST.get("action", "update")
        budget_input = request.POST.get("budget_yuan", "")
        ok, feedback = services.update_demo_budget(action=action, raw_yuan=budget_input)
        if ok:
            messages.success(request, feedback)
            return redirect("management:overview")
        budget_error = feedback

    context = services.build_overview_context()
    if not budget_error:
        budget_input = context["status"]["budget"]["budget_yuan"]
    context.update(
        {
            "section": SECTION_BY_KEY["overview"],
            "budget_error": budget_error,
            "budget_input": budget_input,
        }
    )
    return render(request, "management/overview.html", context)


@staff_member_required(login_url="accounts:admin_login")
@require_http_methods(["GET", "POST"])
def places(request):
    if request.method == "POST":
        ok, feedback = place_services.toggle_place_enabled(
            place_id=request.POST.get("place_id", ""),
            action=request.POST.get("action", ""),
        )
        if ok:
            messages.success(request, feedback)
        else:
            messages.error(request, feedback)
        query_string = place_services.build_places_query_string(
            kind_filter=request.POST.get("kind", "all"),
            query=request.POST.get("q", ""),
            page=request.POST.get("page", ""),
        )
        target_url = reverse("management:places")
        if query_string:
            target_url = f"{target_url}?{query_string}"
        return redirect(target_url)

    context = place_services.build_places_context(
        kind_filter=request.GET.get("kind", "all"),
        query=request.GET.get("q", ""),
        page_number=request.GET.get("page"),
    )
    context["section"] = SECTION_BY_KEY["places"]
    return render(request, "management/places.html", context)


@staff_member_required(login_url="accounts:admin_login")
@require_http_methods(["GET", "POST"])
def place_edit(request, place_id: int | None = None):
    place = None
    if place_id is not None:
        place = get_object_or_404(Place, pk=place_id, is_synthetic=False)

    form_errors: list[str] = []
    if request.method == "POST":
        ok, saved_place, messages_list = place_services.save_place_from_form(
            place=place,
            post_data=request.POST,
        )
        if ok and saved_place is not None:
            messages.success(request, messages_list[0])
            return redirect("management:places")
        form_errors = messages_list
        context = place_services.build_place_form_context(place=place, post_data=request.POST)
    else:
        context = place_services.build_place_form_context(place=place)

    context.update(
        {
            "section": SECTION_BY_KEY["places"],
            "form_errors": form_errors,
        }
    )
    return render(request, "management/place_form.html", context)


@staff_member_required(login_url="accounts:admin_login")
@require_http_methods(["GET"])
def users(request):
    context = user_services.build_users_context(
        actor=request.user,
        query=request.GET.get("q", ""),
        role_filter=request.GET.get("role", "all"),
        status_filter=request.GET.get("status", "all"),
        page_number=request.GET.get("page"),
    )
    context["section"] = SECTION_BY_KEY["users"]
    return render(request, "management/users.html", context)


def _get_target_user_or_404(user_id: int):
    User = get_user_model()
    return get_object_or_404(
        User.objects.select_related("profile").only(
            "id",
            "username",
            "password",
            "is_staff",
            "is_superuser",
            "is_active",
            "date_joined",
            "last_login",
            "profile__nickname",
        ),
        pk=user_id,
    )


@staff_member_required(login_url="accounts:admin_login")
@require_http_methods(["GET", "POST"])
def user_create(request):
    form_errors: list[str] = []
    if request.method == "POST":
        ok, saved_user, messages_list = user_services.create_user_from_form(post_data=request.POST)
        if ok and saved_user is not None:
            messages.success(request, messages_list[0])
            return redirect("management:users")
        form_errors = messages_list
        context = user_services.build_user_form_context(actor=request.user, post_data=request.POST)
    else:
        context = user_services.build_user_form_context(actor=request.user)

    context.update(
        {
            "section": SECTION_BY_KEY["users"],
            "form_errors": form_errors,
        }
    )
    return render(request, "management/user_form.html", context)


@staff_member_required(login_url="accounts:admin_login")
@require_http_methods(["GET", "POST"])
def user_edit(request, user_id: int):
    target_user = _get_target_user_or_404(user_id)
    form_errors: list[str] = []
    if request.method == "POST":
        ok, saved_user, password_changed, messages_list = user_services.update_user_from_form(
            actor=request.user,
            target_user_id=target_user.pk,
            post_data=request.POST,
        )
        if ok and saved_user is not None:
            if password_changed and saved_user.pk == request.user.pk:
                update_session_auth_hash(request, saved_user)
            messages.success(request, messages_list[0])
            return redirect("management:users")
        form_errors = messages_list
        context = user_services.build_user_form_context(
            actor=request.user,
            target_user=target_user,
            post_data=request.POST,
        )
    else:
        context = user_services.build_user_form_context(actor=request.user, target_user=target_user)

    context.update(
        {
            "section": SECTION_BY_KEY["users"],
            "form_errors": form_errors,
        }
    )
    return render(request, "management/user_form.html", context)


@staff_member_required(login_url="accounts:admin_login")
@require_http_methods(["GET", "POST"])
def user_delete(request, user_id: int):
    target_user = _get_target_user_or_404(user_id)
    delete_error = ""
    if request.method == "POST":
        ok, feedback = user_services.delete_user_account(
            actor=request.user,
            target_user_id=target_user.pk,
        )
        if ok:
            messages.success(request, feedback)
            return redirect("management:users")
        delete_error = feedback

    context = user_services.build_user_delete_context(actor=request.user, target_user=target_user)
    context.update(
        {
            "section": SECTION_BY_KEY["users"],
            "delete_error": delete_error,
        }
    )
    return render(request, "management/user_delete.html", context)


@staff_member_required(login_url="accounts:admin_login")
@require_http_methods(["GET", "POST"])
def user_batch_delete(request):
    delete_error = ""
    if request.method == "POST":
        raw_ids = request.POST.getlist("user_ids")
        ok, feedback = user_services.delete_users_batch(
            actor=request.user,
            raw_user_ids=raw_ids,
        )
        if ok:
            messages.success(request, feedback)
            return redirect("management:users")
        delete_error = feedback
    else:
        raw_ids = request.GET.getlist("user_ids")

    context = user_services.build_users_batch_delete_context(
        actor=request.user,
        raw_user_ids=raw_ids,
    )
    if request.method == "GET" and not context["items"]:
        messages.error(
            request,
            "包含无效的用户标识。" if context["has_invalid"] else "请先勾选至少一个要删除的用户账号。",
        )
        return redirect("management:users")

    context.update(
        {
            "section": SECTION_BY_KEY["users"],
            "delete_error": delete_error,
        }
    )
    return render(request, "management/user_batch_delete.html", context)


@staff_member_required(login_url="accounts:admin_login")
@require_http_methods(["GET", "POST"])
def routes(request):
    if request.method == "POST":
        ok, feedback = moderation_services.moderate_route(
            actor=request.user,
            action=request.POST.get("action", ""),
            target_id=request.POST.get("target_id", ""),
            reason=request.POST.get("reason", ""),
        )
        if ok:
            messages.success(request, feedback)
        else:
            messages.error(request, feedback)
        query_string = moderation_services.build_routes_query_string(
            status_filter=request.POST.get("status", "all"),
            query=request.POST.get("q", ""),
            page=request.POST.get("page", ""),
        )
        target_url = reverse("management:routes")
        if query_string:
            target_url = f"{target_url}?{query_string}"
        return redirect(target_url)

    context = moderation_services.build_routes_context(
        status_filter=request.GET.get("status", "all"),
        query=request.GET.get("q", ""),
        page_number=request.GET.get("page"),
    )
    context["section"] = SECTION_BY_KEY["routes"]
    return render(request, "management/routes.html", context)


@staff_member_required(login_url="accounts:admin_login")
@require_http_methods(["GET", "POST"])
def comments(request):
    if request.method == "POST":
        active_tab = moderation_services.normalize_comments_tab(
            request.POST.get("tab") or request.GET.get("tab")
        )
        if active_tab == moderation_services.COMMENT_TAB_PLACE_REVIEWS:
            ok, feedback = moderation_services.moderate_place_review(
                actor=request.user,
                action=request.POST.get("action", ""),
                target_id=request.POST.get("target_id", ""),
                reason=request.POST.get("reason", ""),
            )
        else:
            ok, feedback = moderation_services.moderate_comment(
                actor=request.user,
                action=request.POST.get("action", ""),
                target_id=request.POST.get("target_id", ""),
                reason=request.POST.get("reason", ""),
            )
        if ok:
            messages.success(request, feedback)
        else:
            messages.error(request, feedback)
        query_string = moderation_services.build_comments_query_string(
            tab=active_tab,
            status_filter=request.POST.get("status", "all"),
            query=request.POST.get("q", ""),
            page=request.POST.get("page", ""),
        )
        target_url = reverse("management:comments")
        if query_string:
            target_url = f"{target_url}?{query_string}"
        return redirect(target_url)

    active_tab = moderation_services.normalize_comments_tab(request.GET.get("tab"))
    context = moderation_services.build_comments_context(
        tab=active_tab,
        status_filter=request.GET.get("status", "all"),
        query=request.GET.get("q", ""),
        page_number=request.GET.get("page"),
    )
    context["section"] = SECTION_BY_KEY["comments"]
    return render(request, "management/comments.html", context)


@staff_member_required(login_url="accounts:admin_login")
@require_http_methods(["GET"])
def moderation(request):
    """兼容旧 /manage/moderation/ 入口：按 tab 重定向至公开路线或用户评论独立板块。"""

    tab = (request.GET.get("tab") or "").strip().lower()
    if tab == moderation_services.TAB_COMMENTS:
        target_url = reverse("management:comments")
        query_string = moderation_services.build_comments_query_string(
            status_filter=request.GET.get("status", "all"),
            query=request.GET.get("q", ""),
            page=request.GET.get("page"),
        )
    else:
        target_url = reverse("management:routes")
        query_string = moderation_services.build_routes_query_string(
            status_filter=request.GET.get("status", "all"),
            query=request.GET.get("q", ""),
            page=request.GET.get("page"),
        )
    if query_string:
        target_url = f"{target_url}?{query_string}"
    return redirect(target_url)


@staff_member_required(login_url="accounts:admin_login")
@require_http_methods(["GET"])
def stats(request):
    context = stats_services.build_stats_context(
        stream=request.GET.get("type", stats_services.STREAM_ALL),
        date_from=request.GET.get("date_from", ""),
        date_to=request.GET.get("date_to", ""),
        outcome=request.GET.get("outcome", "all"),
        page_number=request.GET.get("page"),
    )
    context["section"] = SECTION_BY_KEY["stats"]
    return render(request, "management/stats.html", context)


@staff_member_required(login_url="accounts:admin_login")
@require_http_methods(["GET"])
def experiments(request):
    context = experiment_services.build_experiments_context(
        batch_id=request.GET.get("batch", ""),
        task=request.GET.get("task", ""),
        seed=request.GET.get("seed", ""),
        page_number=request.GET.get("page"),
        show_details=request.GET.get("show_details", ""),
    )
    context["section"] = SECTION_BY_KEY["experiments"]
    return render(request, "management/experiments.html", context)


@staff_member_required(login_url="accounts:admin_login")
def section_placeholder(request, section: str = "overview"):
    spec = SECTION_BY_KEY.get(section)
    if spec is None:
        raise Http404("管理板块不存在。")
    return render(
        request,
        "management/placeholder.html",
        {"section": spec},
    )
