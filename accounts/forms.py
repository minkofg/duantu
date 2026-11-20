"""账号表单：注册、昵称、改密。密码校验使用全站统一密码规则。"""

from __future__ import annotations

from django import forms
from django.contrib.auth.forms import AuthenticationForm, PasswordChangeForm, UserCreationForm
from django.contrib.auth.models import User

PASSWORD_HELP_TEXT = "至少 6 位，且必须同时包含英文字母和数字（不区分大小写）。"


class AdminAuthenticationForm(AuthenticationForm):
    def confirm_login_allowed(self, user):
        super().confirm_login_allowed(user)
        if not user.is_staff:
            raise self.get_invalid_login_error()


class RegisterForm(UserCreationForm):

    class Meta:
        model = User
        fields = ("username",)

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            field.widget.attrs["class"] = "form-control"
            field.widget.attrs["autocomplete"] = "off"
        self.fields["username"].label = "用户名"
        self.fields["password1"].label = "密码"
        self.fields["password2"].label = "确认密码"
        self.fields["password1"].help_text = PASSWORD_HELP_TEXT
        self.fields["password2"].help_text = ""


class NicknameForm(forms.Form):
    nickname = forms.CharField(
        label="昵称", max_length=40, required=False, widget=forms.TextInput(attrs={"class": "form-control"})
    )


class ChangePasswordForm(PasswordChangeForm):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs["class"] = "form-control"
        self.fields["old_password"].label = "原密码"
        self.fields["new_password1"].label = "新密码"
        self.fields["new_password2"].label = "确认新密码"
        self.fields["new_password1"].help_text = PASSWORD_HELP_TEXT
        self.fields["new_password2"].help_text = ""
