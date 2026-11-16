"""定位适配：把「节点」变成地图上的点，并**明确**哪些节点不能定位。

规则（不猜坐标）：
- 合成数据集节点（`Place.is_synthetic=True`）一律**不定位**，即使夹具里带了坐标；
- 坐标必须是 `coordinate_status == verified` 且经纬度同时存在、在有效范围内；
- 无可靠坐标的节点进入 `unlocatable` 列表，附可读原因，绝不投到真实景区位置；
- 只提供**点**与顺序高亮：不生成连线、不把顺序当驾车路径，在线驾车展示也不进入
  GA/tripcalc 的交通依据（这里明确标注 `route_display="unavailable"`）。

本模块只读公共资料，不做任何写入，也不请求任何在线服务。
"""

from __future__ import annotations

from dataclasses import dataclass

from catalog.models import Place, PlaceVersion

from .coordinates import map_coordinates

#: 长沙区域初始视野：**只是地图视野中心**，不是任何景点坐标，也不代表景点位置。
CHANGSHA_VIEW = {
    "name": "长沙",
    "center": [112.938814, 28.228209],
    "zoom": 11,
    "coordinate_system": "WGS84",
    "note": "长沙区域视野中心为固定展示常量，仅用于地图初始视野，不是任何景点的坐标。",
}

ROUTE_DISPLAY_NOTE = (
    "地图只显示参考点与顺序高亮，不绘制连线；任何在线地图显示都不是核算使用的驾车路径。"
)

SYNTHETIC_REASON = "合成数据节点不参与真实定位（不猜坐标、不投到真实景区）"


@dataclass(frozen=True)
class MapPoint:
    code: str
    name: str
    kind: str
    order_index: int | None
    locatable: bool
    reason: str
    latitude: float | None
    longitude: float | None
    coordinate_source: str
    coordinate_source_url: str
    coordinate_source_date: str
    coordinate_system: str
    position_role: str
    position_note: str
    entrance_verified: bool | None
    synthetic: bool

    def as_dict(self) -> dict:
        return {
            "code": self.code,
            "name": self.name,
            "kind": self.kind,
            "order_index": self.order_index,
            "locatable": self.locatable,
            "reason": self.reason,
            "latitude": self.latitude if self.locatable else None,
            "longitude": self.longitude if self.locatable else None,
            "coordinate_system": self.coordinate_system if self.locatable else "",
            "coordinate_source": self.coordinate_source if self.locatable else "",
            "coordinate_source_url": self.coordinate_source_url if self.locatable else "",
            "coordinate_source_date": self.coordinate_source_date if self.locatable else "",
            "position_role": self.position_role if self.locatable else "",
            "position_note": self.position_note if self.locatable else "",
            "entrance_verified": self.entrance_verified if self.locatable else None,
            "synthetic": self.synthetic,
        }


def locatability(
    *, latitude, longitude, coordinate_status: str, synthetic: bool
) -> tuple[bool, str]:
    """返回 (是否可定位, 不可定位原因)。"""

    if synthetic:
        return False, SYNTHETIC_REASON
    if coordinate_status != "verified":
        return False, "坐标未核实"
    if latitude is None or longitude is None:
        return False, "缺少可靠坐标"
    try:
        lat = float(latitude)
        lng = float(longitude)
    except (TypeError, ValueError):
        return False, "坐标格式不合法"
    if not -90.0 <= lat <= 90.0 or not -180.0 <= lng <= 180.0:
        return False, "坐标超出有效范围"
    return True, ""


def _point(
    *,
    code: str,
    name: str,
    kind: str,
    order_index: int | None,
    latitude,
    longitude,
    coordinate_status: str,
    coordinate_source: str,
    synthetic: bool,
    coordinate_source_url: str = "",
    coordinate_source_date: str = "",
    coordinate_system: str = "GCJ-02",
    position_role: str = "",
    position_note: str = "",
    entrance_verified: bool | None = None,
) -> MapPoint:
    ok, reason = locatability(
        latitude=latitude, longitude=longitude, coordinate_status=coordinate_status, synthetic=synthetic
    )
    return MapPoint(
        code=code,
        name=name,
        kind=kind,
        order_index=order_index,
        locatable=ok,
        reason=reason,
        latitude=float(latitude) if ok else None,
        longitude=float(longitude) if ok else None,
        coordinate_source=coordinate_source if ok else "",
        coordinate_source_url=coordinate_source_url if ok else "",
        coordinate_source_date=coordinate_source_date if ok else "",
        coordinate_system=coordinate_system if ok else "",
        position_role=position_role if ok else "",
        position_note=position_note if ok else "",
        entrance_verified=entrance_verified if ok else None,
        synthetic=synthetic,
    )


def _position_metadata(place: Place) -> dict:
    version = place.latest_version()
    metadata = (version.source_metadata or {}) if version is not None else {}
    provenance = metadata.get("provenance") or {}
    position = provenance.get("position") or {}
    source_kind = str(position.get("source_kind") or "")
    coordinate_system = str(position.get("crs") or "")
    if not coordinate_system and source_kind.startswith(("osm_", "wikidata_", "researcher_preset")):
        coordinate_system = "WGS84"
    if not coordinate_system:
        # Existing verified Place coordinates predate per-version CRS metadata and were
        # already rendered directly by AMap. Preserve that behavior for those entries.
        coordinate_system = "GCJ-02"
    return {
        "coordinate_system": coordinate_system,
        "coordinate_source_url": str(position.get("source_url") or place.coordinate_source_url or ""),
        "coordinate_source_date": str(position.get("source_date") or place.coordinate_source_date or ""),
        "position_role": str(position.get("point_role") or ""),
        "position_note": str(position.get("note") or ""),
        "entrance_verified": position.get("entrance_verified"),
    }


def point_from_place(place: Place, *, order_index: int | None = None) -> MapPoint:
    metadata = _position_metadata(place)
    return _point(
        code=place.code,
        name=place.name,
        kind=place.kind,
        order_index=order_index,
        latitude=place.latitude,
        longitude=place.longitude,
        coordinate_status=place.coordinate_status,
        coordinate_source=place.coordinate_source_name,
        coordinate_source_url=metadata["coordinate_source_url"],
        coordinate_source_date=metadata["coordinate_source_date"],
        coordinate_system=metadata["coordinate_system"],
        position_role=metadata["position_role"],
        position_note=metadata["position_note"],
        entrance_verified=metadata["entrance_verified"],
        synthetic=bool(place.is_synthetic),
    )


def point_from_stop(stop: dict, *, order_index: int | None = None) -> MapPoint:
    """从**公开投影**里的景点条目构造点（公开页只读投影，不另开私有取数路径）。"""

    return _point(
        code=str(stop.get("code") or ""),
        name=str(stop.get("name") or stop.get("code") or ""),
        kind="attraction",
        order_index=order_index,
        latitude=stop.get("latitude"),
        longitude=stop.get("longitude"),
        coordinate_status=str(stop.get("coordinate_status") or "unknown"),
        coordinate_source=str(stop.get("coordinate_source_name") or ""),
        coordinate_source_url=str(stop.get("coordinate_source_url") or ""),
        coordinate_source_date=str(stop.get("coordinate_source_date") or ""),
        coordinate_system=str(stop.get("coordinate_system") or "GCJ-02"),
        position_role=str(stop.get("position_role") or ""),
        position_note=str(stop.get("position_note") or ""),
        entrance_verified=stop.get("entrance_verified"),
        synthetic=bool(stop.get("synthetic", True)),
    )


def points_for_codes(codes, *, origin_code: str | None = None) -> list[MapPoint]:
    """工作台用：按本人计划顺序取点；起点单独标 kind。"""

    ordered = [str(code) for code in (codes or [])]
    wanted = ([str(origin_code)] if origin_code else []) + ordered
    places = {place.code: place for place in Place.objects.filter(code__in=wanted)}
    points: list[MapPoint] = []
    if origin_code and str(origin_code) in places:
        points.append(point_from_place(places[str(origin_code)], order_index=None))
    for index, code in enumerate(ordered):
        place = places.get(code)
        if place is None:
            points.append(
                _point(
                    code=code,
                    name=code,
                    kind="attraction",
                    order_index=index,
                    latitude=None,
                    longitude=None,
                    coordinate_status="unknown",
                    coordinate_source="",
                    synthetic=True,
                )
            )
            continue
        points.append(point_from_place(place, order_index=index))
    return points


def points_from_projection(projection: dict) -> list[MapPoint]:
    stops = list((projection or {}).get("stops") or [])
    return [point_from_stop(stop, order_index=index) for index, stop in enumerate(stops)]


def _traffic_note(points) -> str:
    real_points = [point for point in points if not point.synthetic]
    synthetic_points = [point for point in points if point.synthetic]
    if real_points and synthetic_points:
        return "当前顺序混有不同来源节点；请回到条件卡选择同一资料组后再查看。"
    if real_points:
        return (
            "当前真实资料路线使用本地静态 OSRM/OpenStreetMap 路段估计，不含实时交通；"
            "道路吸附参考点不代表停车或下客入口。"
        )
    if synthetic_points:
        return "当前使用合成示例资料，点位与路段均不代表真实景点或驾车时间。"
    return "先确认条件与路线顺序，再加载对应位置参考点。"


def build_map_payload(*, points, region: dict | None = None) -> dict:
    """把点整理成前端载荷：可定位点、不可定位原因和资料范围说明。"""

    points = list(points or [])
    region = dict(region or CHANGSHA_VIEW)
    region.setdefault("coordinate_system", "WGS84")
    locatable = [point.as_dict() for point in points if point.locatable]
    if region["coordinate_system"].upper() == "WGS84":
        region["display_center"] = map_coordinates(*region["center"])
    elif region["coordinate_system"].upper() == "GCJ-02":
        region["display_center"] = region["center"]
    for point in locatable:
        system = point["coordinate_system"].upper()
        longitude, latitude = point["longitude"], point["latitude"]
        if system == "WGS84":
            longitude, latitude = map_coordinates(longitude, latitude)
        elif system != "GCJ-02":
            continue
        point["display_longitude"] = longitude
        point["display_latitude"] = latitude
    unlocatable = [
        {"code": point.code, "name": point.name, "reason": point.reason}
        for point in points
        if not point.locatable
    ]
    return {
        "region": region,
        "points": locatable,
        "unlocatable": unlocatable,
        "route_display": "unavailable",
        "route_note": ROUTE_DISPLAY_NOTE,
        "dataset_note": _traffic_note(points),
        "notice": (
            "地图只用于在线显示；无可靠坐标或合成节点明确不可定位。"
            "景点标记使用本地转换的显示坐标；本应用不把地图数据写入数据库、快照或浏览器存储。"
        ),
    }
