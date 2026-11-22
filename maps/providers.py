"""Local provider settings and public SDK configuration; no routing calculations."""
import json
import os
from pathlib import Path
from urllib.parse import urlencode

from django.conf import settings
from . import config

NAMES = {'amap': '高德地图', 'baidu': '百度地图'}


def provider_settings(provider):
    if provider not in NAMES:
        raise ValueError('Unknown map provider')
    if provider == 'amap':
        cfg = config.load_config()
        path = Path(cfg.path) if cfg.path else config.config_path()
        enabled, ready = cfg.map_enabled, cfg.sdk_ready
        url = 'https://webapi.amap.com/maps?' + urlencode({'v': '2.0', 'key': cfg.js_api_key}) if ready else ''
        service_ready = cfg.service_host_ready
    else:
        path = Path(os.environ.get('BAIDU_MAP_CONFIG_PATH') or settings.BASE_DIR / 'secrets/baidu.json')
        try:
            raw = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        enabled = config._as_bool(raw.get('map_enabled'))
        key = config._as_text(raw.get('js_api_key'))
        ready = bool(enabled and key)
        url = 'https://api.map.baidu.com/api?' + urlencode({'v': '1.0', 'type': 'webgl', 'ak': key}) if ready else ''
        service_ready = False
    try:
        revision = str(path.stat().st_mtime_ns)
    except OSError:
        revision = 'missing'
    return {'provider': provider, 'name': NAMES[provider], 'ready': ready,
            'state': 'ready' if ready else 'unconfigured' if enabled else 'disabled',
            'sdk_url': url, 'service_host': config.SERVICE_HOST_PATH, 'service_ready': service_ready,
            'stamp': f'{path}:{revision}:{int(ready)}'}


def all_settings():
    return {provider: {k: v for k, v in provider_settings(provider).items() if k != 'stamp'} for provider in NAMES}


def user_provider(user):
    if user.is_authenticated:
        from accounts.models import Profile
        return Profile.objects.filter(user=user).values_list('map_provider', flat=True).first() or 'amap'
    return 'amap'


def navigation_urls(point):
    lng, lat, name = point['display_longitude'], point['display_latitude'], point['name']
    return {
        'amap': 'https://uri.amap.com/navigation?' + urlencode({
            'to': f'{lng},{lat},{name}', 'mode': 'car', 'callnative': 1, 'src': 'short-trip-planner'}),
        'baidu': 'https://api.map.baidu.com/direction?' + urlencode({
            'origin': '我的位置', 'destination': f'latlng:{lat},{lng}|name:{name}',
            'mode': 'driving', 'coord_type': 'gcj02', 'output': 'html', 'src': 'webapp.short-trip-planner'}),
    }


def health_summary(provider):
    from .models import MapServiceHealth
    cfg = provider_settings(provider)
    health = MapServiceHealth.objects.filter(provider=provider, config_stamp=cfg['stamp']).first()
    state = health.state if cfg['ready'] and health else 'pending' if cfg['ready'] else 'unconfigured'
    return {'provider': provider, 'name': NAMES[provider], 'configured': cfg['ready'],
            'online': state == 'online', 'state_label': {
                'online': '在线', 'failed': '检测异常', 'pending': '待检测', 'unconfigured': '未配置'}[state],
            'detail': '本浏览器地图加载检测' if health and cfg['ready'] else '配置已就绪，尚未检测在线状态' if cfg['ready'] else '未启用或缺少 JS Key，使用本地底图',
            'checked_at': health.checked_at if health and cfg['ready'] else None}
