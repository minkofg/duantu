"""T5 第二部分 HTTP/浏览器核验用的隔离服务器（临时库；假地图配置；禁止真实出网）。

夹具准备（临时库 + 账号 + 候选清单 + 假地图配置 + 真实名录导入）在这里完成；
流程本身由 `T5-HTTP流程核验.py` 或 Codex 的浏览器验证走真实 HTTP。

环境变量：
- `T5_FLOW_DB`：临时库路径
- `T5_FLOW_PASSWORD`：测试口令
- `T5_FLOW_PORT`：监听端口
- `T5_AMAP_MODE`：`disabled`（默认）或 `full`（假的三项凭据）
"""

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(r"D:\ai\deepseek\毕业设计")
sys.path.insert(0, str(ROOT))
os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings"
os.environ["DEEPSEEK_API_KEY"] = ""
os.environ["DEEPSEEK_CONFIG_PATH"] = str(ROOT / "review-NO-REAL-KEY.json")
os.environ.pop("DEEPSEEK_PRICE_JSON", None)

# 假地图配置：只用可检索的假值，绝不读取 secrets/amap.json
MODE = os.environ.get("T5_AMAP_MODE", "disabled")
FAKE_PUBLIC_KEY = "FAKE-JS-API-KEY-public-ok"
FAKE_PRIVATE_WS_KEY = "FAKE-WS-KEY-must-not-leak"
FAKE_PRIVATE_JS_CODE = "FAKE-JS-CODE-must-not-leak"
amap_path = Path(tempfile.gettempdir()) / f"t5-amap-{MODE}.json"
if MODE == "full":
    amap_path.write_text(
        json.dumps(
            {
                "js_api_key": FAKE_PUBLIC_KEY,
                "js_security_code": FAKE_PRIVATE_JS_CODE,
                "web_service_key": FAKE_PRIVATE_WS_KEY,
                "map_enabled": True,
                "web_service_enabled": True,
                "daily_web_service_limit": 5,
                "allow_provider_storage": False,
                "storage_permission_reference": "",
            },
            ensure_ascii=False,
        ),
        encoding="utf8",
    )
else:
    amap_path.write_text(
        json.dumps(
            {
                "js_api_key": "",
                "js_security_code": "",
                "web_service_key": "",
                "map_enabled": False,
                "web_service_enabled": False,
                "daily_web_service_limit": 0,
                "allow_provider_storage": False,
                "storage_permission_reference": "",
            },
            ensure_ascii=False,
        ),
        encoding="utf8",
    )
os.environ["AMAP_CONFIG_PATH"] = str(amap_path)

from django.conf import settings  # noqa: E402

settings.DATABASES["default"]["NAME"] = os.environ["T5_FLOW_DB"]

import django  # noqa: E402

django.setup()

from django.contrib.auth.models import User  # noqa: E402
from django.core.management import call_command  # noqa: E402

from catalog.models import Place  # noqa: E402
from maps import http as amap_http  # noqa: E402
from planning.models import CandidateEntry  # noqa: E402


def deny_network(url, **_kwargs):
    """隔离环境禁止真实出网：任何真实上游调用都会在这里被拦下。"""

    raise amap_http.UpstreamError("UPSTREAM_UNREACHABLE")


amap_http.request_bytes = deny_network

PASSWORD = os.environ["T5_FLOW_PASSWORD"]
PORT = os.environ.get("T5_FLOW_PORT", "8745")

call_command("migrate", interactive=False, verbosity=0)
call_command("import_synthetic_catalog", verbosity=0)
call_command(
    "import_real_catalog",
    path=str(ROOT / "data/real/CS-OFFICIAL-LIST-2024-LOCAL-PENDING-1.json"),
    apply=True,
    verbosity=0,
)

for username in ("alice", "bob"):
    user = User.objects.create_user(username, password=PASSWORD)
    for code in ("SYN-A", "SYN-B", "SYN-C", "SYN-D", "SYN-E"):
        entry, _ = CandidateEntry.objects.get_or_create(owner=user, place=Place.objects.get(code=code))
        entry.is_must_visit = code == "SYN-A"
        entry.save(update_fields=["is_must_visit"])

print(f"T5 flow server ready on 127.0.0.1:{PORT} (amap={MODE})", flush=True)
call_command("runserver", f"127.0.0.1:{PORT}", use_reloader=False, verbosity=0)
