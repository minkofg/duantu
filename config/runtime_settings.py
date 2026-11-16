"""Stable local signing key; credentials are never embedded in source code."""
import os
from pathlib import Path
import secrets

from django.core.exceptions import ImproperlyConfigured


def _validated(key):
    if len(key) < 50 or len(set(key)) < 5 or key.startswith("django-insecure-"):
        raise ImproperlyConfigured("Django签名密钥无效，请配置独立的DJANGO_SECRET_KEY或本机密钥文件。")
    return key


def load_secret_key(root):
    supplied = os.environ.get("DJANGO_SECRET_KEY", "").strip()
    paths = [Path(root) / "secrets/django.key", Path(root) / ".local-run/django-key", Path(root) / ".local-run/remote-trial/django-key"]
    if supplied:
        key = supplied
    else:
        existing = next((path for path in paths if path.is_file()), None)
        if existing:
            key = existing.read_text(encoding="ascii").strip()
        else:
            key = secrets.token_urlsafe(64)
    _validated(key)
    if not supplied and not paths[0].is_file():
        paths[0].parent.mkdir(parents=True, exist_ok=True)
        try:
            with paths[0].open("x", encoding="ascii") as stream:
                stream.write(key)
        except FileExistsError:
            return _validated(paths[0].read_text(encoding="ascii").strip())
    return key
