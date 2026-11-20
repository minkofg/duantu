from io import BytesIO
from uuid import uuid4

from django import forms
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.core import signing
from django.core.files.base import ContentFile
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods, require_safe
from PIL import Image, ImageOps

from .models import HomeSlide


class SettingsForm(forms.ModelForm):
    class Meta:
        model = HomeSlide
        fields = ("position", "enabled")
        widgets = {
            "position": forms.NumberInput(attrs={"class": "form-control"}),
            "enabled": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }


class UploadForm(forms.Form):
    name = forms.CharField(label="图片名称", max_length=80,
                           widget=forms.TextInput(attrs={"class": "form-control"}))
    image = forms.FileField(label="图片文件", widget=forms.FileInput(attrs={
        "class": "form-control", "accept": "image/jpeg,image/png,image/webp",
    }))

    def clean_image(self):
        upload = self.cleaned_data["image"]
        if upload.size > 12 * 1024 * 1024:
            raise forms.ValidationError("图片文件不能超过 12 MB。")
        output = BytesIO()
        try:
            with Image.open(upload, formats=("JPEG", "PNG", "WEBP")) as source:
                if source.width * source.height > 24_000_000:
                    raise forms.ValidationError("图片不能超过 2400 万像素。")
                source.load()
                image = ImageOps.exif_transpose(source).convert("RGB")
                image.thumbnail((1920, 1080), Image.Resampling.LANCZOS)
                image.save(output, "WEBP", quality=82, method=4)
        except (OSError, ValueError, Image.DecompressionBombError) as error:
            raise forms.ValidationError("请选择可正常解码的 JPEG、PNG 或 WebP 图片。") from error
        return ContentFile(output.getvalue(), name=f"{uuid4().hex}.webp")


@staff_member_required
@require_safe
def slide_list(request):
    return render(request, "management/home_slides.html", {"slides": HomeSlide.objects.all()})


def slide_form(request, title, form, slide):
    return render(request, "management/home_slide_form.html", {
        "form": form, "slide": slide, "title": title,
    })


@staff_member_required
@require_http_methods(["GET", "HEAD", "POST"])
def slide_image_form(request, pk=None):
    slide = get_object_or_404(HomeSlide, pk=pk, builtin="") if pk is not None else None
    form = UploadForm(request.POST if request.method == "POST" else None, request.FILES,
                      initial={"name": slide.name} if slide else None)
    if request.method == "POST" and form.is_valid():
        new_name = None
        storage = HomeSlide._meta.get_field("image").storage
        try:
            with transaction.atomic():
                slide = (get_object_or_404(HomeSlide.objects.select_for_update(), pk=pk, builtin="")
                         if pk is not None else HomeSlide())
                old_name = slide.image.name
                slide.name = form.cleaned_data["name"]
                upload = form.cleaned_data["image"]
                slide.image.save(upload.name, upload, save=False)
                new_name = slide.image.name
                slide.save()
                if old_name:
                    transaction.on_commit(lambda: storage.delete(old_name), robust=True)
        except Exception:
            if new_name:
                storage.delete(new_name)
            raise
        messages.success(request, "已替换图片。" if pk is not None else "已上传图片，当前为停用状态。")
        return redirect("management:home_slides")
    return slide_form(request, "替换图片" if slide else "上传图片", form, slide)


@staff_member_required
@require_http_methods(["GET", "HEAD", "POST"])
def slide_settings(request, pk):
    with transaction.atomic():
        slide = get_object_or_404(HomeSlide.objects.select_for_update(), pk=pk)
        form = SettingsForm(request.POST if request.method == "POST" else None, instance=slide)
        if request.method == "POST" and form.is_valid():
            form.save()
            messages.success(request, "已保存轮播设置。")
            return redirect("management:home_slides")
    return slide_form(request, "编辑轮播设置", form, slide)


@staff_member_required
@require_http_methods(["GET", "HEAD", "POST"])
def slide_delete(request, pk):
    with transaction.atomic():
        slide = get_object_or_404(HomeSlide.objects.select_for_update(), pk=pk, builtin="", enabled=False)
        image = slide.image
        target = [slide.pk, image.name, request.user.pk]
        salt = "management.home_slide_delete"
        try:
            confirmed = signing.loads(request.POST.get("confirm", ""), salt=salt, max_age=3600) == target
        except signing.BadSignature:
            confirmed = False
        if request.method == "POST" and confirmed:
            slide.delete()
            transaction.on_commit(lambda: image.storage.delete(image.name), robust=True)
            messages.success(request, "已永久删除图片。")
            return redirect("management:home_slides")
    return render(request, "management/home_slide_delete.html", {
        "slide": slide, "confirmation": signing.dumps(target, salt=salt),
    })


@require_safe
def uploaded_image(request, filename):
    slides = HomeSlide.objects.filter(builtin="")
    if not (request.user.is_active and request.user.is_staff):
        slides = slides.filter(enabled=True)
    slide = get_object_or_404(slides, image=f"home-carousel/{filename}")
    try:
        with slide.image.open("rb") as image:
            response = HttpResponse(image.read(), content_type="image/webp")
    except FileNotFoundError as error:
        raise Http404 from error
    response["Cache-Control"] = "private, no-cache"
    return response
