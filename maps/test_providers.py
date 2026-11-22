"""Provider selection changes display, never the saved route or billing model."""
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest.mock import patch
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.http import HttpResponse
from django.template import engines
from django.test import Client, TestCase, override_settings
from django.urls import include, path, reverse

from accounts.models import Profile
from maps.config import AmapConfig
from maps.models import MapServiceHealth
from maps.panels import panel_context
from maps.providers import health_summary, navigation_urls, provider_settings


class MapProviderTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('map-user', password='Map-test-2026')
        self.staff = get_user_model().objects.create_user('map-staff', is_staff=True)
        self.cfg = AmapConfig(map_enabled=True, js_api_key='public-test-key', js_security_code='PRIVATE-TEST-CODE')

    def test_error_page_without_map_payload_can_render(self):
        template = engines['django'].from_string('{% include "maps/_map_panel.html" %}')
        self.assertIn('data-map-panel', template.render({}))

    @override_settings(ROOT_URLCONF="maps.test_providers")
    def test_configured_baidu_pages_allow_browser_origin_referrer(self):
        referrer_meta = b'<meta name="referrer" content="strict-origin-when-cross-origin">'
        with TemporaryDirectory() as directory:
            config = Path(directory) / "baidu.json"
            with patch.dict(os.environ, {"BAIDU_MAP_CONFIG_PATH": str(config)}):
                self.assertEqual(self.client.get("/__map_fixture__/").content.count(referrer_meta), 0)

                config.write_text(json.dumps({"map_enabled": True, "js_api_key": "browser-ak"}), encoding="utf-8")
                self.assertEqual(self.client.get("/__map_fixture__/").content.count(referrer_meta), 1)
                self.assertEqual(self.client.get(reverse("home")).content.count(referrer_meta), 0)

                self.client.force_login(self.staff)
                self.assertEqual(self.client.get(reverse("management:overview")).content.count(referrer_meta), 1)

    def test_preference_is_owned_and_validated(self):
        url = reverse('maps:preference')
        self.assertEqual(self.client.post(url, {'provider': 'baidu'}).status_code, 302)
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url, {'provider': 'evil'}).status_code, 400)
        self.assertFalse(Profile.objects.filter(user=self.user).exists())
        self.assertEqual(self.client.post(url, {'provider': 'baidu', 'user': self.staff.pk}).status_code, 200)
        self.assertEqual(Profile.objects.get(user=self.user).map_provider, 'baidu')
        self.assertFalse(Profile.objects.filter(user=self.staff).exists())
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.user)
        self.assertEqual(csrf.post(url, {'provider': 'amap'}).status_code, 403)
        self.assertEqual(Profile.objects.get(user=self.user).map_provider, 'baidu')

    def test_baidu_missing_invalid_and_public_only_config(self):
        with TemporaryDirectory() as directory:
            file = Path(directory) / 'baidu.json'
            with patch.dict(os.environ, {'BAIDU_MAP_CONFIG_PATH': str(file)}):
                self.assertFalse(provider_settings('baidu')['ready'])
                file.write_text('[]', encoding='utf-8')
                self.assertFalse(provider_settings('baidu')['ready'])
                file.write_text(json.dumps({'map_enabled': True, 'js_api_key': 'browser-ak', 'private_key': 'PRIVATE'}), encoding='utf-8')
                cfg = provider_settings('baidu')
                self.assertTrue(cfg['ready'])
                self.assertIn('ak=browser-ak', cfg['sdk_url'])
                self.assertNotIn('PRIVATE', json.dumps(cfg))

    def test_health_requires_staff_real_report_and_matching_configuration(self):
        url = reverse('maps:health', args=['amap'])
        self.client.force_login(self.user)
        self.assertEqual(self.client.post(url, {'action': 'start'}).status_code, 302)
        self.client.force_login(self.staff)
        with patch('maps.config.load_config', return_value=self.cfg):
            self.assertEqual(health_summary('amap')['state_label'], '待检测')
            response = self.client.post(url, {'action': 'start'})
            self.assertEqual(response.status_code, 200)
            self.assertNotIn('PRIVATE-TEST-CODE', response.content.decode())
            self.assertFalse(MapServiceHealth.objects.exists())
            stamp = response.json()['config']['stamp']
            self.assertEqual(self.client.post(url, {'state': 'online', 'stamp': 'stale'}).status_code, 400)
            report = self.client.post(url, {'state': 'online', 'stamp': stamp})
            self.assertTrue(report.json()['status']['online'])
            self.assertTrue(report.json()['status']['checked_at'])
            self.assertEqual(health_summary('amap')['state_label'], '在线')
            self.client.post(url, {'state': 'failed', 'stamp': stamp})
            self.assertEqual(health_summary('amap')['state_label'], '检测异常')
        with patch('maps.config.load_config', return_value=AmapConfig()):
            self.assertFalse(health_summary('amap')['online'])
            self.assertEqual(self.client.post(url, {'action': 'start'}).status_code, 400)

    def test_navigation_keeps_coordinate_type_explicit(self):
        point = {'display_longitude': 112.98, 'display_latitude': 28.19, 'name': '参考位置'}
        before = dict(point)
        urls = navigation_urls(point)
        self.assertIn('uri.amap.com/navigation', urls['amap'])
        self.assertIn('api.map.baidu.com/direction', urls['baidu'])
        self.assertIn('coord_type=gcj02', urls['baidu'])
        self.assertEqual(point, before)


def map_fixture(request):
    payload = {'points': [{'code': 'P1', 'name': '湖南烈士公园', 'kind': 'attraction', 'order_index': 0,
                           'display_longitude': 112.987, 'display_latitude': 28.213}],
               'unlocatable': [], 'region': {'display_center': [112.98, 28.19], 'zoom': 11},
               'notice': '静态路段估算，不含实时交通', 'route_segments': [
                   {'from': 'P0', 'to': 'P1', 'path': [[112.98, 28.19], [112.987, 28.213]],
                    'returning': False, 'seconds': 600}], 'drive_leg_count': 1}
    context = panel_context(payload=payload, data_url=request.path)
    context.update(placement=request.GET.get("placement"), workspace_map=True, live_location=True, trip=SimpleNamespace(status='in_progress'))
    template = engines['django'].from_string('''{% extends "base.html" %}{% block content %}
      <button data-map-target="P1">查看湖南烈士公园</button>
      <a data-map-navigation data-place-name="湖南烈士公园" data-amap-url="https://uri.amap.com/navigation" data-baidu-url="https://api.map.baidu.com/direction" href="https://uri.amap.com/navigation"><span data-map-nav-label>高德导航</span></a>
      {% if placement == "below" %}<div style="height: 150vh"></div>{% endif %}
      {% if placement == "hidden" %}<details><summary>显示地图</summary>{% endif %}
      {% include "maps/_map_panel.html" %}
      {% if placement == "hidden" %}</details>{% endif %}{% endblock %}''')
    return HttpResponse(template.render(context, request))


urlpatterns = [path('__map_fixture__/', map_fixture), path('', include('config.urls'))]


@override_settings(ROOT_URLCONF='maps.test_providers')
class MapProviderBrowserTests(StaticLiveServerTestCase):
    def test_switch_persistence_coordinates_failure_and_admin_probe(self):
        password = 'Map-test-2026'
        user = get_user_model().objects.create_user('map-browser', password=password, is_staff=True)
        with TemporaryDirectory() as directory:
            file = Path(directory) / 'baidu.json'
            file.write_text(json.dumps({'map_enabled': True, 'js_api_key': 'baidu-test'}), encoding='utf-8')
            amap = AmapConfig(map_enabled=True, js_api_key='amap-test', js_security_code='amap-test-code')
            with patch.dict(os.environ, {'BAIDU_MAP_CONFIG_PATH': str(file)}), patch('maps.config.load_config', return_value=amap):
                run = subprocess.run(['node', str(Path(__file__).with_name('providers_browser.cjs')),
                                      self.live_server_url, user.username, password], capture_output=True, text=True, encoding='utf-8', timeout=90)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(Profile.objects.get(user=user).map_provider, 'baidu')
        self.assertEqual(set(MapServiceHealth.objects.values_list('provider', flat=True)), {'amap', 'baidu'})
        self.assertFalse(MapServiceHealth.objects.exclude(state='online').exists())
