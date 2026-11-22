"""Local photographs and source credits shared across travel pages."""

from dataclasses import dataclass
import json
from pathlib import Path


@dataclass(frozen=True)
class Photo:
    static_path: str
    alt: str
    title: str
    author: str
    source_url: str
    license_name: str
    license_url: str
    note: str


with Path(__file__).with_name("place_media.json").open(encoding="utf-8") as source:
    _manifest = json.load(source)

CITY_PHOTO = Photo(**_manifest["city"])
PLACE_PHOTOS = {code: Photo(**entry) for code, entry in _manifest["places"].items()}


def place_photo(code: str | None) -> Photo | None:
    return PLACE_PHOTOS.get(code)
