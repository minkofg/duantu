"""账号视图：注册、本人昵称、验证原密码后改密。"""

from __future__ import annotations

from urllib.parse import unquote, urlsplit

from django.contrib import messages
from django.contrib.auth import login, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import LoginView
from django.shortcuts import redirect, render
from django.urls import Resolver404, resolve, reverse_lazy
from django.views.decorators.cache import never_cache

from sharing.models import CommentStatus, PublicStatus

from .forms import AdminAuthenticationForm, ChangePasswordForm, NicknameForm, RegisterForm
from .models import Profile


class AdminLoginView(LoginView):
    template_name = "accounts/login.html"
    authentication_form = AdminAuthenticationForm
    next_page = reverse_lazy("management:overview")
    extra_context = {"admin_login": True}

    def get_redirect_url(self):
        target = super().get_redirect_url()
        if not target:
            return ""
        path = unquote(urlsplit(target).path)
        try:
            match = resolve(path)
        except Resolver404:
            return ""
        return target if match.namespace == "management" else ""


@never_cache
def register(request):
    if request.method == "POST":
        form = RegisterForm(request.POST)
        if form.is_valid():
            user = form.save()
            Profile.for_user(user)
            login(request, user)
            return redirect("planning:trip_list")
    else:
        form = RegisterForm()
    return render(request, "accounts/register.html", {"form": form})


@login_required
def profile(request):
    profile_obj = Profile.for_user(request.user)
    if request.method == "POST":
        form = NicknameForm(request.POST)
        if form.is_valid():
            profile_obj.nickname = form.cleaned_data["nickname"]
            profile_obj.save(update_fields=["nickname"])
            messages.success(request, "昵称已更新。")
            return redirect("accounts:profile")
    else:
        form = NicknameForm(initial={"nickname": profile_obj.nickname})
    user = request.user
    travel_cards = [
        ("我的行程", user.trips.filter(multiday__isnull=True).count() + user.multiday_plans.count(), "planning:trip_list"),
        ("收藏景点", user.candidates.count(), "planning:candidates"),
        ("公开中路线", user.public_routes.filter(status=PublicStatus.PUBLISHED).count(), "sharing:my_routes"),
        ("路线评论", user.public_comments.filter(status__in=(CommentStatus.VISIBLE, CommentStatus.HIDDEN)).count(), "sharing:my_comments"),
    ]
    return render(request, "accounts/profile.html", {
        "form": form,
        "profile": profile_obj,
        "travel_cards": travel_cards,
        "map_providers": Profile._meta.get_field("map_provider").choices,
    })


@login_required
def password_change(request):
    if request.method == "POST":
        form = ChangePasswordForm(request.user, request.POST)
        if form.is_valid():
            form.save()
            update_session_auth_hash(request, form.user)
            messages.success(request, "密码已修改。")
            return redirect("accounts:profile")
    else:
        form = ChangePasswordForm(request.user)
    return render(request, "accounts/password.html", {"form": form})
