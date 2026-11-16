"""公共资料后台：只注册公共资料，不注册用户私有行程/实际记录。

资料维护统一走 `catalog_maintenance()` 协议：真实变化才推进一次 catalog revision，
且与资料更新落在同一个事务里；无变化的保存不虚增。
资料版本与路段版本一经创建不可修改；被引用时不可删除，未被引用时保留安全删除入口。
"""

from __future__ import annotations

import json

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils.html import format_html

from . import maintenance
from .admin_reference import ReferenceStateFilter, reference_info, with_reference_data
from .models import (
    CatalogDataset,
    CatalogState,
    Place,
    PlaceVersion,
    Tag,
    TransportLeg,
    set_place_tags,
)

SOD_MAX = 86400


def clean_open_windows(value, label: str = "开放窗口"):
    """结构/数值校验：必须是 `[[开始秒, 结束秒], ...]`，整数、有序、非空区间。"""

    if value in (None, ""):
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            raise forms.ValidationError(f"{label}必须是 JSON 数组，例如 [[32400, 61200]]。") from None
    if not isinstance(value, list):
        raise forms.ValidationError(f"{label}必须是数组。")
    cleaned = []
    for index, item in enumerate(value, start=1):
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise forms.ValidationError(f"{label}第 {index} 项必须是 [开始秒, 结束秒]。")
        for side, name in ((item[0], "开始"), (item[1], "结束")):
            if isinstance(side, bool) or not isinstance(side, int):
                raise forms.ValidationError(f"{label}第 {index} 项的{name}必须是整数秒。")
            if not 0 <= side < SOD_MAX:
                raise forms.ValidationError(f"{label}第 {index} 项的{name}必须在 0 到 86399 秒之间。")
        if item[0] >= item[1]:
            raise forms.ValidationError(f"{label}第 {index} 项必须满足开始早于结束。")
        cleaned.append([int(item[0]), int(item[1])])
    return cleaned


def check_status_value(cleaned: dict, status_field: str, value_field: str, label: str, add_error) -> None:
    """状态与数值联动：已知必须有值，未知/不适用不应有值。"""

    status = cleaned.get(status_field)
    value = cleaned.get(value_field)
    if status == "known":
        if value is None:
            add_error(value_field, f"{label}状态为「已知」时必须给出数值（0 也是有效值）。")
        elif value < 0:
            add_error(value_field, f"{label}不能为负数。")
    elif status in {"unknown", "not_applicable"} and value is not None:
        add_error(value_field, f"{label}状态为「{status}」时不应给出数值。")


class PlaceVersionAdminForm(forms.ModelForm):
    class Meta:
        model = PlaceVersion
        fields = "__all__"

    def clean_open_windows(self):
        return clean_open_windows(self.cleaned_data.get("open_windows"))

    def clean_closure_rules(self):
        from .rules import parse_closure_rules

        try:
            return parse_closure_rules(self.cleaned_data.get("closure_rules"))
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from None

    def clean(self):
        cleaned = super().clean()
        check_status_value(cleaned, "ticket_status", "ticket_cents", "票价", self.add_error)
        check_status_value(cleaned, "duration_status", "visit_duration_seconds", "完整游览时长", self.add_error)
        start = cleaned.get("entry_window_start_sod")
        end = cleaned.get("entry_window_end_sod")
        if (start is None) != (end is None):
            self.add_error("entry_window_start_sod", "入园区间必须同时给出开始与结束。")
        elif start is not None and start >= end:
            self.add_error("entry_window_end_sod", "入园区间必须满足开始早于结束。")
        # 时长来源类型与数值必须一致：不能在没有时长的情况下声称官方实测
        if cleaned.get("duration_source_kind") == "official_measured":
            if cleaned.get("duration_status") != "known" or cleaned.get("visit_duration_seconds") is None:
                self.add_error(
                    "duration_source_kind",
                    "声称「官方实测」必须同时给出已知的完整游览时长；人工工程参数请如实选择对应类型。",
                )
        if cleaned.get("duration_status") == "known" and cleaned.get("duration_source_kind") == "unknown":
            self.add_error("duration_source_kind", "给出游览时长时必须标明来源类型。")
        return cleaned


class TransportLegAdminForm(forms.ModelForm):
    class Meta:
        model = TransportLeg
        fields = "__all__"

    def clean_seconds(self):
        seconds = self.cleaned_data["seconds"]
        if seconds is None or seconds <= 0:
            raise forms.ValidationError("有向路段耗时必须是大于 0 的整数秒。")
        return seconds


class PlaceAdminForm(forms.ModelForm):
    """稳定身份保护在表单层先给出可读错误；模型层仍保留同样的不变量。"""

    class Meta:
        model = Place
        fields = "__all__"

    def _referenced(self) -> bool:
        return bool(self.instance.pk) and self.instance.is_referenced(self.instance.code)

    def clean_code(self):
        code = self.cleaned_data["code"]
        if self.instance.pk and code != self.instance.code and self._referenced():
            raise forms.ValidationError("该景点已被行程或计划引用，不能把稳定身份编码改成另一个身份。")
        return code

    def clean_kind(self):
        kind = self.cleaned_data["kind"]
        if self.instance.pk and kind != self.instance.kind and self._referenced():
            raise forms.ValidationError("该景点已被引用，不能把类型改成另一种身份。")
        return kind


def _bump_once(request) -> None:
    """一次后台请求内只推进一次 revision（保存/标签/formset 可能分多个阶段）。"""

    if getattr(request, "_catalog_bumped", False):
        return
    CatalogState.bump()
    request._catalog_bumped = True


def _run_protocol(request, func):
    """在资料维护协议内执行一段后台操作，并在有真实变化时推进一次 revision。

    协议本身不推进（`bump=False`），由 `_bump_once` 保证一次后台请求只推进一次。
    """

    with maintenance.catalog_maintenance(bump=False) as state:
        result = func()
    if state.changed:
        _bump_once(request)
    return result


@admin.register(Tag)
class TagAdmin(admin.ModelAdmin):
    list_display = ("slug", "name", "is_active")
    list_filter = ("is_active",)
    search_fields = ("slug", "name")

    def save_model(self, request, obj, form, change):
        _run_protocol(request, lambda: super(TagAdmin, self).save_model(request, obj, form, change))

    def delete_model(self, request, obj):
        _run_protocol(request, lambda: super(TagAdmin, self).delete_model(request, obj))

    def delete_queryset(self, request, queryset):
        def work():
            # 批量删除不走模型 delete()，这里显式补记变化，保证 revision 与删除同一提交
            slugs = list(queryset.values_list("slug", flat=True))
            super(TagAdmin, self).delete_queryset(request, queryset)
            for slug in slugs:
                maintenance.note_change(f"tag-deleted:{slug}")

        _run_protocol(request, work)


class PlaceVersionInline(admin.TabularInline):
    model = PlaceVersion
    extra = 1
    fields = (
        "version_no",
        "ticket_status",
        "ticket_cents",
        "duration_status",
        "visit_duration_seconds",
        "duration_source_kind",
        "window_status",
        "open_windows",
        "requires_reservation",
        "requires_reservation_status",
        "rest_allowed",
        "rest_allowed_status",
        "closure_rules",
        "source_name",
        "source_date",
    )

    def has_change_permission(self, request, obj=None) -> bool:
        # 已创建的版本不可修改；新增版本仍可通过 inline 完成
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return True


@admin.register(CatalogDataset)
class CatalogDatasetAdmin(admin.ModelAdmin):
    list_display = (
        "key", "title", "is_synthetic", "planning_ready", "source_date", "checked_at", "source_url",
    )
    list_filter = ("is_synthetic", "planning_ready")
    search_fields = ("key", "title", "source_url")
    readonly_fields = ("created_at", "updated_at")

    def change_view(self, request, object_id, form_url="", extra_context=None):
        obj = self.get_object(request, object_id)
        extra_context = {**(extra_context or {}), "dataset_place_count": obj.places.count() if obj else 0}
        return super().change_view(request, object_id, form_url, extra_context)


@admin.register(Place)
class PlaceAdmin(admin.ModelAdmin):
    form = PlaceAdminForm
    list_display = (
        "code", "name", "kind", "is_enabled", "is_synthetic", "verification_status",
        "planning_allowed", "reference_status", "coordinate_status", "updated_at",
    )
    list_filter = (ReferenceStateFilter, "kind", "is_enabled", "is_synthetic", "verification_status", "planning_allowed")
    search_fields = ("code", "name")
    filter_horizontal = ("tags",)
    inlines = [PlaceVersionInline]
    readonly_fields = ("reference_status", "dataset_source", "dataset_checked_at", "dataset_planning", "completeness")

    def get_queryset(self, request):
        return with_reference_data(super().get_queryset(request))

    @admin.display(description="资料参考期", ordering="dataset__checked_at")
    def reference_status(self, obj):
        if obj is None or not obj.pk:
            return "保存后显示"
        info = reference_info(obj)
        suffix = "来源日历范围内" if info.get("calendar") else f"参考至 {info['until']}" if info["until"] else ""
        return format_html('<span class="console-reference reference-{}"><strong>{}</strong><small>{}</small></span>',
                           info["state"], info["label"], suffix)

    def change_view(self, request, object_id, form_url="", extra_context=None):
        obj = self.get_object(request, object_id)
        dataset_admin = self.admin_site._registry[CatalogDataset]
        extra_context = dict(extra_context or {})
        if obj and obj.dataset_id and dataset_admin.has_change_permission(request, obj.dataset):
            extra_context["dataset_recheck_url"] = reverse("admin:catalog_catalogdataset_change", args=[obj.dataset_id])
        return super().change_view(request, object_id, form_url, extra_context)

    @admin.display(description="来源链接")
    def dataset_source(self, obj):
        dataset = getattr(obj, "dataset", None)
        if dataset is None:
            return "—（未归属数据集）"
        if not dataset.source_url:
            return f"{dataset.title}：无外部来源链接（{dataset.license_reference or '未注明许可'}）"
        return f"{dataset.title}：{dataset.source_url}"

    @admin.display(description="核验日期")
    def dataset_checked_at(self, obj):
        dataset = getattr(obj, "dataset", None)
        if dataset is None:
            return "—"
        return f"核验 {dataset.checked_at or '—'}；来源日期 {dataset.source_date or '—'}"

    @admin.display(description="数据集是否可用于规划")
    def dataset_planning(self, obj):
        dataset = getattr(obj, "dataset", None)
        if dataset is None:
            return "—"
        return "可规划" if dataset.planning_ready else "不可规划（待核实）"

    @admin.display(description="该资料仍未知的项")
    def completeness(self, obj):
        from .rules import completeness_flags

        flags = completeness_flags(obj.latest_version())
        return "；".join(flags) if flags else "无未登记项"

    def save_model(self, request, obj, form, change):
        _run_protocol(request, lambda: super(PlaceAdmin, self).save_model(request, obj, form, change))

    def save_formset(self, request, form, formset, change):
        _run_protocol(request, lambda: super(PlaceAdmin, self).save_formset(request, form, formset, change))

    def save_related(self, request, form, formsets, change):
        def work():
            super(PlaceAdmin, self).save_related(request, form, formsets, change)
            if "tags" in form.cleaned_data:
                set_place_tags(form.instance, form.cleaned_data["tags"])

        _run_protocol(request, work)

    def delete_model(self, request, obj):
        def work():
            try:
                obj.delete()
            except ValidationError as exc:
                self.message_user(request, str(exc), level=messages.ERROR)

        _run_protocol(request, work)

    def delete_queryset(self, request, queryset):
        def work():
            blocked = []
            for place in list(queryset):
                try:
                    place.delete()
                except ValidationError as exc:
                    blocked.append(f"{place.code}：{exc}")
            if blocked:
                self.message_user(request, "；".join(blocked), level=messages.ERROR)

        _run_protocol(request, work)


@admin.register(PlaceVersion)
class PlaceVersionAdmin(admin.ModelAdmin):
    form = PlaceVersionAdminForm
    list_display = (
        "place",
        "version_no",
        "ticket_status",
        "ticket_cents",
        "duration_status",
        "visit_duration_seconds",
        "rest_allowed",
        "requires_reservation",
        "source_name",
        "source_date",
    )
    list_filter = ("ticket_status", "rest_allowed", "requires_reservation")
    search_fields = ("place__code", "place__name", "source_name")

    def has_change_permission(self, request, obj=None) -> bool:
        # 已创建的版本不可修改；更新请新建版本。
        return False

    def delete_model(self, request, obj):
        def work():
            try:
                obj.delete()
            except ValidationError as exc:
                self.message_user(request, str(exc), level=messages.ERROR)

        _run_protocol(request, work)

    def delete_queryset(self, request, queryset):
        blocked = []
        for version in list(queryset):
            try:
                version.delete()
            except ValidationError as exc:
                blocked.append(f"{version}：{exc}")
        if blocked:
            self.message_user(request, "；".join(blocked), level=messages.ERROR)
        _bump_once(request)


@admin.register(TransportLeg)
class TransportLegAdmin(admin.ModelAdmin):
    form = TransportLegAdminForm
    list_display = ("from_place", "to_place", "version_no", "seconds", "source_name", "source_date")
    list_filter = ("source_name",)
    search_fields = ("from_place__code", "to_place__code")

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def delete_model(self, request, obj):
        def work():
            try:
                obj.delete()
            except ValidationError as exc:
                self.message_user(request, str(exc), level=messages.ERROR)

        _run_protocol(request, work)

    def delete_queryset(self, request, queryset):
        blocked = []
        for leg in list(queryset):
            try:
                leg.delete()
            except ValidationError as exc:
                blocked.append(f"{leg}：{exc}")
        if blocked:
            self.message_user(request, "；".join(blocked), level=messages.ERROR)
        _bump_once(request)


@admin.register(CatalogState)
class CatalogStateAdmin(admin.ModelAdmin):
    """修订号只读：不允许后台手动回退或改写，也不允许新增/删除。"""

    list_display = ("revision", "updated_at")
    readonly_fields = ("revision", "updated_at")

    def has_add_permission(self, request) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False
