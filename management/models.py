from django.db import models

from .gallery import GALLERY, gallery_choices


class HomeSlide(models.Model):
    name = models.CharField("图片名称", max_length=80)
    image_key = models.CharField("图库图片", max_length=16, choices=gallery_choices)
    position = models.PositiveIntegerField("顺序", default=10)
    enabled = models.BooleanField("启用", default=False)

    class Meta:
        ordering = ("position", "pk")

    @property
    def gallery_image(self):
        return GALLERY[self.image_key]

    @property
    def url(self):
        return self.gallery_image.url
