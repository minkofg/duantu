"""地图适配测试：配置脱敏、同源代理边界、定位规则、许可闸门。

全部使用假配置 + 屏蔽网络：`maps.http.request_bytes` 被替换成假实现，
任何真实出网都会让测试失败。私有凭据用可检索的假值，断言它们不出现在响应里。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import urllib.parse
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.urls import reverse

from catalog.models import CatalogDataset, Place, PlaceVersion
from maps import config as amap_config
from maps import http as amap_http
from maps import places as map_places
from maps import proxy as map_proxy
from maps import web_service
from maps.limits import provider_calls
from planning.testutils import PASSWORD, T2TestCase

PUBLIC_KEY = "FAKE-JS-API-KEY-public-ok"
PRIVATE_WS_KEY = "FAKE-WS-KEY-must-not-leak"
PRIVATE_JS_CODE = "FAKE-JS-CODE-must-not-leak"
STORAGE_REF = "PERMISSION-REF-2026-001"

FULL_CONFIG = {
    "js_api_key": PUBLIC_KEY,
    "js_security_code": PRIVATE_JS_CODE,
    "web_service_key": PRIVATE_WS_KEY,
    "map_enabled": True,
    "web_service_enabled": True,
    "daily_web_service_limit": 20,
    "allow_provider_storage": False,
    "storage_permission_reference": STORAGE_REF,
    "some_unknown_field": "保留但不外泄的值",
}

DISABLED_CONFIG = {
    "js_api_key": "",
    "js_security_code": "",
    "web_service_key": "",
    "map_enabled": False,
    "web_service_enabled": False,
    "daily_web_service_limit": 0,
    "allow_provider_storage": False,
    "storage_permission_reference": "",
}


class ConfigFileMixin:
    """把 `AMAP_CONFIG_PATH` 指向临时假配置；测试结束恢复原值。"""

    def write_config(self, payload: dict) -> Path:
        handle = tempfile.NamedTemporaryFile(prefix="t5_amap_", suffix=".json", delete=False, mode="w", encoding="utf8")
        json.dump(payload, handle, ensure_ascii=False)
        handle.close()
        return Path(handle.name)

    def use_config(self, payload: dict | None):
        path = self.write_config(payload) if payload is not None else Path(tempfile.gettempdir()) / "t5-amap-missing.json"
        patcher = patch.dict(os.environ, {"AMAP_CONFIG_PATH": str(path)}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        return path

    def setUp(self):
        super().setUp()
        provider_calls.reset()


class AmapConfigTests(ConfigFileMixin, TestCase):
    def test_corrupt_configuration_disables_map_without_breaking_pages(self):
        cases = [(b'\xff\xfe', 'unreadable')]
        for limit in (float('inf'), 'invalid', [], None):
            cases.append((json.dumps(dict(FULL_CONFIG, daily_web_service_limit=limit)).encode(), 'invalid_values'))
        for content, state in cases:
            with self.subTest(content=content):
                path = self.use_config(FULL_CONFIG)
                path.write_bytes(content)
                cfg = amap_config.load_config()
                self.assertEqual(cfg.load_state, state)
                self.assertFalse(cfg.sdk_ready)
                self.assertFalse(cfg.web_service_ready)
                status = self.client.get('/maps/status/')
                self.assertEqual(status.status_code, 200)
                self.assertEqual(status.json()['status']['load_state'], state)
                self.assertFalse(status.json()['status']['map_enabled'])
                self.assertEqual(self.client.get('/').status_code, 200)

    def test_missing_file_is_not_configured_and_does_not_crash(self):
        self.use_config(None)
        cfg = amap_config.load_config()
        self.assertEqual(cfg.load_state, "missing_file")
        self.assertFalse(cfg.sdk_ready)
        self.assertFalse(cfg.web_service_ready)
        self.assertFalse(cfg.storage_authorised)

    def test_invalid_json_is_handled(self):
        path = Path(tempfile.gettempdir()) / "t5-amap-broken.json"
        path.write_text("{not json", encoding="utf8")
        patcher = patch.dict(os.environ, {"AMAP_CONFIG_PATH": str(path)}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        cfg = amap_config.load_config()
        self.assertEqual(cfg.load_state, "invalid_json")
        self.assertFalse(cfg.map_enabled)

    def test_private_values_never_appear_in_status_or_repr(self):
        self.use_config(FULL_CONFIG)
        cfg = amap_config.load_config()
        blob = json.dumps(cfg.public_status(), ensure_ascii=False) + repr(cfg)
        self.assertNotIn(PRIVATE_WS_KEY, blob)
        self.assertNotIn(PRIVATE_JS_CODE, blob)
        # 只回答“配没配”
        self.assertTrue(cfg.public_status()["key_presence"]["web_service_key"])
        self.assertTrue(cfg.public_status()["key_presence"]["js_security_code"])

    def test_unrecognised_fields_are_kept_but_not_rendered(self):
        self.use_config(FULL_CONFIG)
        cfg = amap_config.load_config()
        self.assertIn("some_unknown_field", cfg.extra)
        status = cfg.public_status()
        self.assertEqual(status["unrecognised_fields"], ["some_unknown_field"])
        self.assertNotIn("保留但不外泄的值", json.dumps(status, ensure_ascii=False))

    def test_storage_requires_both_switch_and_reference(self):
        payload = dict(FULL_CONFIG, allow_provider_storage=True, storage_permission_reference="")
        self.use_config(payload)
        self.assertFalse(amap_config.load_config().storage_authorised)
        payload = dict(FULL_CONFIG, allow_provider_storage=True, storage_permission_reference=STORAGE_REF)
        self.use_config(payload)
        self.assertTrue(amap_config.load_config().storage_authorised)

    def test_negative_or_garbage_limit_becomes_zero(self):
        self.use_config(dict(FULL_CONFIG, daily_web_service_limit="-5"))
        self.assertEqual(amap_config.load_config().daily_web_service_limit, 0)
        self.use_config(dict(FULL_CONFIG, daily_web_service_limit="abc"))
        self.assertEqual(amap_config.load_config().daily_web_service_limit, 0)


class ServiceHostProxyTests(ConfigFileMixin, TestCase):
    """同源代理：只允许白名单路径、拒绝客户端覆盖、绝不泄露私有凭据。"""

    def setUp(self):
        super().setUp()
        self.calls: list[str] = []

    def test_telemetry_init_is_constant_javascript_without_network_or_callback(self):
        self.use_config(FULL_CONFIG)
        with patch.object(amap_http, 'request_bytes', side_effect=AssertionError('不应出网')), \
             patch.object(provider_calls, 'take') as take:
            for callback in ('safe.callback', 'alert(1)//', '</script>'):
                response = self.client.get('/_AMapService/v3/log/init', {'callback': callback, 'key': 'untrusted'})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response['Content-Type'], 'application/javascript; charset=utf-8')
                self.assertEqual(response.content, b'/* noop */')
                self.assertEqual(response['Cache-Control'], 'no-store')
            take.assert_not_called()
        self.assertNotIn('/v3/log/init', map_proxy.ALLOWED_SERVICE_PATHS)

    def test_telemetry_exception_does_not_open_adjacent_paths(self):
        self.use_config(FULL_CONFIG)
        with patch.object(amap_http, 'request_bytes', side_effect=AssertionError('不应出网')):
            for path in ('v3/log/init/extra', 'v3/log/other', 'v3/log/init/', 'v3/log/../log/init'):
                self.assertEqual(self.client.get('/_AMapService/' + path).status_code, 403)

    def fake_bytes(self, url: str, **_kwargs) -> bytes:
        self.calls.append(url)
        return json.dumps({"status": "1", "regeocode": {"formatted_address": "长沙"}}).encode("utf8")

    def test_disabled_config_never_reaches_upstream(self):
        self.use_config(DISABLED_CONFIG)
        with patch.object(amap_http, "request_bytes", side_effect=AssertionError("不应出网")) as fake:
            response = self.client.get("/_AMapService/v3/geocode/regeo?location=1,2")
        self.assertEqual(response.status_code, 503)
        self.assertFalse(fake.called)
        self.assertEqual(self.calls, [])

    def test_path_not_in_allow_list_is_rejected(self):
        self.use_config(FULL_CONFIG)
        with patch.object(amap_http, "request_bytes", side_effect=AssertionError("不应出网")) as fake:
            response = self.client.get("/_AMapService/v3/direction/driving?origin=1,2&destination=3,4")
        self.assertEqual(response.status_code, 403)
        self.assertFalse(fake.called)
        self.assertIn("PATH_NOT_ALLOWED", response.content.decode("utf8"))

    def test_path_traversal_is_rejected(self):
        self.use_config(FULL_CONFIG)
        with patch.object(amap_http, "request_bytes", side_effect=AssertionError("不应出网")):
            response = self.client.get("/_AMapService/v3/geocode/..%2f..%2fadmin")
        self.assertEqual(response.status_code, 403)

    def test_client_supplied_jscode_is_rejected(self):
        self.use_config(FULL_CONFIG)
        with patch.object(amap_http, "request_bytes", side_effect=AssertionError("不应出网")):
            response = self.client.get("/_AMapService/v3/geocode/regeo?jscode=attacker")
        self.assertEqual(response.status_code, 400)
        self.assertIn("JSCode_NOT_ALLOWED", response.content.decode("utf8"))

    def test_unknown_parameter_is_rejected(self):
        self.use_config(FULL_CONFIG)
        with patch.object(amap_http, "request_bytes", side_effect=AssertionError("不应出网")):
            response = self.client.get("/_AMapService/v3/geocode/regeo?target=http://evil.example")
        self.assertEqual(response.status_code, 400)
        self.assertIn("PARAM_NOT_ALLOWED", response.content.decode("utf8"))

    def test_only_get_is_allowed(self):
        self.use_config(FULL_CONFIG)
        with patch.object(amap_http, "request_bytes", side_effect=AssertionError("不应出网")):
            response = self.client.post("/_AMapService/v3/geocode/regeo", {"location": "1,2"})
        self.assertEqual(response.status_code, 405)

    def test_happy_path_uses_server_credentials_and_no_store(self):
        self.use_config(FULL_CONFIG)
        with patch.object(amap_http, "request_bytes", side_effect=self.fake_bytes):
            response = self.client.get(
                "/_AMapService/v3/geocode/regeo?location=112.9,28.2&key=ATTACKER-KEY"
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.calls), 1)
        upstream = self.calls[0]
        self.assertTrue(upstream.startswith(f"https://{amap_http.AMAP_HOST}/v3/geocode/regeo?"))
        # 客户端带来的 key 被丢弃，改用服务端 SDK Key；安全密钥由服务端注入
        self.assertIn(f"key={PUBLIC_KEY}", upstream)
        self.assertIn(f"jscode={PRIVATE_JS_CODE}", upstream)
        self.assertNotIn("ATTACKER-KEY", upstream)
        self.assertEqual(response["Cache-Control"], "no-store")
        body = response.content.decode("utf8")
        self.assertIn("长沙", body)
        self.assertNotIn(PRIVATE_WS_KEY, body)
        self.assertNotIn(PRIVATE_JS_CODE, body)

    def test_upstream_timeout_returns_structured_error_without_leaking(self):
        self.use_config(FULL_CONFIG)
        with patch.object(
            amap_http, "request_bytes", side_effect=amap_http.UpstreamError("UPSTREAM_TIMEOUT")
        ):
            response = self.client.get("/_AMapService/v3/geocode/regeo?location=1,2")
        self.assertEqual(response.status_code, 504)
        body = response.content.decode("utf8")
        self.assertIn("UPSTREAM_TIMEOUT", body)
        self.assertNotIn(PRIVATE_WS_KEY, body)
        self.assertNotIn(PRIVATE_JS_CODE, body)

    def test_invalid_upstream_body_is_structured(self):
        self.use_config(FULL_CONFIG)
        with patch.object(amap_http, "request_bytes", return_value=b"<html>not json</html>"):
            response = self.client.get("/_AMapService/v3/geocode/regeo?location=1,2")
        self.assertEqual(response.status_code, 502)
        self.assertIn("UPSTREAM_INVALID_BODY", response.content.decode("utf8"))

    def test_daily_limit_blocks_further_calls(self):
        self.use_config(dict(FULL_CONFIG, daily_web_service_limit=1))
        with patch.object(amap_http, "request_bytes", side_effect=self.fake_bytes):
            first = self.client.get("/_AMapService/v3/geocode/regeo?location=1,2")
            second = self.client.get("/_AMapService/v3/geocode/regeo?location=3,4")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 429)
        self.assertEqual(len(self.calls), 1)

    def test_allow_list_has_no_routing_or_bulk_distance_paths(self):
        for forbidden in (
            "/v3/direction/driving",
            "/v3/distance",
            "/v3/staticmap",
            "/v3/traffic/status/rectangle",
            "/v4/anything",
        ):
            self.assertNotIn(forbidden, map_proxy.ALLOWED_SERVICE_PATHS)
        self.assertIn("/v3/geocode/regeo", map_proxy.ALLOWED_SERVICE_PATHS)


class LocatabilityTests(T2TestCase):
    """不猜坐标：合成节点与未核实坐标一律不可定位。"""

    def make_place(self, code: str, **overrides) -> Place:
        defaults = {
            "code": code,
            "name": f"夹具 {code}",
            "kind": "attraction",
            "is_synthetic": False,
            "verification_status": "verified",
            "planning_allowed": True,
        }
        defaults.update(overrides)
        return Place.objects.create(**defaults)

    def test_synthetic_node_is_never_locatable(self):
        place = self.make_place(
            "FIX-SYN", is_synthetic=True, coordinate_status="verified",
            latitude=28.2, longitude=112.9, coordinate_source_name="夹具",
        )
        point = map_places.point_from_place(place)
        self.assertFalse(point.locatable)
        self.assertIn("合成", point.reason)
        self.assertIsNone(point.as_dict()["latitude"])

    def test_unverified_coordinate_is_not_locatable(self):
        place = self.make_place("FIX-UNVERIFIED", coordinate_status="unknown", latitude=28.2, longitude=112.9)
        self.assertFalse(map_places.point_from_place(place).locatable)

    def test_out_of_range_coordinate_is_not_locatable(self):
        place = self.make_place(
            "FIX-RANGE", coordinate_status="verified", latitude=999.0, longitude=112.9
        )
        point = map_places.point_from_place(place)
        self.assertFalse(point.locatable)
        self.assertIn("范围", point.reason)

    def test_verified_coordinate_is_locatable(self):
        place = self.make_place(
            "FIX-OK", coordinate_status="verified", latitude=28.19, longitude=112.98,
            coordinate_source_name="测试夹具（非真实数据）",
        )
        point = map_places.point_from_place(place)
        self.assertTrue(point.locatable)
        self.assertEqual(point.as_dict()["coordinate_source"], "测试夹具（非真实数据）")

    def test_payload_marks_route_display_unavailable(self):
        place = self.make_place(
            "FIX-OK2", coordinate_status="verified", latitude=28.19, longitude=112.98
        )
        synthetic = Place.objects.get(code="SYN-A")
        payload = map_places.build_map_payload(
            points=[map_places.point_from_place(place), map_places.point_from_place(synthetic)]
        )
        self.assertEqual(payload["route_display"], "unavailable")
        self.assertEqual(len(payload["points"]), 1)
        self.assertEqual(payload["unlocatable"][0]["code"], "SYN-A")
        self.assertIn("长沙", payload["region"]["name"])


class MapPanelPageTests(T2TestCase):
    """页面：开关关闭不给假成功；私有凭据不出现在 HTML。"""

    def setUp(self):
        super().setUp()
        self.patcher = patch.dict(os.environ, {}, clear=False)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        provider_calls.reset()

    def _set_config(self, payload: dict | None):
        if payload is None:
            path = Path(tempfile.gettempdir()) / "t5-amap-absent.json"
        else:
            handle = tempfile.NamedTemporaryFile(
                prefix="t5_amap_page_", suffix=".json", delete=False, mode="w", encoding="utf8"
            )
            json.dump(payload, handle, ensure_ascii=False)
            handle.close()
            path = Path(handle.name)
            self.addCleanup(lambda: path.unlink(missing_ok=True))
        os.environ["AMAP_CONFIG_PATH"] = str(path)

    def test_disabled_map_panel_has_no_sdk_url_and_no_key(self):
        self._set_config(DISABLED_CONFIG)
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        page = self.client.get(reverse("planning:trip_detail", args=[trip.pk]))
        self.assertEqual(page.status_code, 200)
        html = page.content.decode("utf8")
        self.assertIn("data-map-panel", html)
        self.assertEqual(page.context["map_panel"]["state"], "disabled")
        self.assertNotIn("webapi.amap.com", html)
        self.assertNotIn(PUBLIC_KEY, html)

    def test_corrupt_config_keeps_local_map_and_disables_sdk_on_trip_page(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        for content in (b'\xff', json.dumps(dict(FULL_CONFIG, daily_web_service_limit=float('inf'))).encode()):
            with self.subTest(content=content):
                self._set_config(FULL_CONFIG)
                Path(os.environ['AMAP_CONFIG_PATH']).write_bytes(content)
                page = self.client.get(reverse('planning:trip_detail', args=[trip.pk]))
                self.assertEqual(page.status_code, 200)
                panel = page.context['map_panel']
                self.assertEqual(panel['state'], 'disabled')
                self.assertIn('地图配置不可用', panel['state_note'])
                self.assertFalse(panel['providers']['amap']['ready'])
                self.assertContains(page, 'data-map-panel')
                self.assertNotContains(page, 'webapi.amap.com')
                self.assertNotContains(page, PRIVATE_JS_CODE)
                data = self.client.get(reverse('maps:trip_map_data', args=[trip.pk]))
                self.assertEqual(data.status_code, 200)
                self.assertIn('payload', data.json())

    def test_enabled_map_panel_exposes_only_public_key(self):
        self._set_config(FULL_CONFIG)
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        page = self.client.get(reverse("planning:trip_detail", args=[trip.pk]))
        html = page.content.decode("utf8")
        self.assertIn("webapi.amap.com", html)
        self.assertIn(PUBLIC_KEY, html)
        self.assertIn('data-map-service-host="/_AMapService"', html)
        self.assertEqual(page.context["map_panel"]["providers"]["amap"]["service_host"], "/_AMapService")
        self.assertNotIn(PRIVATE_WS_KEY, html)
        self.assertNotIn(PRIVATE_JS_CODE, html)
        # 手动加载：面板初始是 ready 但需要点击
        self.assertIn("地图进入视口时自动加载", html)

    def test_status_endpoint_is_credential_free(self):
        self._set_config(FULL_CONFIG)
        response = self.client.get(reverse("maps:status"))
        self.assertEqual(response.status_code, 200)
        blob = response.content.decode("utf8")
        self.assertNotIn(PRIVATE_WS_KEY, blob)
        self.assertNotIn(PRIVATE_JS_CODE, blob)
        self.assertIn("service_host_ready", blob)

    def test_trip_map_data_requires_ownership(self):
        self._set_config(DISABLED_CONFIG)
        trip = self.ready_trip(order="SYN-A", rests=())
        bob = Client()
        bob.force_login(self.bob)
        response = bob.get(reverse("maps:trip_map_data", args=[trip.pk]))
        self.assertEqual(response.status_code, 404)

    def test_public_map_data_follows_route_visibility(self):
        from sharing import services as sharing_services
        from sharing.models import PublicRoute

        self._set_config(DISABLED_CONFIG)
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        trip.refresh_from_db()
        result, _ = sharing_services.publish_route(
            user=self.alice, trip=trip, expected_revision=trip.revision, request_key="map-pub",
            title="地图公开路线", summary="", confirmed_fields=["fields", "review"],
        )
        route = PublicRoute.objects.get(pk=result["route_id"])
        guest = Client()
        response = guest.get(reverse("maps:public_map_data", args=[route.pk]))
        self.assertEqual(response.status_code, 200)
        payload = response.json()["payload"]
        self.assertEqual(payload["route_display"], "unavailable")
        # 合成节点不可定位
        self.assertEqual({item["code"] for item in payload["unlocatable"]}, {"SYN-A", "SYN-B"})

        sharing_services.withdraw_route(
            user=self.alice, route=route, expected_revision=route.revision, request_key="map-wd"
        )
        response = guest.get(reverse("maps:public_map_data", args=[route.pk]))
        self.assertEqual(response.status_code, 404)


class SDKProtocolTests(ConfigFileMixin, TestCase):
    """真实官方 JS SDK 的服务代理协议（完全假配置 + 假上游，不访问真实服务）。

    参数名来自真实 Edge 浏览器上观察到的 SDK 请求（不含任何凭据值）：
    address, appname, callback, city, csid, key, language, logversion, platform, s, sdkversion
    """

    SDK_PARAMS = {
        "address": "长沙市",
        "appname": "amap-jsapi",
        "callback": "amapCallback_1",
        "city": "长沙",
        "csid": "qa-csid-0001",
        "key": "CLIENT-JS-KEY-MUST-BE-DROPPED",
        "language": "zh_cn",
        "logversion": "2.0",
        "platform": "JS",
        "s": "rsv3",
        "sdkversion": "2.3.5.6",
    }

    def setUp(self):
        super().setUp()
        self.calls: list[str] = []

    def fake_bytes(self, url: str, **_kwargs) -> bytes:
        self.calls.append(url)
        return json.dumps({"status": "1", "geocodes": []}, ensure_ascii=False).encode("utf8")

    def get_geo(self, params: dict, *, note: str = ""):
        query = urllib.parse.urlencode(params, doseq=True)
        return self.client.get(f"/_AMapService/v3/geocode/geo?{query}")

    def get_coordinate_conversion(self, params: dict):
        query = urllib.parse.urlencode(params, doseq=True)
        return self.client.get(f"/_AMapService/v3/assistant/coordinate/convert?{query}")

    def test_sdk_wgs84_conversion_is_allowed_with_bounded_locations_and_server_credentials(self):
        self.use_config(FULL_CONFIG)
        locations = ";".join(["112.995,28.2180555556"] * 40)
        self.assertGreater(len(locations), 200)
        params = {
            "locations": locations,
            "coordsys": "gps",
            "output": "JSON",
            "key": "CLIENT-JS-KEY-MUST-BE-DROPPED",
            "callback": "amapConvertCallback",
        }
        with patch.object(amap_http, "request_bytes", side_effect=self.fake_bytes):
            response = self.get_coordinate_conversion(params)
        self.assertEqual(response.status_code, 200, response.content.decode("utf8")[:300])
        self.assertTrue(response["Content-Type"].startswith("application/javascript"))
        upstream = self.calls[-1]
        parsed = urllib.parse.urlsplit(upstream)
        forwarded = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, amap_http.AMAP_HOST)
        self.assertEqual(parsed.path, "/v3/assistant/coordinate/convert")
        self.assertEqual(forwarded["locations"], [locations])
        self.assertEqual(forwarded["coordsys"], ["gps"])
        self.assertEqual(forwarded["key"], [PUBLIC_KEY])
        self.assertEqual(forwarded["jscode"], [PRIVATE_JS_CODE])
        self.assertEqual(forwarded["platform"], ["JS"])
        self.assertNotIn("callback", forwarded)
        self.assertNotIn("CLIENT-JS-KEY-MUST-BE-DROPPED", upstream)
        self.assertNotIn(PRIVATE_WS_KEY, upstream)

    def test_coordinate_conversion_rejects_invalid_input_without_upstream_request(self):
        self.use_config(FULL_CONFIG)
        bad_requests = (
            ({"locations": "112.9,28.2", "coordsys": "baidu"}, "COORDINATE_SYSTEM_NOT_ALLOWED"),
            ({"locations": "112.9,28.2;not-a-point", "coordsys": "gps"}, "COORDINATES_INVALID"),
            ({"locations": ";".join(["112.9,28.2"] * 41), "coordsys": "gps"}, "COORDINATES_INVALID"),
            ({"locations": "112.9,28.2"}, "COORDINATES_REQUIRED"),
        )
        for params, error_code in bad_requests:
            with patch.object(amap_http, "request_bytes", side_effect=AssertionError("不应出网")) as fake:
                response = self.get_coordinate_conversion(params)
            self.assertEqual(response.status_code, 400, response.content.decode("utf8"))
            self.assertIn(error_code, response.content.decode("utf8"))
            self.assertFalse(fake.called)

    def test_coordinate_parameters_are_not_enabled_on_other_proxy_paths(self):
        self.use_config(FULL_CONFIG)
        params = {"locations": "112.9,28.2", "coordsys": "gps"}
        with patch.object(amap_http, "request_bytes", side_effect=AssertionError("不应出网")) as fake:
            response = self.get_geo(params)
        self.assertEqual(response.status_code, 400)
        self.assertIn("PARAM_NOT_ALLOWED", response.content.decode("utf8"))
        self.assertFalse(fake.called)

    def test_appname_accepts_percent_encoded_page_url_and_forwards_verbatim(self):
        """真实 SDK 的 appname 是百分号编码的页面 URL（长度 56 附近），必须能通过并原值转发。"""

        self.use_config(FULL_CONFIG)
        encoded = urllib.parse.quote("http://127.0.0.1:8000/planning/trips/123/", safe="")
        self.assertGreater(len(encoded), 40)
        self.assertIn("%", encoded)
        # 观察到的形态：除安全 token 字符外只有 `%`
        self.assertFalse(re.match(r"^[A-Za-z0-9._-]+$", encoded))
        with patch.object(amap_http, "request_bytes", side_effect=self.fake_bytes):
            response = self.get_geo(dict(self.SDK_PARAMS, appname=encoded))
        self.assertEqual(response.status_code, 200, response.content.decode("utf8")[:300])
        upstream = self.calls[-1]
        # 原值转发（urlencode 只做传输层编码，语义不变），上游仍是固定官方主机
        self.assertIn(f"appname={urllib.parse.quote(encoded, safe='')}", upstream)
        self.assertTrue(upstream.startswith(f"https://{amap_http.AMAP_HOST}/v3/geocode/geo?"))

    def test_appname_accepts_plain_page_url_and_safe_token(self):
        self.use_config(FULL_CONFIG)
        for value in (
            "http://127.0.0.1:8000/planning/trips/123/",
            "https://example.invalid/page?a=1&b=2",
            "amap-jsapi",
            "amap_jsapi_v2.0",
        ):
            with patch.object(amap_http, "request_bytes", side_effect=self.fake_bytes):
                response = self.get_geo(dict(self.SDK_PARAMS, appname=value))
            self.assertEqual(response.status_code, 200, f"{value}: {response.content.decode('utf8')[:200]}")

    def test_malformed_appname_is_rejected(self):
        self.use_config(FULL_CONFIG)
        bad_values = (
            "http%3A%2F%2F127.0.0.1%3A8000%2F%ZZ",  # 非法百分号序列
            "http%3A%2F%2F127.0.0.1%2",  # 截断的百分号序列
            "http%3A%2F%2F%2F%2Fevil%0D%0AX",  # 编码后的 CRLF
            "http://127.0.0.1/\n",  # 明文换行
            "ftp://example.invalid/x",  # 非 http/https 来源
            "javascript:alert(1)",
            "file:///etc/passwd",
            "http://",  # 缺主机
            "not a url",
        )
        for value in bad_values:
            with patch.object(amap_http, "request_bytes", side_effect=AssertionError("不应出网")) as fake:
                response = self.get_geo(dict(self.SDK_PARAMS, appname=value))
            self.assertEqual(response.status_code, 400, repr(value))
            self.assertIn("PROTOCOL_PARAM_INVALID", response.content.decode("utf8"), repr(value))
            self.assertFalse(fake.called, repr(value))

    def test_over_long_appname_is_rejected_by_the_global_length_cap(self):
        self.use_config(FULL_CONFIG)
        with patch.object(amap_http, "request_bytes", side_effect=AssertionError("不应出网")) as fake:
            response = self.get_geo(dict(self.SDK_PARAMS, appname="a" * 201))
        self.assertEqual(response.status_code, 400)
        self.assertIn("PARAM_TOO_LONG", response.content.decode("utf8"))
        self.assertFalse(fake.called)

    def test_appname_never_becomes_the_request_target(self):
        """appname 只作为查询参数转发：上游主机/协议不因它改变，不构成 SSRF。"""

        self.use_config(FULL_CONFIG)
        encoded = urllib.parse.quote("http://169.254.169.254/latest/meta-data/", safe="")
        with patch.object(amap_http, "request_bytes", side_effect=self.fake_bytes):
            response = self.get_geo(dict(self.SDK_PARAMS, appname=encoded))
        self.assertEqual(response.status_code, 200)
        upstream = self.calls[-1]
        self.assertTrue(upstream.startswith(f"https://{amap_http.AMAP_HOST}/"))
        self.assertNotIn("169.254.169.254", upstream.split("appname=")[0])

    def test_real_sdk_parameter_set_is_accepted_and_forwarded(self):
        self.use_config(FULL_CONFIG)
        with patch.object(amap_http, "request_bytes", side_effect=self.fake_bytes):
            response = self.get_geo(self.SDK_PARAMS)
        self.assertEqual(response.status_code, 200, response.content.decode("utf8")[:300])
        self.assertEqual(len(self.calls), 1)
        upstream = self.calls[0]
        self.assertTrue(upstream.startswith(f"https://{amap_http.AMAP_HOST}/v3/geocode/geo?"))
        for name, value in (
            ("address", "长沙市"),
            ("appname", "amap-jsapi"),
            ("city", "长沙"),
            ("csid", "qa-csid-0001"),
            ("language", "zh_cn"),
            ("logversion", "2.0"),
            ("platform", "JS"),
            ("s", "rsv3"),
            ("sdkversion", "2.3.5.6"),
        ):
            self.assertIn(f"{name}={urllib.parse.quote(value)}", upstream, name)
        # 服务端注入 JS Key 与安全密钥；客户端 Key 被丢弃；callback 不转发给上游
        self.assertIn(f"key={PUBLIC_KEY}", upstream)
        self.assertIn(f"jscode={PRIVATE_JS_CODE}", upstream)
        self.assertNotIn("CLIENT-JS-KEY-MUST-BE-DROPPED", upstream)
        self.assertNotIn(PRIVATE_WS_KEY, upstream)
        self.assertNotIn("callback=", upstream)

    def test_jsonp_content_type_when_callback_present(self):
        self.use_config(FULL_CONFIG)
        with patch.object(amap_http, "request_bytes", side_effect=self.fake_bytes):
            response = self.get_geo(self.SDK_PARAMS)
        self.assertEqual(response.status_code, 200)
        content_type = response["Content-Type"]
        self.assertTrue(
            content_type.startswith("application/javascript") or content_type.startswith("text/javascript"),
            content_type,
        )
        body = response.content.decode("utf8")
        self.assertTrue(body.startswith("amapCallback_1("), body[:60])
        self.assertTrue(body.rstrip().endswith(");"), body[-20:])
        self.assertIn("geocodes", body)

    def test_plain_json_content_type_without_callback(self):
        self.use_config(FULL_CONFIG)
        params = {key: value for key, value in self.SDK_PARAMS.items() if key != "callback"}
        with patch.object(amap_http, "request_bytes", side_effect=self.fake_bytes):
            response = self.get_geo(params)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Type"].startswith("application/json"), response["Content-Type"])
        self.assertEqual(json.loads(response.content.decode("utf8"))["status"], "1")

    def test_nosniff_is_set_explicitly(self):
        self.use_config(FULL_CONFIG)
        with patch.object(amap_http, "request_bytes", side_effect=self.fake_bytes):
            jsonp = self.get_geo(self.SDK_PARAMS)
            plain = self.get_geo({key: value for key, value in self.SDK_PARAMS.items() if key != "callback"})
        self.assertEqual(jsonp["X-Content-Type-Options"], "nosniff")
        self.assertEqual(plain["X-Content-Type-Options"], "nosniff")
        self.assertEqual(jsonp["Cache-Control"], "no-store")
        self.assertEqual(plain["Cache-Control"], "no-store")

    def test_jsonp_body_escapes_script_breaking_characters(self):
        self.use_config(FULL_CONFIG)

        def nasty_bytes(url: str, **_kwargs) -> bytes:
            self.calls.append(url)
            return json.dumps({"status": "1", "text": "</script><img src=x> &\u2028"}, ensure_ascii=False).encode("utf8")

        with patch.object(amap_http, "request_bytes", side_effect=nasty_bytes):
            response = self.get_geo(self.SDK_PARAMS)
        body = response.content.decode("utf8")
        self.assertNotIn("</script>", body)
        self.assertNotIn("<img", body)
        self.assertNotIn("\u2028", body)
        self.assertIn("\\u003c", body)

    def test_dotted_callback_is_allowed(self):
        self.use_config(FULL_CONFIG)
        params = dict(self.SDK_PARAMS, callback="amap.core.cb_1")
        with patch.object(amap_http, "request_bytes", side_effect=self.fake_bytes):
            response = self.get_geo(params)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content.decode("utf8").startswith("amap.core.cb_1("))

    def test_malicious_callbacks_are_rejected_without_echo(self):
        self.use_config(FULL_CONFIG)
        bad_callbacks = (
            "alert(1)",
            'a";alert(1)//',
            "a\nb",
            "a b",
            "a-b",
            "1abc",
            "a.b.",
            "a[0]",
            "a;b",
            "a" * 80,
        )
        for callback in bad_callbacks:
            with patch.object(amap_http, "request_bytes", side_effect=AssertionError("不应出网")) as fake:
                response = self.get_geo(dict(self.SDK_PARAMS, callback=callback))
            self.assertEqual(response.status_code, 400, callback)
            body = response.content.decode("utf8")
            self.assertIn("CALLBACK_INVALID", body, callback)
            self.assertNotIn("alert(1)", body, callback)
            self.assertFalse(fake.called, callback)

    def test_non_js_platform_is_rejected(self):
        self.use_config(FULL_CONFIG)
        for platform in ("Android", "iOS", "WEB", ""):
            with patch.object(amap_http, "request_bytes", side_effect=AssertionError("不应出网")) as fake:
                response = self.get_geo(dict(self.SDK_PARAMS, platform=platform))
            self.assertEqual(response.status_code, 400, platform)
            self.assertIn("PLATFORM_NOT_ALLOWED", response.content.decode("utf8"))
            self.assertFalse(fake.called, platform)

    def test_protocol_versions_must_be_well_formed(self):
        self.use_config(FULL_CONFIG)
        bad = (
            {"s": "rsv3;drop"},
            {"s": "rsv3'"},
            {"logversion": "2.0<script>"},
            {"sdkversion": "2.3.5.6\\n"},
            {"logversion": "abc"},
            {"sdkversion": "2"},
        )
        for override in bad:
            with patch.object(amap_http, "request_bytes", side_effect=AssertionError("不应出网")) as fake:
                response = self.get_geo(dict(self.SDK_PARAMS, **override))
            self.assertEqual(response.status_code, 400, override)
            self.assertIn("PROTOCOL_PARAM_INVALID", response.content.decode("utf8"), override)
            self.assertFalse(fake.called, override)

    def test_telemetry_path_returns_local_noop_without_forwarding(self):
        self.use_config(FULL_CONFIG)
        with patch.object(amap_http, "request_bytes", side_effect=AssertionError("不应出网")) as fake:
            response = self.client.get("/_AMapService/v3/log/init?platform=JS&s=rsv3")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"/* noop */")
        self.assertEqual(response["Content-Type"], "application/javascript; charset=utf-8")
        self.assertFalse(fake.called)

    def test_path_traversal_still_rejected_with_sdk_params(self):
        self.use_config(FULL_CONFIG)
        with patch.object(amap_http, "request_bytes", side_effect=AssertionError("不应出网")) as fake:
            response = self.client.get(
                "/_AMapService/v3/geocode/geo/../../v3/log/init?platform=JS"
            )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(fake.called)

    def test_client_credentials_are_still_refused_or_dropped(self):
        self.use_config(FULL_CONFIG)
        with patch.object(amap_http, "request_bytes", side_effect=AssertionError("不应出网")) as fake:
            response = self.get_geo(dict(self.SDK_PARAMS, jscode="attacker"))
        self.assertEqual(response.status_code, 400)
        self.assertIn("JSCode_NOT_ALLOWED", response.content.decode("utf8"))
        self.assertFalse(fake.called)

        with patch.object(amap_http, "request_bytes", side_effect=self.fake_bytes):
            response = self.get_geo(dict(self.SDK_PARAMS, key=PRIVATE_WS_KEY))
        self.assertEqual(response.status_code, 200)
        upstream = self.calls[-1]
        self.assertNotIn(PRIVATE_WS_KEY, upstream, "私有 Web Service Key 被拿来冒充 JS SDK 代理 Key")
        self.assertIn(f"key={PUBLIC_KEY}", upstream)

    def test_daily_limit_still_guards_the_sdk_path(self):
        self.use_config(dict(FULL_CONFIG, daily_web_service_limit=1))
        with patch.object(amap_http, "request_bytes", side_effect=self.fake_bytes):
            first = self.get_geo(self.SDK_PARAMS)
            second = self.get_geo(self.SDK_PARAMS)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 429)
        self.assertEqual(len(self.calls), 1)

    def test_upstream_failure_keeps_structured_error_for_jsonp(self):
        self.use_config(FULL_CONFIG)
        with patch.object(
            amap_http, "request_bytes", side_effect=amap_http.UpstreamError("UPSTREAM_TIMEOUT")
        ):
            response = self.get_geo(self.SDK_PARAMS)
        self.assertEqual(response.status_code, 504)
        body = response.content.decode("utf8")
        self.assertIn("UPSTREAM_TIMEOUT", body)
        self.assertNotIn(PRIVATE_JS_CODE, body)
        self.assertNotIn(PRIVATE_WS_KEY, body)


class MapNetworkBoundaryTests(TestCase):
    """出网边界：固定主机、禁止重定向、响应有界。"""

    def test_non_official_host_is_refused_before_any_network(self):
        for url in (
            "https://evil.example/v3/geocode/regeo",
            "http://restapi.amap.com/v3/geocode/regeo",
            "https://restapi.amap.com.evil.example/v3/geocode/regeo",
        ):
            with self.assertRaises(amap_http.UpstreamError) as ctx:
                amap_http.request_bytes(url)
            self.assertEqual(ctx.exception.reason, "HOST_NOT_ALLOWED", url)

    def test_redirect_handler_blocks_following(self):
        handler = amap_http._BlockRedirects()
        with self.assertRaises(amap_http.UpstreamError) as ctx:
            handler.redirect_request(None, None, 302, "Found", {}, "https://evil.example/x")
        self.assertEqual(ctx.exception.reason, "UPSTREAM_REDIRECT_BLOCKED")

    def _fake_opener(self, *, final_url: str, payload: bytes = b"{}"):
        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def geturl(self):
                return final_url

            def read(self, size):
                return payload if len(payload) <= size else payload[: size + 1]

        class FakeOpener:
            def open(self, request, timeout=None):
                return FakeResponse()

        return FakeOpener()

    def test_final_url_outside_official_host_is_refused(self):
        opener = self._fake_opener(final_url="https://evil.example/v3/geocode/regeo")
        with patch.object(amap_http.urllib.request, "build_opener", return_value=opener):
            with self.assertRaises(amap_http.UpstreamError) as ctx:
                amap_http.request_bytes("https://restapi.amap.com/v3/geocode/regeo")
        self.assertEqual(ctx.exception.reason, "UPSTREAM_REDIRECT_BLOCKED")

    def test_oversized_response_is_refused(self):
        opener = self._fake_opener(
            final_url="https://restapi.amap.com/v3/geocode/regeo", payload=b"x" * (256 * 1024 + 10)
        )
        with patch.object(amap_http.urllib.request, "build_opener", return_value=opener):
            with self.assertRaises(amap_http.UpstreamError) as ctx:
                amap_http.request_bytes("https://restapi.amap.com/v3/geocode/regeo")
        self.assertEqual(ctx.exception.reason, "UPSTREAM_TOO_LARGE")

    def test_official_host_passes(self):
        opener = self._fake_opener(
            final_url="https://restapi.amap.com/v3/geocode/regeo", payload=b'{"status":"1"}'
        )
        with patch.object(amap_http.urllib.request, "build_opener", return_value=opener):
            body = amap_http.request_bytes("https://restapi.amap.com/v3/geocode/regeo")
        self.assertEqual(body, b'{"status":"1"}')


class WebServiceParamBoundaryTests(ConfigFileMixin, TestCase):
    """内部入口也要落实适配边界：参数白名单、凭据参数由服务端注入。"""

    def setUp(self):
        super().setUp()
        self.use_config(FULL_CONFIG)
        self.calls: list[str] = []

    def fake_bytes(self, url: str, **_kwargs) -> bytes:
        self.calls.append(url)
        return json.dumps({"status": "1"}).encode("utf8")

    def test_credential_params_from_caller_are_refused(self):
        with patch.object(amap_http, "request_bytes", side_effect=AssertionError("不应出网")):
            for name in ("key", "jscode"):
                with self.assertRaises(web_service.MapPermissionError) as ctx:
                    web_service.request_json("/v3/geocode/regeo", {name: "attacker"})
                self.assertEqual(ctx.exception.code, "CREDENTIAL_PARAM_NOT_ALLOWED")

    def test_unknown_param_is_refused(self):
        with patch.object(amap_http, "request_bytes", side_effect=AssertionError("不应出网")):
            with self.assertRaises(web_service.MapPermissionError) as ctx:
                web_service.request_json("/v3/geocode/regeo", {"target": "http://evil.example"})
        self.assertEqual(ctx.exception.code, "PARAM_NOT_ALLOWED")

    def test_too_many_params_and_too_long_value_are_refused(self):
        with patch.object(amap_http, "request_bytes", side_effect=AssertionError("不应出网")):
            with self.assertRaises(web_service.MapPermissionError) as ctx:
                web_service.request_json(
                    "/v3/geocode/regeo", {f"p{index}": "1" for index in range(21)}
                )
            self.assertEqual(ctx.exception.code, "PARAM_COUNT_EXCEEDED")
            with self.assertRaises(web_service.MapPermissionError) as ctx:
                web_service.request_json("/v3/geocode/regeo", {"location": "1" * 201})
            self.assertEqual(ctx.exception.code, "PARAM_TOO_LONG")

    def test_allowed_param_is_forwarded_with_server_key(self):
        with patch.object(amap_http, "request_bytes", side_effect=self.fake_bytes):
            web_service.request_json("/v3/geocode/regeo", {"location": "112.9,28.2"})
        self.assertEqual(len(self.calls), 1)
        self.assertIn("location=112.9%2C28.2", self.calls[0])
        self.assertIn(f"key={PRIVATE_WS_KEY}", self.calls[0])


class WebServiceGateTests(ConfigFileMixin, TestCase):
    """许可闸门：未开启/限额 0 不发请求；持久保存必须两项同时具备。"""

    def setUp(self):
        super().setUp()
        self.calls: list[str] = []

    def fake_bytes(self, url: str, **_kwargs) -> bytes:
        self.calls.append(url)
        return json.dumps({"status": "1", "count": "0"}).encode("utf8")

    def test_disabled_never_calls_upstream(self):
        self.use_config(DISABLED_CONFIG)
        with patch.object(amap_http, "request_bytes", side_effect=AssertionError("不应出网")) as fake:
            with self.assertRaises(web_service.MapPermissionError) as ctx:
                web_service.request_json("/v3/geocode/regeo", {"location": "1,2"})
        self.assertEqual(ctx.exception.code, "WEB_SERVICE_DISABLED")
        self.assertFalse(fake.called)

    def test_zero_limit_never_calls_upstream(self):
        self.use_config(dict(FULL_CONFIG, daily_web_service_limit=0))
        with patch.object(amap_http, "request_bytes", side_effect=AssertionError("不应出网")) as fake:
            with self.assertRaises(web_service.MapPermissionError) as ctx:
                web_service.request_json("/v3/geocode/regeo", {"location": "1,2"})
        self.assertEqual(ctx.exception.code, "DAILY_LIMIT_ZERO")
        self.assertFalse(fake.called)

    def test_enabled_call_uses_private_key_only_server_side(self):
        self.use_config(FULL_CONFIG)
        with patch.object(amap_http, "request_bytes", side_effect=self.fake_bytes):
            payload = web_service.request_json("/v3/geocode/regeo", {"location": "1,2"})
        self.assertEqual(payload["status"], "1")
        self.assertEqual(len(self.calls), 1)
        self.assertIn(f"key={PRIVATE_WS_KEY}", self.calls[0])
        self.assertNotIn(PUBLIC_KEY, self.calls[0])

    def test_path_outside_allow_list_is_refused(self):
        self.use_config(FULL_CONFIG)
        with patch.object(amap_http, "request_bytes", side_effect=AssertionError("不应出网")):
            with self.assertRaises(web_service.MapPermissionError) as ctx:
                web_service.request_json("/v3/distance", {"origins": "1,2"})
        self.assertEqual(ctx.exception.code, "PATH_NOT_ALLOWED")

    def test_storage_gate_needs_both_conditions(self):
        self.use_config(dict(FULL_CONFIG, allow_provider_storage=False, storage_permission_reference=STORAGE_REF))
        self.assertEqual(web_service.storage_gate().code, "STORAGE_NOT_ALLOWED")
        self.use_config(dict(FULL_CONFIG, allow_provider_storage=True, storage_permission_reference=""))
        self.assertEqual(web_service.storage_gate().code, "STORAGE_REFERENCE_MISSING")
        self.use_config(dict(FULL_CONFIG, allow_provider_storage=True, storage_permission_reference=STORAGE_REF))
        self.assertTrue(web_service.storage_gate().allowed)

    def test_transport_collection_is_not_implemented_and_never_calls(self):
        self.use_config(dict(FULL_CONFIG, allow_provider_storage=True, storage_permission_reference=STORAGE_REF))
        with patch.object(amap_http, "request_bytes", side_effect=AssertionError("不应出网")) as fake:
            with self.assertRaises(web_service.MapPermissionError) as ctx:
                web_service.collect_transport_matrix()
        self.assertEqual(ctx.exception.code, "COLLECTION_NOT_IMPLEMENTED")
        self.assertFalse(fake.called)
        self.assertFalse(web_service.TRANSPORT_COLLECTION_IMPLEMENTED)

    def test_only_health_metadata_is_persisted_not_provider_data(self):
        """Only explicit staff connection-check metadata may be stored here."""
        from django.apps import apps
        models = list(apps.get_app_config('maps').get_models())
        self.assertEqual([model.__name__ for model in models], ['MapServiceHealth'])
        self.assertEqual({field.name for field in models[0]._meta.fields},
                         {'id', 'provider', 'state', 'config_stamp', 'checked_at'})
