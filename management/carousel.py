from django import forms
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.core import signing
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods, require_safe

from .gallery import GALLERY
from .models import HomeSlide


class SettingsForm(forms.ModelForm):
    class Meta:
        model = HomeSlide
        fields = ("name", "position", "enabled")
        widgets = {
            "name": forms.TextInput(attrs={"class": "form-control"}),
            "position": forms.NumberInput(attrs={"class": "form-control"}),
            "enabled": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }


class GalleryForm(forms.ModelForm):
    class Meta:
        model = HomeSlide
        fields = ("image_key", "name")
        widgets = {"name": forms.TextInput(attrs={"class": "form-control"})}


@staff_member_required
@require_safe
def slide_list(request):
    return render(request, "management/home_slides.html", {"slides": HomeSlide.objects.all()})


def slide_form(request, title, form, slide, gallery=None):
    return render(request, "management/home_slide_form.html", {
        "form": form, "slide": slide, "title": title, "gallery": gallery,
    })


@staff_member_required
@require_http_methods(["GET", "HEAD", "POST"])
def slide_image_form(request, pk=None):
    with transaction.atomic():
        slide = get_object_or_404(HomeSlide.objects.select_for_update(), pk=pk) if pk is not None else None
        form = GalleryForm(request.POST if request.method == "POST" else None, instance=slide)
        if request.method == "POST" and form.is_valid():
            if slide is None:
                form.save()
                messages.success(request, "已添加轮播图片，当前为停用状态。")
            else:
                form.save(commit=False).save(update_fields=GalleryForm.Meta.fields)
                messages.success(request, "已更换图片。")
            return redirect("management:home_slides")
    title = "更换图片" if slide is not None else "添加轮播图片"
    return slide_form(request, title, form, slide, GALLERY)


@staff_member_required
@require_http_methods(["GET", "HEAD", "POST"])
def slide_settings(request, pk):
    with transaction.atomic():
        slide = get_object_or_404(HomeSlide.objects.select_for_update(), pk=pk)
        form = SettingsForm(request.POST if request.method == "POST" else None, instance=slide)
        if request.method == "POST" and form.is_valid():
            form.save(commit=False).save(update_fields=SettingsForm.Meta.fields)
            messages.success(request, "已保存轮播设置。")
            return redirect("management:home_slides")
    return slide_form(request, "编辑轮播设置", form, slide)


@staff_member_required
@require_http_methods(["GET", "HEAD", "POST"])
def slide_delete(request, pk):
    with transaction.atomic():
        slide = get_object_or_404(HomeSlide.objects.select_for_update(), pk=pk, enabled=False)
        target = [slide.pk, slide.image_key, slide.name, request.user.pk]
        salt = "management.home_slide_delete"
        if request.method == "POST":
            try:
                confirmed = signing.loads(request.POST.get("confirm", ""), salt=salt, max_age=3600) == target
            except signing.BadSignature:
                confirmed = False
            if confirmed:
                slide.delete()
                messages.success(request, "已移出轮播。")
                return redirect("management:home_slides")
            messages.error(request, "确认已失效，请核对图片后重新提交。")
    return render(request, "management/home_slide_delete.html", {
        "slide": slide, "confirmation": signing.dumps(target, salt=salt),
    })
