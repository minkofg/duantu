"""地图面板上下文：供工作台与公开页 include 使用。

显示选择器在调用时延迟导入，避免 planning 与地图模块初始化时循环依赖。
"""

from __future__ import annotations

from django.urls import reverse

from . import config as amap_config
from . import places as map_places
from .providers import all_settings

#: 官方 SDK 脚本地址（v2）；`key` 是官方要求的公开 JS Key
SDK_SCRIPT_TEMPLATE = "https://webapi.amap.com/maps?v=2.0&key={key}"


def panel_context(*, payload: dict, data_url: str) -> dict:
    cfg = amap_config.load_config()
    if cfg.sdk_ready:
        sdk_url = SDK_SCRIPT_TEMPLATE.format(key=cfg.js_api_key.strip())
        state = "ready"
        state_note = "地图进入视口时自动请求官方 SDK；加载失败后可手动重试。"
    elif not cfg.map_enabled:
        sdk_url = ""
        state = "disabled"
        state_note = "地图功能未启用（map_enabled=false）；不会加载官方 SDK，也不会发出任何地图请求。"
        if cfg.load_state in {"unreadable", "invalid_json", "not_object", "invalid_values"}:
            state_note = "地图配置不可用，已禁用高德服务；仍可使用本地底图。"
    else:
        sdk_url = ""
        state = "unconfigured"
        state_note = "地图功能已启用但缺少必需的 JS Key；不会加载官方 SDK。"
    return {
        "map_panel": {
            "state": state,
            "state_note": state_note,
            "sdk_url": sdk_url,
            "service_host": amap_config.SERVICE_HOST_PATH,
            "service_host_ready": cfg.service_host_ready,
            "data_url": data_url,
            "payload": payload,
            "notice": payload["notice"],
            "region": payload["region"],
            "providers": all_settings(),
        }
    }


def trip_payload(trip) -> dict:
    """Use the same route basis for the workbench panel and its refresh endpoint."""
    from planning.guided_views import _display_plan, _map_payload

    plan = trip.plans.filter(kind="draft").order_by("-version_no").first()
    if plan is not None and plan.order:
        return _map_payload(trip, list(plan.order))
    display = _display_plan(trip)
    if display["display_plan"] is not None:
        return _map_payload(trip, display["display_order"], plan=display["display_plan"])
    return _map_payload(trip, list(trip.reference_order or []))


def trip_panel(trip) -> dict:
    """工作台面板：数据来自本人当前显示的有效路线。"""
    return panel_context(
        payload=trip_payload(trip),
        data_url=reverse("maps:trip_map_data", args=[trip.pk]),
    )


def place_panel(place) -> dict:
    """Public place-detail panel: show one enabled place reference point."""

    point = map_places.point_from_place(place)
    return panel_context(
        payload=map_places.build_map_payload(points=[point]),
        data_url=reverse("maps:place_map_data", args=[place.code]),
    )


def public_panel(route, projection: dict) -> dict:
    """公开页面板：只读公开投影（坐标与核实状态本身是公共资料）。"""

    points = map_places.points_from_projection(projection)
    return panel_context(
        payload=map_places.build_map_payload(points=points),
        data_url=reverse("maps:public_map_data", args=[route.pk]),
    )
