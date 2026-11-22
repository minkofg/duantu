"""Static images available to the homepage carousel."""

from dataclasses import dataclass

from django.templatetags.static import static

from catalog.media import PLACE_PHOTOS


@dataclass(frozen=True)
class GalleryImage:
    name: str
    path: str
    source: str

    @property
    def url(self):
        return static(self.path)


GALLERY = {
    "changsha": GalleryImage("长沙夜景", "travel/home-carousel/changsha.webp", "首页横幅"),
    "academy": GalleryImage("书院", "travel/home-carousel/academy.webp", "首页横幅"),
    "museum": GalleryImage("博物馆", "travel/home-carousel/museum.webp", "首页横幅"),
    **{
        code: GalleryImage(photo.alt, photo.static_path, "景点实拍")
        for code, photo in PLACE_PHOTOS.items()
    },
}


def gallery_choices():
    return [(key, image.name) for key, image in GALLERY.items()]
