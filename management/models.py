from django.db import models
from django.templatetags.static import static
from django.urls import reverse


class HomeSlide(models.Model):
    name = models.CharField("图片名称", max_length=80)
    builtin = models.CharField(max_length=16, blank=True)
    image = models.FileField(upload_to="home-carousel/", blank=True)
    position = models.PositiveIntegerField("顺序", default=10)
    enabled = models.BooleanField("启用", default=False)

    class Meta:
        ordering = ("position", "pk")

    @property
    def url(self):
        if self.builtin:
            return static(f"travel/home-carousel/{self.builtin}.webp")
        return reverse("home_slide_image", args=[self.image.name.rsplit("/", 1)[-1]])
