"""账号视图：注册、本人昵称、验证原密码后改密。"""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth import login, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache

from .forms import ChangePasswordForm, NicknameForm, RegisterForm
from .models import Profile


@never_cache
def register(request):
    if request.method == "POST":
        form = RegisterForm(request.POST)
        if form.is_valid():
            user = form.save()
            profile = Profile.for_user(user)
            profile.nickname = form.cleaned_data.get("nickname") or user.get_username()
            profile.save(update_fields=["nickname"])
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
    return render(request, "accounts/profile.html", {"form": form, "profile": profile_obj})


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
