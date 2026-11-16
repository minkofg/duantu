"""临时探针：在全新临时数据库上跑一遍干净迁移与合成资料导入，不动演示库。"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import django  # noqa: E402

django.setup()

from django.conf import settings  # noqa: E402
from django.core.management import call_command  # noqa: E402

handle = tempfile.NamedTemporaryFile(prefix="t2_clean_", suffix=".sqlite3", delete=False)
handle.close()
target = Path(handle.name)
target.unlink(missing_ok=True)

settings.DATABASES["default"]["NAME"] = str(target)
print("临时库路径:", target)
print("演示库仍保留:", Path(settings.BASE_DIR, "db.sqlite3").exists())

call_command("migrate", verbosity=1, interactive=False)
call_command("import_synthetic_catalog", verbosity=0)
call_command("import_synthetic_catalog", verbosity=0)

from catalog.models import CatalogState, Place, PlaceVersion, TransportLeg  # noqa: E402

print(
    "临时库结果: 景点", Place.objects.count(),
    "资料版本", PlaceVersion.objects.count(),
    "路段", TransportLeg.objects.count(),
    "catalog revision", CatalogState.current(),
)

from django.db import connections  # noqa: E402

connections.close_all()
for suffix in ("", "-wal", "-shm", "-journal"):
    try:
        Path(str(target) + suffix).unlink(missing_ok=True)
    except PermissionError:
        print("临时库文件仍被占用，跳过清理:", str(target) + suffix)
print("临时库已清理")
sys.exit(0)
