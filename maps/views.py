"""地图视图：状态查询与面板数据（工作台/公开页）。

不读取真实配置内容，也不把任何私有凭据放进上下文或响应。
同源服务代理在 `maps.proxy`（挂在 `/maps/_AMapService/`）。
"""

from __future__ import annotations

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.views.decorators.http import require_GET
from django.views.decorators.http import require_POST
from django.contrib.admin.views.decorators import staff_member_required
from . import providers

from catalog.models import Place
from django.shortcuts import get_object_or_404
from planning import services as planning_services
from planning.shortcuts import handle_domain_errors
from sharing import services as sharing_services

from . import config as amap_config
from . import places as map_places
from .panels import trip_payload


def map_status() -> dict:
    """可安全渲染的状态摘要：只回答“配没配/开没开”，不含任何凭据值。"""

    return amap_config.load_config().public_status()


@require_GET
def map_status_view(request):
    """状态查询（只读、无凭据）。"""

    return JsonResponse({"ok": True, "status": map_status()})


@login_required
@require_POST
def preference(request):
    provider = request.POST.get('provider')
    if provider not in providers.NAMES:
        return JsonResponse({'ok': False}, status=400)
    from accounts.models import Profile
    profile = Profile.for_user(request.user)
    profile.map_provider = provider
    profile.save(update_fields=['map_provider'])
    return JsonResponse({'ok': True, 'provider': provider})


@staff_member_required
@require_POST
def health(request, provider):
    if provider not in providers.NAMES:
        return JsonResponse({'ok': False}, status=400)
    cfg = providers.provider_settings(provider)
    if not cfg['ready']:
        return JsonResponse({'ok': False, 'message': '请先在本机配置文件中启用并配置此地图。'}, status=400)
    if request.POST.get('action') == 'start':
        return JsonResponse({'ok': True, 'config': cfg})
    if request.POST.get('state') not in ('online', 'failed') or request.POST.get('stamp') != cfg['stamp']:
        return JsonResponse({'ok': False}, status=400)
    from .models import MapServiceHealth
    MapServiceHealth.objects.update_or_create(provider=provider, defaults={
        'state': request.POST['state'], 'config_stamp': cfg['stamp']})
    summary = providers.health_summary(provider)
    summary['checked_at'] = summary['checked_at'].isoformat()
    return JsonResponse({'ok': True, 'status': summary})


@login_required
@handle_domain_errors
@require_GET
def trip_map_data(request, pk: int):
    """工作台地图数据：本人行程的顺序与起点（可定位点 + 不可定位清单）。"""

    trip = planning_services.get_own_trip(request.user, pk)
    return JsonResponse({"ok": True, "payload": trip_payload(trip)})


@require_GET
def place_map_data(request, code: str):
    """公开地点详情地图：只返回当前启用地点的参考点，不写库或取商业 POI。"""

    place = get_object_or_404(
        Place,
        code=code,
        is_enabled=True,
        planning_allowed=True,
    )
    point = map_places.point_from_place(place)
    return JsonResponse({"ok": True, "payload": map_places.build_map_payload(points=[point])})


@handle_domain_errors
@require_GET
def public_map_data(request, route_id: int):
    """公开页地图数据：只读公开投影，不借私有外键取数。"""

    route = sharing_services.get_visible_route(route_id)
    version = route.latest_version
    projection = version.projection if version is not None else {}
    points = map_places.points_from_projection(projection)
    return JsonResponse({"ok": True, "payload": map_places.build_map_payload(points=points)})
