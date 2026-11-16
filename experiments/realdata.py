"""真实资料准备辅助 + 本地 OSRM 有向交通适配（**不写主库**）。

职责边界（第 43 轮）：

- 读「新资料版本」文件（20 个真实景点 + 1 个**研究预设**起点），实际查询本地 OSRM，
  生成有向矩阵，并**编译**成与 `catalog` 导入逻辑同形的快照（dataset + nodes + transport）；
- 只写证据文件（JSON/CSV/Markdown），**不做任何数据库写入**；启用与否由后续验收决定；
- 不启用直线距离/固定速度补值：没有道路就保持 `unknown`；
- 不读取真实 API Key、不调用商业地图、不新增依赖（只用标准库）。

单位与取整口径：

- OSRM 返回的距离为米（float）、耗时为秒（float，含转向惩罚）；
- 内部整数秒 = `ceil(duration_s)`（**只向上取整，绝不低估行车时间**）；
- 展示用整数米 = `ceil(distance_m)`；原始 float 一并保留，便于复核。
"""

from __future__ import annotations

import csv
import json
import math
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable, Sequence

from catalog.rules import closure_reason, parse_closure_rules

#: 本地 OSRM 服务（Codex 部署；Windows 与 WSL 均可访问）
OSRM_DEFAULT_BASE = "http://127.0.0.1:5001"
OSRM_ENGINE_NOTE = "OSM / local OSRM v26.10.0"
OSRM_PROFILE = "driving"
OSRM_LICENSE_NOTE = "OpenStreetMap ODbL-1.0（署名：© OpenStreetMap contributors）"

#: 新资料版本（默认值；**编译时以输入文件的 version 为准**）
RESOURCE_VERSION = "REAL-DS-CS/2026-10-30.1"
RESOURCE_DATE = "2026-10-30"
#: 研究/行程适用日期：季节时窗按它解析，不假定「全年都是夏季」
DEFAULT_APPLICABLE_DATE = "2026-10-30"
#: 研究预设起点：与真实景点节点**分开**，不冒称官方行程起点
START_NODE_CODE = "CS-START-PRESET-01"
START_NODE_KIND = "origin_research_preset"

#: 位置来源类别（如实标注，不允许把镇中心/同名公交站当景点入口）
POSITION_SOURCES = (
    "osm_polygon_centroid",       # 本地 OSM 面对象几何中心（5 场馆）
    "osm_named_object",           # 本地 OSM 具名对象（节点/门）
    "wikidata_entity_position",   # Wikidata P625（CC0），实体位置而非入口
    "researcher_preset_reference",  # 研究者预设参考点（仅起点）
    "public_reference_coordinate",  # 有直接公开来源且明确标精度/角色的研究参考坐标
)

#: 不能作为景点位置的来源（写进说明，禁止使用）
FORBIDDEN_POSITION_SOURCES = (
    "同名公交站/首末站",
    "同名外地景点",
    "镇中心/村中心",
    "随机或人工估算点",
)


class OsrmError(Exception):
    """OSRM 适配错误基类。"""


class OsrmUnavailable(OsrmError):
    """服务不可用（连接失败/超时/非 200）——调用方必须按未知处理，不得补值。"""


class OsrmBadResponse(OsrmError):
    """服务返回了不可用的结构（缺字段/编码非 Ok）——按未知处理，不得补值。"""


def seconds_from_duration(duration_s: float | int) -> int:
    """耗时 → 内部整数秒：**只向上取整**，绝不低估行车时间。"""

    value = float(duration_s)
    if value < 0 or math.isnan(value):
        raise OsrmBadResponse(f"耗时非法：{duration_s!r}")
    return int(math.ceil(value - 1e-9))


def meters_int(distance_m: float | int) -> int:
    return int(math.ceil(float(distance_m) - 1e-9))


def haversine_m(a: Sequence[float], b: Sequence[float]) -> float:
    """两点球面距离（米）。用于**比对**不同来源的位置一致性，不用于补交通值。"""

    lon1, lat1 = float(a[0]), float(a[1])
    lon2, lat2 = float(b[0]), float(b[1])
    radius = 6371008.8
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = phi2 - phi1
    dlambda = math.radians(lon2 - lon1)
    h = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(h))


@dataclass
class OsrmClient:
    """本地 OSRM 客户端：只用标准库，一次查询一次请求，失败显式抛错。"""

    base_url: str = OSRM_DEFAULT_BASE
    timeout: float = 30.0
    opener: Callable[..., Any] | None = None
    calls: list[str] = field(default_factory=list)

    def _get(self, path: str, params: dict | None = None) -> dict:
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        url = f"{self.base_url.rstrip('/')}{path}{query}"
        self.calls.append(url)
        opener = self.opener or urllib.request.urlopen
        try:
            with opener(url, timeout=self.timeout) as response:
                status = getattr(response, "status", 200)
                body = response.read().decode("utf8")
        except urllib.error.HTTPError as exc:  # 4xx/5xx
            raise OsrmUnavailable(f"OSRM 返回 HTTP {exc.code}：{url}") from exc
        except urllib.error.URLError as exc:
            raise OsrmUnavailable(f"OSRM 不可达：{url}（{exc.reason}）") from exc
        except OSError as exc:
            raise OsrmUnavailable(f"OSRM 连接失败：{url}（{exc}）") from exc
        if status != 200:
            raise OsrmUnavailable(f"OSRM 返回 HTTP {status}：{url}")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise OsrmBadResponse(f"OSRM 响应不是 JSON：{exc}") from exc
        if not isinstance(payload, dict):
            raise OsrmBadResponse("OSRM 响应不是对象。")
        return payload

    # -- 查询 -------------------------------------------------------------- #
    def table(
        self,
        coordinates: Sequence[Sequence[float]],
        *,
        annotations: str = "duration,distance",
    ) -> dict:
        """Table 查询：`coordinates` 为 `[lon, lat]` 列表，返回 durations/distances 二维表。"""

        if len(coordinates) < 2:
            raise OsrmBadResponse("Table 至少需要两个点。")
        coords = ";".join(f"{float(lon):.6f},{float(lat):.6f}" for lon, lat in coordinates)
        payload = self._get(
            f"/table/v1/{OSRM_PROFILE}/{coords}", {"annotations": annotations}
        )
        if payload.get("code") != "Ok":
            raise OsrmBadResponse(f"Table 返回 code={payload.get('code')!r}")
        durations = payload.get("durations")
        distances = payload.get("distances")
        if not isinstance(durations, list) or len(durations) != len(coordinates):
            raise OsrmBadResponse("Table 的 durations 结构不可用。")
        if not isinstance(distances, list) or len(distances) != len(coordinates):
            raise OsrmBadResponse("Table 的 distances 结构不可用。")
        for row in durations:
            if not isinstance(row, list) or len(row) != len(coordinates):
                raise OsrmBadResponse("Table 的 durations 行长度不匹配。")
        return {"code": "Ok", "durations": durations, "distances": distances}

    def route(self, coordinates: Sequence[Sequence[float]], *, overview: str = "false") -> dict:
        coords = ";".join(f"{float(lon):.6f},{float(lat):.6f}" for lon, lat in coordinates)
        payload = self._get(
            f"/route/v1/{OSRM_PROFILE}/{coords}", {"overview": overview, "steps": "false"}
        )
        if payload.get("code") != "Ok":
            raise OsrmBadResponse(f"Route 返回 code={payload.get('code')!r}")
        routes = payload.get("routes")
        if not isinstance(routes, list) or not routes:
            raise OsrmBadResponse("Route 未返回路线。")
        return payload

    def nearest(self, coordinate: Sequence[float], *, number: int = 1) -> list[dict]:
        lon, lat = float(coordinate[0]), float(coordinate[1])
        payload = self._get(
            f"/nearest/v1/{OSRM_PROFILE}/{lon:.6f},{lat:.6f}", {"number": int(number)}
        )
        if payload.get("code") != "Ok":
            raise OsrmBadResponse(f"Nearest 返回 code={payload.get('code')!r}")
        waypoints = payload.get("waypoints")
        if not isinstance(waypoints, list) or not waypoints:
            raise OsrmBadResponse("Nearest 未返回吸附点。")
        return waypoints


# --------------------------------------------------------------------------- #
# 资料版本：读取 + 位置一致性比对
# --------------------------------------------------------------------------- #

def load_resources(path: Path) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf8"))
    if not isinstance(data, dict) or "nodes" not in data:
        raise ValueError("资料版本文件缺少 nodes。")
    codes = [str(node["code"]) for node in data["nodes"]]
    if len(codes) != len(set(codes)):
        raise ValueError("资料版本里存在重复节点 code。")
    return data


def attractions(resources: dict) -> list[dict]:
    return [n for n in resources["nodes"] if n.get("kind") != START_NODE_KIND]


def start_nodes(resources: dict) -> list[dict]:
    return [n for n in resources["nodes"] if n.get("kind") == START_NODE_KIND]


def position_ready(node: dict) -> bool:
    """该节点是否具备**可用于矩阵**的位置（有位置且有依据，且不是禁止来源）。"""

    position = node.get("position") or {}
    if position.get("status") != "known":
        return False
    if position.get("source_kind") not in POSITION_SOURCES:
        return False
    return position.get("lon") is not None and position.get("lat") is not None


def compare_positions(node: dict) -> list[dict]:
    """同一节点的多来源位置比对（例如本地 OSM 边界 vs Wikidata 实体位置）。

    只做**一致性记录**，不自动覆盖：本地 OSM 几何优先，差异如实保留。
    """

    rows: list[dict] = []
    primary = node.get("position") or {}
    for alt in node.get("alternative_positions") or []:
        if primary.get("status") != "known" or alt.get("lon") is None:
            continue
        distance = haversine_m(
            (primary["lon"], primary["lat"]), (alt["lon"], alt["lat"])
        )
        rows.append(
            {
                "code": node["code"],
                "primary_source": primary.get("source_kind"),
                "alternative_source": alt.get("source_kind"),
                "alternative_ref": alt.get("source_object"),
                "distance_m": round(distance, 1),
                "agree": distance <= 500.0,
                "note": alt.get("note", ""),
            }
        )
    return rows


# --------------------------------------------------------------------------- #
# 有向矩阵
# --------------------------------------------------------------------------- #

def road_anchors(
    nodes: Sequence[dict], *, client: OsrmClient, number: int = 1
) -> tuple[dict[str, dict], list[dict]]:
    """为每个可用位置取**驾车道路吸附点**（矩阵落点），并记录吸附偏差。

    吸附点不是官方停车/下客入口；偏差如实记录。
    """

    anchors: dict[str, dict] = {}
    failures: list[dict] = []
    for node in nodes:
        if not position_ready(node):
            continue
        position = node["position"]
        try:
            waypoints = client.nearest((position["lon"], position["lat"]), number=number)
        except OsrmError as exc:
            failures.append({"code": node["code"], "reason": str(exc)})
            continue
        waypoint = waypoints[0]
        location = waypoint.get("location")
        if not isinstance(location, list) or len(location) < 2:
            failures.append({"code": node["code"], "reason": "Nearest 未给出吸附坐标"})
            continue
        anchors[node["code"]] = {
            "lon": float(location[0]),
            "lat": float(location[1]),
            "snap_distance_m": round(
                float(waypoint.get("distance") or 0.0), 3
            ),
            "road_name": str(waypoint.get("name") or ""),
            "source_kind": "osrm_nearest_driving_road",
            "note": "驾车道路吸附点；不是官方停车/下客入口",
        }
    return anchors, failures


def build_matrix(
    nodes: Sequence[dict],
    anchors: dict[str, dict],
    *,
    client: OsrmClient,
    generated_on: str = RESOURCE_DATE,
    engine_note: str = OSRM_ENGINE_NOTE,
) -> dict:
    """按**已吸附的道路落点**取有向矩阵；`null`（无路）保持 unknown，不做任何补值。"""

    usable = [node for node in nodes if node["code"] in anchors]
    coordinates = [(anchors[node["code"]]["lon"], anchors[node["code"]]["lat"]) for node in usable]
    if len(usable) < 2:
        return {
            "generated_on": generated_on,
            "engine": engine_note,
            "nodes": [node["code"] for node in usable],
            "pairs": [],
            "unknown_pairs": [],
            "note": "可用道路落点少于 2 个，未生成矩阵。",
        }
    table = client.table(coordinates)
    durations, distances = table["durations"], table["distances"]

    pairs: list[dict] = []
    unknown: list[dict] = []
    for i, source in enumerate(usable):
        for j, target in enumerate(usable):
            if i == j:
                continue
            raw_seconds = durations[i][j]
            raw_meters = distances[i][j]
            entry = {
                "from": source["code"],
                "to": target["code"],
                "from_anchor": anchors[source["code"]],
                "to_anchor": anchors[target["code"]],
            }
            if raw_seconds is None or raw_meters is None:
                unknown.append({**entry, "reason": "OSRM 未给出该方向的道路结果（无路）"})
                continue
            pairs.append(
                {
                    **entry,
                    "distance_m_raw": round(float(raw_meters), 3),
                    "duration_s_raw": round(float(raw_seconds), 3),
                    "distance_m_int": meters_int(raw_meters),
                    "seconds_int": seconds_from_duration(raw_seconds),
                    "direction_kept": True,
                    "source": engine_note,
                    "source_date": generated_on,
                    "live_traffic": False,
                    "entrance_verified": False,
                }
            )
    return {
        "generated_on": generated_on,
        "engine": engine_note,
        "profile": OSRM_PROFILE,
        "license_note": OSRM_LICENSE_NOTE,
        "rounding_rule": "内部整数秒 = ceil(原始秒)，只向上取整、绝不低估；整数米 = ceil(原始米)。",
        "nodes": [node["code"] for node in usable],
        "pairs": pairs,
        "unknown_pairs": unknown,
        "note": "有向点对；正反方向分别记录，未做对称化；无路保持 unknown，无直线距离补值。",
    }


def write_matrix_files(matrix: dict, out_dir: Path) -> dict:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "有向交通矩阵.json"
    csv_path = out_dir / "有向交通.csv"
    json_path.write_text(json.dumps(matrix, ensure_ascii=False, indent=2), encoding="utf8")
    with csv_path.open("w", encoding="utf8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "from",
                "to",
                "distance_m_raw",
                "duration_s_raw",
                "distance_m_int",
                "seconds_int",
                "road_pair_known",
                "source",
                "source_date",
                "live_traffic",
                "entrance_verified",
            ]
        )
        for row in matrix["pairs"]:
            writer.writerow(
                [
                    row["from"],
                    row["to"],
                    row["distance_m_raw"],
                    row["duration_s_raw"],
                    row["distance_m_int"],
                    row["seconds_int"],
                    True,
                    row["source"],
                    row["source_date"],
                    False,
                    False,
                ]
            )
        for row in matrix["unknown_pairs"]:
            writer.writerow([row["from"], row["to"], "", "", "", "", False, matrix["engine"], "", False, False])
    return {"json": str(json_path), "csv": str(csv_path)}


# --------------------------------------------------------------------------- #
# 编译成可导入快照（与 catalog 导入逻辑同形；**不写库**）
# --------------------------------------------------------------------------- #

# --------------------------------------------------------------------------- #
# 时窗：按**适用日期**解析季节档；停止售票与停止入园分开
# --------------------------------------------------------------------------- #

TIME_RE = re.compile(r"(\d{1,2}):(\d{2})")
#: 显式日期区间，例如「7月1日—9月30日」
DATE_RANGE_RE = re.compile(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日?\s*[—\-~至]\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日?")
SEASON_WORDS = (
    ("夏季", "summer"),
    ("夏令时", "summer"),
    ("冬季", "winter"),
    ("冬令时", "winter"),
)
#: 截止时刻的**语义**关键词：售/售罄 ≠ 入园
SALE_KEYWORDS = ("停止售票", "停止售检", "停止售卖", "售票截止")
ENTRY_KEYWORDS = ("停止入园", "停止入馆", "停止入院", "停止进场", "停止入场", "停止检票", "禁止入园")


def _sod_from_match(match: re.Match) -> int:
    return int(match.group(1)) * 3600 + int(match.group(2)) * 60


def _split_parts(display: str) -> list[str]:
    parts = re.split(r"[；;／/|]", display or "")
    return [part.strip() for part in parts if part and part.strip()]


def _season_of(text: str) -> str:
    for word, key in SEASON_WORDS:
        if word in text:
            return key
    return ""


def parse_open_entries(display: str) -> list[dict]:
    """把展示文解析成**多条**开放时窗；斜杠/分号分隔的第二季不会被丢掉。"""

    entries: list[dict] = []
    for part in _split_parts(display):
        match = DATE_RANGE_RE.search(part)
        date_range = (
            (int(match.group(1)), int(match.group(2)), int(match.group(3)), int(match.group(4)))
            if match
            else None
        )
        cleaned = DATE_RANGE_RE.sub(" ", part)
        times = TIME_RE.findall(cleaned)
        if len(times) < 2:
            continue
        start = int(times[0][0]) * 3600 + int(times[0][1]) * 60
        end = int(times[1][0]) * 3600 + int(times[1][1]) * 60
        if end <= start:  # 跨零点（夜场）不当作开园时窗
            continue
        entries.append(
            {
                "season": _season_of(part),
                "open_start_sod": start,
                "open_end_sod": end,
                "date_range": date_range,
                "raw": part,
            }
        )
    return entries


def _date_range_value(match: re.Match | None) -> tuple[int, int, int, int] | None:
    if match is None:
        return None
    return tuple(int(match.group(i)) for i in range(1, 5))


_CUTOFF_KEYWORD_RE = "|".join(
    re.escape(item)
    for item in sorted((*SALE_KEYWORDS, *ENTRY_KEYWORDS), key=len, reverse=True)
)
_CUTOFF_KEYWORD_BEFORE_TIME_RE = re.compile(
    rf"(?P<keyword>{_CUTOFF_KEYWORD_RE})\s*(?:时间)?\s*(?:为|[:：])?\s*"
    r"(?P<h>\d{1,2}):(?P<m>\d{2})"
)
_CUTOFF_TIME_BEFORE_KEYWORD_RE = re.compile(
    rf"(?P<h>\d{{1,2}}):(?P<m>\d{{2}})\s*(?:起)?\s*(?P<keyword>{_CUTOFF_KEYWORD_RE})"
)


def parse_cutoffs(display: str) -> dict:
    """解析截止时刻；支持关键词在时刻前后，并保留无法判定的条目。"""

    result: dict = {"sales": [], "entries": [], "unresolved": []}
    for part in _split_parts(display):
        date_range = _date_range_value(DATE_RANGE_RE.search(part))
        season = _season_of(part)
        complement = any(word in part for word in ("其余时段", "其他时段", "其它时段", "其余日期"))
        found: dict[tuple[int, int], set[str]] = {}
        for pattern in (_CUTOFF_KEYWORD_BEFORE_TIME_RE, _CUTOFF_TIME_BEFORE_KEYWORD_RE):
            for match in pattern.finditer(part):
                keyword = match.group("keyword")
                category = "sales" if keyword in SALE_KEYWORDS else "entries"
                sod = int(match.group("h")) * 3600 + int(match.group("m")) * 60
                found.setdefault((match.start("h"), sod), set()).add(category)
        for (time_position, sod), categories in found.items():
            if len(categories) != 1:
                result["unresolved"].append(
                    {"display": part, "sod": sod, "reason": "同一时刻同时匹配停售与入园关键词"}
                )
                continue
            category = next(iter(categories))
            result[category].append(
                {
                    "sod": sod,
                    "season": season,
                    "date_range": date_range,
                    "complement": complement,
                    "display": part,
                }
            )
        found_positions = {position for position, _ in found}
        if any(word in part for word in ("停止", "截止", "入园", "入馆", "进场", "入场", "售票")):
            for time_match in TIME_RE.finditer(part):
                if time_match.start() not in found_positions:
                    result["unresolved"].append(
                        {"display": part, "reason": f"无法把 {time_match.group(0)} 唯一绑定到截止语义"}
                    )
                    break
    return result


def _pick_cutoff(
    items: list[dict], *, season: str, on_date: str, selected_entry: dict | None = None
) -> tuple[int | None, str, str]:
    """用同一适用日期选截止值；季节或日期不能对应时保持待确认。"""

    if not items:
        return None, "", "unknown"
    try:
        applicable = date.fromisoformat(str(on_date))
    except ValueError:
        return None, "；".join(dict.fromkeys(item["display"] for item in items)), "pending_source"
    matching = [
        item
        for item in items
        if item.get("date_range")
        and _date_in_range(applicable.month, applicable.day, item["date_range"])
    ]
    if matching:
        if len({item["sod"] for item in matching}) == 1:
            return matching[0]["sod"], matching[0]["display"], "known"
        return None, "；".join(dict.fromkeys(item["display"] for item in matching)), "pending_source"
    if selected_entry and selected_entry.get("date_range"):
        complements = [item for item in items if item.get("complement")]
        if len(complements) == 1:
            return complements[0]["sod"], complements[0]["display"], "known"
        if any(item.get("date_range") for item in items):
            return None, "；".join(dict.fromkeys(item["display"] for item in items)), "pending_source"
    if season:
        seasonal = [item for item in items if item.get("season") == season]
        if len(seasonal) == 1:
            return seasonal[0]["sod"], seasonal[0]["display"], "known"
        if len(seasonal) > 1 or any(item.get("season") or item.get("date_range") for item in items):
            return None, "；".join(dict.fromkeys(item["display"] for item in items)), "pending_source"
    if len(items) == 1 and not any(
        item.get("season") or item.get("date_range") or item.get("complement") for item in items
    ):
        return items[0]["sod"], items[0]["display"], "known"
    return None, "；".join(dict.fromkeys(item["display"] for item in items)), "pending_source"

def _date_in_range(month: int, day: int, date_range: tuple[int, int, int, int]) -> bool:
    start_m, start_d, end_m, end_d = date_range
    value = (month, day)
    if (start_m, start_d) <= (end_m, end_d):
        return (start_m, start_d) <= value <= (end_m, end_d)
    # 跨年区间，例如 11-01 → 04-30
    return value >= (start_m, start_d) or value <= (end_m, end_d)


def _unbounded_activity_scope(review_note: str) -> bool:
    return "活动期" in review_note and any(word in review_note for word in ("全年", "适用范围", "仅支持"))


def _cutoff_fields(cutoffs: dict, *, on_date: str, selected_entry: dict | None = None) -> dict:
    season = selected_entry.get("season", "") if selected_entry else ""
    sale, sale_display, sale_status = _pick_cutoff(
        cutoffs["sales"], season=season, on_date=on_date, selected_entry=selected_entry
    )
    entry, entry_display, entry_status = _pick_cutoff(
        cutoffs["entries"], season=season, on_date=on_date, selected_entry=selected_entry
    )
    if cutoffs.get("unresolved") and entry is None:
        entry_status = "pending_source"
        entry_display = entry_display or "；".join(
            dict.fromkeys(item["display"] for item in cutoffs["unresolved"])
        )
    return {
        "last_sale_sod": sale,
        "last_sale_display": sale_display,
        "last_sale_status": sale_status,
        "last_entry_sod": entry,
        "last_entry_display": entry_display,
        "last_entry_status": entry_status,
    }


def _resolve_weekday_window(window: dict, *, applicable: date, on_date: str, base: dict) -> dict | None:
    """Resolve a sourced weekly schedule or a date-bound weekday schedule.

    Legacy rules without a scope still require explicit ISO date bounds. A recurring
    scope is accepted only when the source is explicitly marked weekly_regular or
    daily_regular and the rule has no finite date bounds.
    """

    rules = window.get("weekday_windows")
    if rules is None:
        return None

    scope = str(window.get("schedule_scope") or "")
    recurring_scopes = {"weekly_regular", "daily_regular"}
    if scope and scope not in recurring_scopes:
        return {
            **base,
            "status": "pending_source",
            "windows": [],
            "season": "",
            "boundary_source": "unsupported_schedule_scope",
            "last_sale_sod": None,
            "last_sale_display": "",
            "last_sale_status": "pending_source",
            "last_entry_sod": None,
            "last_entry_display": str(window.get("last_entry_display") or ""),
            "last_entry_status": "pending_source",
            "note": f"未知时窗范围标记 {scope!r}；时窗与截止保持待确认",
        }

    boundary_source = {
        "weekly_regular": "structured_weekly_regular",
        "daily_regular": "structured_daily_regular",
    }.get(scope, "structured_weekday_date_range")

    def pending(note: str) -> dict:
        return {
            **base,
            "status": "pending_source",
            "windows": [],
            "season": "",
            "boundary_source": boundary_source,
            "last_sale_sod": None,
            "last_sale_display": "",
            "last_sale_status": "pending_source",
            "last_entry_sod": None,
            "last_entry_display": str(window.get("last_entry_display") or ""),
            "last_entry_status": "pending_source",
            "note": note,
        }

    if not isinstance(rules, list) or not rules:
        return pending("weekday schedule metadata is empty or invalid; no time window was guessed")

    matching: list[dict] = []
    in_date_range = False
    for rule in rules:
        if not isinstance(rule, dict):
            return pending("weekday schedule rule is not an object")
        if scope in recurring_scopes:
            if rule.get("start_date") is not None or rule.get("end_date") is not None:
                return pending("recurring weekly scope cannot carry a finite date range")
            in_date_range = True
        else:
            try:
                start_date = date.fromisoformat(str(rule.get("start_date") or ""))
                end_date = date.fromisoformat(str(rule.get("end_date") or ""))
            except ValueError:
                return pending("weekday schedule requires explicit ISO start_date/end_date, including year")
            if start_date > end_date:
                return pending("weekday schedule date range is reversed")
            if not start_date <= applicable <= end_date:
                continue
            in_date_range = True

        weekdays = rule.get("weekdays")
        if not isinstance(weekdays, list) or any(
            isinstance(day, bool) or not isinstance(day, int) or not 1 <= day <= 7
            for day in weekdays
        ):
            return pending("weekday schedule requires ISO weekday numbers 1..7")
        if scope == "daily_regular" and set(weekdays) != set(range(1, 8)):
            return pending("daily_regular requires an explicit rule for all ISO weekdays 1..7")
        if applicable.isoweekday() in weekdays:
            matching.append(rule)

    if len(matching) != 1:
        if not in_date_range:
            note = f"{on_date} is outside the sourced weekday schedule; annual opening hours remain unknown"
        elif scope in recurring_scopes and not matching:
            note = f"{on_date} is not an opening weekday in the sourced recurring schedule; closure rules decide the date"
        else:
            note = f"{on_date} did not select exactly one weekday schedule; window and cutoff remain pending"
        return pending(note)

    rule = matching[0]
    start = rule.get("open_start_sod")
    end = rule.get("open_end_sod")
    entry = rule.get("last_entry_sod")
    sale = rule.get("last_sale_sod")
    for value in (start, end, entry, sale):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 86400):
            return pending("weekday schedule contains an invalid second-of-day value")
    if start is None or end is None or start >= end:
        return pending("weekday schedule open interval is missing or invalid")
    if entry is not None and not start <= entry <= end:
        return pending("weekday schedule last-entry cutoff is outside its open interval")
    if sale is not None and not start <= sale <= end:
        return pending("weekday schedule last-sale cutoff is outside its open interval")
    entry_display = str(rule.get("last_entry_display") or "")
    sale_display = str(rule.get("last_sale_display") or "")
    label = str(rule.get("label") or rule.get("rule_label") or "")
    return {
        **base,
        "status": "known",
        "windows": [{"open_start_sod": start, "open_end_sod": end, "label": label}],
        "season": str(rule.get("season") or ""),
        "boundary_source": boundary_source,
        "last_sale_sod": sale,
        "last_sale_display": sale_display,
        "last_sale_status": "known" if sale is not None else "unknown",
        "last_entry_sod": entry,
        "last_entry_display": entry_display,
        "last_entry_status": "known" if entry is not None else ("pending_source" if entry_display else "unknown"),
        "note": f"按适用日期 {on_date} 与ISO星期 {applicable.isoweekday()} 命中唯一来源规则；范围={scope or 'date_bound'}",
    }


def resolve_window(node: dict, *, on_date: str = DEFAULT_APPLICABLE_DATE) -> dict:
    """按适用日期解析开放与截止；撤回或未绑定的值保持待确认。"""

    window = node.get("window") or {}
    display = window.get("display") or ""
    review_note = str(window.get("review_note") or "")
    input_status = str(window.get("status") or "unknown")
    entries = parse_open_entries(display)
    cutoffs = parse_cutoffs(window.get("last_entry_display") or "")
    base = {
        "applicable_date": on_date,
        "closed_days": window.get("days", ""),
        "cutoff_source_display": window.get("last_entry_display", ""),
    }
    try:
        applicable = date.fromisoformat(str(on_date))
    except ValueError:
        return {
            **base,
            "status": "pending_source",
            "windows": [],
            "season": "",
            "boundary_source": "",
            "last_sale_sod": None,
            "last_entry_sod": None,
            "last_sale_status": "pending_source",
            "last_entry_status": "pending_source",
            "note": f"适用日期格式无效：{on_date}；时窗与截止保持待确认",
        }
    structured_weekday = _resolve_weekday_window(
        window, applicable=applicable, on_date=str(on_date), base=base
    )
    if structured_weekday is not None:
        return structured_weekday
    if _unbounded_activity_scope(review_note):
        return {
            **base,
            "status": "pending_source",
            "windows": [],
            "season": "",
            "boundary_source": "review_scope_unbound",
            "last_sale_sod": None,
            "last_entry_sod": None,
            "last_sale_status": "pending_source",
            "last_entry_status": "pending_source",
            "note": "来源值只适用于活动期，活动年份/适用范围未绑定；不把活动时窗或截止推广为全年",
        }
    if not entries:
        return {
            **base,
            "status": "unknown",
            "windows": [],
            "season": "",
            "boundary_source": "",
            **_cutoff_fields(cutoffs, on_date=on_date),
            "note": "展示文解析不出开放时窗；保持未知（不补值）",
        }
    if len(entries) == 1:
        entry = entries[0]
        if entry["date_range"]:
            if not _date_in_range(applicable.month, applicable.day, entry["date_range"]):
                return {
                    **base,
                    "status": "unknown",
                    "windows": [],
                    "season": "",
                    "boundary_source": "explicit_in_source",
                    "last_sale_sod": None,
                    "last_entry_sod": None,
                    "last_sale_status": "pending_source",
                    "last_entry_status": "pending_source",
                    "note": f"适用日期 {on_date} 不在已声明的开放区间内；时窗与截止保持未知",
                }
            boundary = "explicit_in_source"
        elif entry["season"]:
            if input_status != "known":
                return {
                    **base,
                    "status": "pending_source",
                    "windows": [],
                    "season": entry["season"],
                    "boundary_source": "",
                    "last_sale_sod": None,
                    "last_entry_sod": None,
                    "last_sale_status": "pending_source",
                    "last_entry_status": "pending_source",
                    "note": "单一季节时窗没有适用日期边界；保持待确认",
                }
            boundary = "stored_known"
        elif input_status != "known":
            status = "pending_source" if review_note else "unknown"
            return {
                **base,
                "status": status,
                "windows": [],
                "season": "",
                "boundary_source": "",
                "last_sale_sod": None,
                "last_entry_sod": None,
                "last_sale_status": "pending_source" if review_note else "unknown",
                "last_entry_status": "pending_source" if review_note else "unknown",
                "note": review_note or "输入资料未确认该单档时窗；不从展示文重新认定为全年有效",
            }
        else:
            boundary = "single_window"
        return {
            **base,
            "status": "known",
            "windows": [
                {
                    "open_start_sod": entry["open_start_sod"],
                    "open_end_sod": entry["open_end_sod"],
                    "label": entry.get("season", ""),
                }
            ],
            "season": entry["season"],
            "boundary_source": boundary,
            **_cutoff_fields(cutoffs, on_date=on_date, selected_entry=entry),
            "note": "按输入确认状态与适用日期解析开放时窗",
        }
    if all(entry["date_range"] for entry in entries):
        chosen = [
            entry
            for entry in entries
            if _date_in_range(applicable.month, applicable.day, entry["date_range"])
        ]
        if len(chosen) != 1:
            return {
                **base,
                "status": "unknown" if not chosen else "pending_source",
                "windows": [],
                "season": "",
                "boundary_source": "explicit_in_source",
                "last_sale_sod": None,
                "last_entry_sod": None,
                "last_sale_status": "pending_source",
                "last_entry_status": "pending_source",
                "note": f"适用日期 {on_date} 未唯一命中来源中的开放区间；时窗与截止保持待确认",
            }
        entry = chosen[0]
        return {
            **base,
            "status": "known",
            "windows": [
                {
                    "open_start_sod": entry["open_start_sod"],
                    "open_end_sod": entry["open_end_sod"],
                    "label": entry.get("season", ""),
                }
            ],
            "season": entry["season"],
            "boundary_source": "explicit_in_source",
            **_cutoff_fields(cutoffs, on_date=on_date, selected_entry=entry),
            "note": f"来源写明日期区间，按适用日期 {on_date} 选档",
        }
    return {
        **base,
        "status": "pending_source",
        "windows": [],
        "season": "",
        "boundary_source": "",
        "last_sale_sod": None,
        "last_entry_sod": None,
        "last_sale_status": "pending_source",
        "last_entry_status": "pending_source",
        "raw_seasons": entries,
        "note": "存在多档季节时窗但适用边界未由来源明确；开放与入园截止均保持待确认",
    }


WEEKDAY_NUMBER = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 7, "天": 7}


def closure_rules_from_text(display: str, *, closed_dates: Sequence[str] = ()) -> dict:
    """把来源明确的每周闭馆文转成 catalog.rules 的结构。"""

    text = str(display or "")
    closed_weekdays: set[int] = set()
    pattern = re.compile(
        r"(?:每周)?周([一二三四五六日天])(?:\s*至\s*周([一二三四五六日天]))?"
        r"\s*(?:例行)?(?:闭馆|闭园|停开|休馆|休园|不开放)"
    )
    for match in pattern.finditer(text):
        start = WEEKDAY_NUMBER[match.group(1)]
        end = WEEKDAY_NUMBER.get(match.group(2), start)
        if start <= end:
            closed_weekdays.update(range(start, end + 1))
        else:
            closed_weekdays.update((*range(start, 8), *range(1, end + 1)))
    return parse_closure_rules(
        {"weekday_closed": sorted(closed_weekdays), "closed_dates": list(closed_dates), "note": text}
    )

# --------------------------------------------------------------------------- #
# 桥接：编译快照 → catalog 导入形状 / 统一核算输入
# --------------------------------------------------------------------------- #

#: catalog 编译导入所需字段；逐条溯源证据保留在 provenance。
CATALOG_VERSION_KEYS = (
    "ticket_price_status",
    "ticket_price_cents",
    "ticket_value_kind",
    "ticket_type_scope",
    "ticket_scope_status",
    "ticket_review_note",
    "visit_duration_status",
    "visit_duration_seconds",
    "visit_duration_note",
    "open_window_status",
    "open_windows",
    "closed_days",
    "closure_rules",
    "last_entry_status",
    "last_entry_sod",
    "last_entry_display",
    "last_cutoff_source_display",
    "last_sale_status",
    "last_sale_sod",
    "last_sale_display",
    "requires_reservation",
    "requires_reservation_status",
    "reservation_note",
    "reservation_review_note",
    "rest_allowed",
    "rest_allowed_status",
    "rest_allowed_note",
    "source_name",
    "source_note",
    "source_date",
    "duration_source_kind",
    "unit_note",
)


def catalog_records(snapshot: dict) -> dict:
    """构造 import_real_catalog 命令能直接消费的完整候选记录。"""

    places = []
    for node in snapshot["nodes"]:
        version = {key: node.get(key) for key in CATALOG_VERSION_KEYS}
        version["open_windows"] = [
            [int(item["open_start_sod"]), int(item["open_end_sod"])]
            for item in (node.get("open_windows") or [])
        ]
        version["closure_rules"] = dict(node.get("closure_rules") or {})
        places.append(
            {
                "code": node["code"],
                "name": node["name"],
                "notes": node.get("notes", ""),
                "kind": "origin" if node["kind"] == START_NODE_KIND else "attraction",
                "enabled": False,
                "verification_status": "research_candidate",
                "planning_allowed": False,
                "tags": list(node.get("tags") or []),
                "tags_status": node.get("tags_status", "unknown"),
                "version": version,
                "provenance": {
                    "input_version": snapshot.get("input_version", snapshot["dataset"]["key"]),
                    "ticket_source_url": node.get("ticket_source_url", ""),
                    "ticket_source_category": node.get("ticket_source_category", ""),
                    "window_source_url": node.get("window_source_url", ""),
                    "window_source_category": node.get("window_source_category", ""),
                    "window_boundary_source": node.get("window_boundary_source", ""),
                    "window_applicable_date": node.get("window_applicable_date", ""),
                    "window_review_note": node.get("window_review_note", ""),
                    "window_resolution_input": dict(node.get("window_resolution_input") or {}),
                    "position": node.get("position"),
                    "road_anchor": node.get("road_anchor"),
                    "self_drive_eligibility": dict(node.get("self_drive_eligibility") or {"status": "eligible"}),
                    "duplicate_identity": dict(node.get("duplicate_identity") or {}),
                    "conflicts": list(node.get("conflicts") or []),
                    "unknown_fields": list(node.get("unknown_fields") or []),
                    "research_confidence": node.get("research_confidence", ""),
                    "tag_classification": dict(node.get("tag_classification") or {}),
                },
            }
        )
    legs = [
        {
            "from_node_id": row["from_node_id"],
            "to_node_id": row["to_node_id"],
            "duration_seconds": int(row["duration_seconds"]),
            "distance_m": int(row["distance_m"]),
            "source_name": row["source_name"],
            "source_note": row["source_note"],
            "source_date": row["source_date"],
        }
        for row in snapshot["transport"]
    ]
    return {
        "dataset": dict(snapshot["dataset"]),
        "places": places,
        "legs": legs,
        "input_version": snapshot.get("input_version", snapshot["dataset"]["key"]),
    }

def search_input_from_snapshot(
    snapshot: dict,
    *,
    codes: Sequence[str] | None = None,
    date: str | None = None,
    depart_sod: int = 35100,
    deadline_sod: int = 64800,
    budget_cents: int = 10000,
    must_visit: Sequence[str] = (),
    interest_tags: Sequence[str] = (),
    origin_id: str | None = None,
    rest_ids: Sequence[str] = (),
    rest_intervals: Sequence[dict] = (),
    confirmed_reservation_ids: Sequence[str] = (),
    node_upper_bounds: dict | None = None,
) -> dict:
    """编译快照为现有 SearchInput；完整候选/必去和未支持状态都显式保留。"""

    by_code = {str(node["code"]): node for node in snapshot["nodes"]}
    chosen = [str(code) for code in (codes or [])] or [node["code"] for node in snapshot["nodes"]]
    origin_code = str(origin_id or START_NODE_CODE)
    if origin_code in by_code and origin_code not in chosen:
        chosen.append(origin_code)
    requested_must = [str(code) for code in must_visit]
    chosen_attractions = [
        code for code in chosen
        if code in by_code and by_code[code].get("kind") != START_NODE_KIND
    ]
    excluded: list[dict] = []
    adapter_conflicts: list[dict] = []
    adapter_notes: list[dict] = []
    node_blocks: list[tuple[str, dict]] = []

    for code in chosen:
        if code not in by_code:
            excluded.append({"code": code, "reason": "快照中没有该节点"})
            adapter_conflicts.append(
                {"code": "CANDIDATE_UNKNOWN", "node_id": code, "message": f"候选 {code} 不在资料快照中"}
            )
    for code in requested_must:
        node = by_code.get(code)
        if node is None:
            adapter_conflicts.append(
                {"code": "MUST_VISIT_UNKNOWN", "node_id": code, "message": f"必去景点 {code} 不在资料快照中"}
            )
        elif node.get("kind") == START_NODE_KIND:
            adapter_conflicts.append(
                {"code": "MUST_VISIT_NOT_ATTRACTION", "node_id": code, "message": f"必去项 {code} 不是景点"}
            )
        elif code not in chosen_attractions:
            chosen_attractions.append(code)
            chosen.append(code)

    # Evaluate interest completeness after required nodes have joined the effective candidate set.
    known_tag_codes = [
        code for code in chosen_attractions
        if by_code[code].get("tags_status", "unknown") == "known"
    ]
    if interest_tags and chosen_attractions and not known_tag_codes:
        adapter_conflicts.append(
            {
                "code": "INTEREST_TAGS_UNAVAILABLE",
                "status": "unknown",
                "node_ids": list(chosen_attractions),
                "message": "本次候选均缺少已知兴趣标签，无法核算用户兴趣匹配分",
            }
        )
    if origin_code not in by_code or by_code[origin_code].get("kind") != START_NODE_KIND:
        adapter_conflicts.append(
            {"code": "ORIGIN_UNAVAILABLE", "node_id": origin_code, "message": "指定起点不在快照中或不是起点"}
        )
        origin_code = ""

    confirmed: list[str] = []
    for code in dict.fromkeys(str(item) for item in confirmed_reservation_ids):
        if code not in chosen_attractions:
            adapter_conflicts.append(
                {"code": "RESERVATION_CONFIRMATION_OUT_OF_SCOPE", "node_id": code, "message": "预约确认必须指向本次候选中的景点"}
            )
            continue
        confirmed.append(code)
    confirmed_set = set(confirmed)

    requested_rest_ids = list(dict.fromkeys(str(item) for item in rest_ids))
    valid_rest_ids: set[str] = set()
    if requested_rest_ids:
        for code in requested_rest_ids:
            node = by_code.get(code)
            if node is None or (code not in chosen_attractions and code != origin_code):
                adapter_conflicts.append(
                    {"code": "REST_ID_OUT_OF_SCOPE", "node_id": code, "message": "休息地点必须是本次候选或预设起点"}
                )
                continue
            if node.get("rest_allowed_status") == "unknown" or node.get("rest_allowed") is None:
                adapter_conflicts.append(
                    {"code": "REST_PERMISSION_UNKNOWN", "node_id": code, "status": "unknown", "message": "休息许可未知，不能把用户选择当成场馆许可"}
                )
            elif node.get("rest_allowed") is not True:
                adapter_conflicts.append(
                    {"code": "REST_PERMISSION_DENIED", "node_id": code, "message": "资料不允许在该节点安排休息"}
                )
            else:
                valid_rest_ids.add(code)
        adapter_notes.append(
            {"code": "REST_IDS_APPLIED", "rest_ids": sorted(valid_rest_ids), "meaning": "仅将明确允许的所选节点设为休息地点"}
        )

    bounds = dict(node_upper_bounds or {})
    applied_bounds: dict[str, int] = {}
    zero_bound_ids: set[str] = set()
    for raw_code, bound in bounds.items():
        code = str(raw_code)
        if code not in chosen_attractions:
            adapter_conflicts.append(
                {"code": "NODE_UPPER_BOUND_OUT_OF_SCOPE", "node_id": code, "requested": bound, "message": "节点上限必须指向本次候选"}
            )
        elif isinstance(bound, bool) or not isinstance(bound, int) or bound < 0:
            adapter_conflicts.append(
                {"code": "NODE_UPPER_BOUND_INVALID", "node_id": code, "requested": bound, "message": "节点上限必须是非负整数"}
            )
        else:
            applied_bounds[code] = min(bound, 1)
            if bound == 0:
                zero_bound_ids.add(code)
    if bounds:
        adapter_notes.append(
            {
                "code": "NODE_UPPER_BOUNDS_APPLIED",
                "requested": {str(key): value for key, value in bounds.items()},
                "effective": applied_bounds,
                "meaning": "路线基因每个景点最多出现一次；上限 0 从可搜索集合排除该景点",
            }
        )

    trip_date = str(date or snapshot["dataset"].get("applicable_date") or RESOURCE_DATE)
    compiled_date = str(snapshot["dataset"].get("applicable_date") or "")
    if date is not None and str(date).strip() and compiled_date and trip_date != compiled_date:
        adapter_conflicts.append(
            {
                "code": "APPLICABLE_DATE_MISMATCH",
                "status": "blocked",
                "compiled_date": compiled_date,
                "requested_date": trip_date,
                "message": (
                    f"资料时窗按 {compiled_date} 编译，但本次请求日期为 {trip_date}；"
                    "需按请求日期重新编译，不能复用旧时窗或入园截止"
                ),
            }
        )
    usable: list[str] = []
    for code in chosen_attractions:
        node = by_code[code]
        reasons = []
        position = node.get("position") or {}
        if position.get("status") != "known":
            reasons.append("缺可回查位置")
        if not node.get("road_anchor"):
            reasons.append("缺道路落点")
        drive_eligibility = node.get("self_drive_eligibility") or {}
        if drive_eligibility.get("status") == "excluded":
            reason = str(drive_eligibility.get("reason") or "该节点未纳入当前自驾范围")
            reasons.append("自驾准入未被当前单模式覆盖")
            node_blocks.append((code, {"code": "SELF_DRIVE_ACCESS_UNSUPPORTED", "node_id": code, "status": "blocked", "message": reason}))
        ticket_status = node.get("ticket_price_status", "unknown")
        if ticket_status not in ("known", "not_applicable"):
            reasons.append("票价未知")
        elif ticket_status == "known" and node.get("ticket_price_cents") is None:
            reasons.append("票价状态与金额不一致")
        window_status = node.get("open_window_status", "unknown")
        if window_status not in ("known", "not_applicable") or (
            window_status == "known" and not node.get("open_windows")
        ):
            reasons.append(f"时窗未定（{window_status}）")
        duration_status = node.get("visit_duration_status", "unknown")
        if duration_status not in ("known", "researcher_model_parameter") or node.get("visit_duration_seconds") is None:
            reasons.append("缺已知建议游览时长")
        if code in zero_bound_ids:
            reasons.append("用户节点上限为 0")

        try:
            closed_reason = closure_reason(
                closure_rules=node.get("closure_rules") or {},
                place_name=str(node.get("name") or code),
                trip_date=trip_date,
            )
        except ValueError as exc:
            closed_reason = f"闭馆规则无效：{exc}"
        if closed_reason:
            reasons.append(closed_reason)
            node_blocks.append(
                (code, {"code": "CLOSED_ON_DATE", "node_id": code, "date": trip_date, "message": closed_reason})
            )
        if node.get("last_entry_status") == "pending_source":
            reasons.append("入园截止待确认")
            node_blocks.append(
                (
                    code,
                    {
                        "code": "ENTRY_CUTOFF_PENDING",
                        "node_id": code,
                        "status": "pending_source",
                        "message": str(node.get("last_entry_display") or "入园截止语义/适用日期未定"),
                    },
                )
            )
        if node.get("requires_reservation_status") == "unknown" and code not in confirmed_set:
            node_blocks.append(
                (
                    code,
                    {
                        "code": "RESERVATION_REQUIREMENT_UNKNOWN",
                        "node_id": code,
                        "status": "unknown",
                        "message": "预约要求未知；需要用户明确确认预约情况",
                    },
                )
            )
        if interest_tags and known_tag_codes and node.get("tags_status", "unknown") != "known":
            node_blocks.append(
                (
                    code,
                    {
                        "code": "INTEREST_TAGS_UNKNOWN",
                        "node_id": code,
                        "status": node.get("tags_status", "unknown"),
                        "message": "该景点缺少可核对兴趣标签，不能把未知匹配解释为 0 分",
                    },
                )
            )
        if reasons:
            excluded.append({"code": code, "reason": "；".join(reasons)})
        else:
            usable.append(code)

    usable_set = set(usable)
    for code in requested_must:
        if code in by_code and by_code[code].get("kind") != START_NODE_KIND and code not in usable_set:
            reason = next((item["reason"] for item in excluded if item["code"] == code), "节点不可搜索")
            adapter_conflicts.append(
                {
                    "code": "MUST_VISIT_UNAVAILABLE",
                    "node_id": code,
                    "status": "blocked",
                    "message": f"必去景点 {code} 当前不可用：{reason}",
                }
            )

    node_codes = [code for code in dict.fromkeys(chosen) if code in by_code]
    if origin_code and origin_code not in node_codes:
        node_codes.append(origin_code)
    nodes_out = []
    for code in node_codes:
        node = by_code[code]
        is_origin = node["kind"] == START_NODE_KIND
        rest_allowed = node.get("rest_allowed") is True
        if requested_rest_ids:
            rest_allowed = code in valid_rest_ids
        raw_duration_status = node.get("visit_duration_status", "unknown")
        duration_status = (
            "not_applicable" if is_origin else
            ("known" if raw_duration_status == "researcher_model_parameter" else raw_duration_status)
        )
        nodes_out.append(
            {
                "node_id": code,
                "name": node["name"],
                "kind": "origin" if is_origin else "attraction",
                "enabled": True,
                "tags": list(node.get("tags") or []),
                "ticket": {
                    "status": "not_applicable" if is_origin else node.get("ticket_price_status", "unknown"),
                    "cents": None if is_origin else node.get("ticket_price_cents"),
                },
                "visit_duration": {
                    "status": duration_status,
                    "seconds": None if is_origin else node.get("visit_duration_seconds"),
                },
                "open_windows": [
                    {
                        "start_sod": int(item["open_start_sod"]),
                        "end_sod": int(item["open_end_sod"]),
                        "label": item.get("label", ""),
                    }
                    for item in (node.get("open_windows") or [])
                ],
                "open_windows_status": "not_applicable" if is_origin else node.get("open_window_status", "unknown"),
                # NodeSnapshot 使用 bool；未知预约状态由上面的结构化 node_block 保留。
                "requires_reservation": node.get("requires_reservation") is True,
                "rest_allowed": rest_allowed,
                "last_entry_sod": node.get("last_entry_sod"),
                "entry_window": None,
            }
        )
    node_set = {node["node_id"] for node in nodes_out}
    legs = [
        {
            "from_node_id": row["from_node_id"],
            "to_node_id": row["to_node_id"],
            "seconds": int(row["duration_seconds"]),
        }
        for row in snapshot["transport"]
        if row["from_node_id"] in node_set and row["to_node_id"] in node_set
    ]
    candidate_ids = [code for code in dict.fromkeys(chosen_attractions) if code in by_code]
    return {
        "mode": "initial",
        "date": trip_date,
        "origin_id": origin_code,
        "depart_sod": int(depart_sod),
        "deadline_sod": int(deadline_sod),
        "budget_cents": int(budget_cents),
        "interest_tags": list(interest_tags),
        "reservation_ids": confirmed,
        "rest_intervals": list(rest_intervals),
        "nodes": nodes_out,
        "legs": legs,
        "searchable_ids": usable,
        "candidate_ids": candidate_ids,
        "must_visit_ids": requested_must,
        "adapter_conflicts": adapter_conflicts,
        "node_blocks": node_blocks,
        "seed_routes": [],
        "seed_sources": [],
        "fixed_order": [],
        "execution": None,
        "snapshot_key": "",
        "dataset_note": snapshot["dataset"]["key"],
        "request_id": f"realdata-{snapshot['dataset']['key']}",
        "excluded": excluded,
        "adapter_notes": adapter_notes,
        "applied_node_upper_bounds": applied_bounds,
        "applied_rest_ids": sorted(valid_rest_ids),
    }

def compile_snapshot(
    resources: dict,
    matrix: dict,
    *,
    on_date: str = DEFAULT_APPLICABLE_DATE,
) -> dict:
    """把资料版本 + 矩阵编译成导入用快照：dataset / nodes / transport。

    - `dataset.key` **取自输入资料版本**（不再硬编码常量），保证输入/报告/编译产物/入库版本一致；
    - 时窗按 `on_date`（研究/行程适用日期）解析季节档；季节边界无来源时保持待确认；
    - 停止售票与停止入园分字段保存，不互相替代。
    """

    nodes_out: list[dict] = []
    missing: list[dict] = []
    for node in resources["nodes"]:
        ticket = node.get("ticket") or {}
        window = node.get("window") or {}
        position = node.get("position") or {}
        visit = node.get("suggested_visit") or {}
        reservation = node.get("reservation") or {}
        resolved = resolve_window(node, on_date=on_date)
        stored_status = window.get("status", "unknown")
        if (
            stored_status == "known"
            and (window.get("windows") or [])
            and not window.get("weekday_windows")
            and not window.get("applicable_date_ranges")
        ):
            # 资料里已有机器可用的单档时窗：直接用它（不因重新解析而丢失）
            windows = [
                {
                    "open_start_sod": int(item["open_start_sod"]),
                    "open_end_sod": int(item["open_end_sod"]),
                    "label": item.get("label", ""),
                }
                for item in window["windows"]
            ]
            window_status = "known"
            boundary_source = "stored_known"
            note = window.get("note", "")
            last_sale = resolved.get("last_sale_sod")
            last_entry = window.get("last_entry_sod") if window.get("last_entry_sod") is not None else resolved.get("last_entry_sod")
        else:
            windows = resolved["windows"]
            window_status = resolved["status"]
            boundary_source = resolved.get("boundary_source", "")
            note = resolved.get("note", "")
            last_sale = resolved.get("last_sale_sod")
            last_entry = resolved.get("last_entry_sod")
        if window_status == "known" and not windows:
            window_status = "unknown"  # 状态声称已知但无窗口 → 降级，绝不猜
            note = note or "状态声称已知但解析不出时窗，降级为未知"
        ticket_status = ticket.get("status", "unknown")
        if ticket_status == "known_reference":
            # The source kind stays separate; the catalog contract only needs to know
            # whether an amount is present and usable.
            ticket_status = "known" if ticket.get("adult_cents") is not None else "unknown"
        payload = {
            "code": node["code"],
            "name": node["name"],
            "alias": list(node.get("alias") or []),
            "kind": node.get("kind", "attraction"),
            "notes": str(node.get("summary", ""))[:200],
            "enabled": False,  # 本轮**不启用**；启用由后续验收决定
            "ticket_price_status": ticket_status,
            "ticket_price_cents": ticket.get("adult_cents"),
            "ticket_value_kind": ticket.get("value_kind", ""),
            "ticket_type_scope": ticket.get("ticket_type_scope", ""),
            "ticket_scope_status": ticket.get("scope_status", ""),
            "ticket_review_note": ticket.get("review_note", ""),
            "tags": list(node.get("tags") or []),
            "tags_status": node.get("tags_status", "known" if "tags" in node else "unknown"),
            "tag_classification": dict(node.get("tag_classification") or {}),
            "unit_note": "金额整数分；时长整数秒；时刻当日整数秒；区间半开 [start, end)",
            "visit_duration_status": ("not_applicable" if node.get("kind") == START_NODE_KIND else visit.get("status", "unknown")),
            "visit_duration_seconds": (None if node.get("kind") == START_NODE_KIND else visit.get("seconds")),
            "visit_duration_note": visit.get("note", ""),
            "duration_source_kind": (
                "engineering_parameter" if visit.get("status") == "researcher_model_parameter" else
                ("official_measured" if visit.get("status") == "official_measured" else "unknown")
            ),
            "open_window_status": window_status,
            "open_windows": windows,
            "open_window": (
                {"open_start_sod": windows[0]["open_start_sod"], "open_end_sod": windows[0]["open_end_sod"]}
                if len(windows) == 1
                else None
            ),
            "open_window_display": window.get("display", ""),
            "window_note": note,
            "window_review_note": window.get("review_note", ""),
            "window_resolution_input": dict(window),
            "window_boundary_source": boundary_source,
            "window_season": resolved.get("season", ""),
            "window_applicable_date": on_date,
            "open_window_pending_reason": (
                note if window_status == "pending_source" else ""
            ),
            "closed_days": window.get("days", ""),
            "closure_rules": closure_rules_from_text(
                window.get("days", ""), closed_dates=window.get("closed_dates") or []
            ),
            "last_entry_status": (
                "not_applicable" if node.get("kind") == START_NODE_KIND else
                ("known" if last_entry is not None else resolved.get("last_entry_status", "unknown"))
            ),
            "last_entry_display": resolved.get("last_entry_display", ""),
            "last_entry_sod": last_entry,
            "last_cutoff_source_display": window.get("last_entry_display", ""),
            "last_sale_sod": last_sale,
            "last_sale_status": resolved.get("last_sale_status", "known" if last_sale is not None else "unknown"),
            "last_sale_display": resolved.get("last_sale_display", ""),
            "requires_reservation": reservation.get("required"),
            "requires_reservation_status": (
                "not_applicable" if node.get("kind") == START_NODE_KIND else
                ("unknown" if reservation.get("required") is None else "known")
            ),
            "reservation_note": reservation.get("note", ""),
            "reservation_review_note": reservation.get("review_note", ""),
            "rest_allowed": node.get("rest_allowed"),
            "rest_allowed_status": "unknown" if node.get("rest_allowed") is None else "known",
            "rest_allowed_note": node.get("rest_allowed_note", ""),
            "source_name": node.get("source_name", ""),
            "source_note": node.get("source_note", ""),
            "source_date": node.get("source_date", RESOURCE_DATE),
            "ticket_source_url": ticket.get("source_url", ""),
            "ticket_source_category": ticket.get("source_category", ""),
            "window_source_url": window.get("source_url", ""),
            "window_source_category": window.get("source_category", ""),
            "conflicts": list(node.get("conflicts") or []),
            "unknown_fields": list(node.get("unknown_fields") or []),
            "research_confidence": node.get("research_confidence", ""),
            "position": position,
            "road_anchor": node.get("road_anchor"),
            "self_drive_eligibility": dict(node.get("self_drive_eligibility") or {"status": "eligible"}),
            "duplicate_identity": dict(node.get("duplicate_identity") or {}),
        }
        nodes_out.append(payload)
        if not position_ready(node):
            missing.append(
                {
                    "code": node["code"],
                    "name": node["name"],
                    "reason": position.get("unknown_reason") or "缺可回查的位置来源",
                }
            )

    transport = [
        {
            "from_node_id": row["from"],
            "to_node_id": row["to"],
            "duration_seconds": row["seconds_int"],
            "distance_m": row["distance_m_int"],
            "source_name": OSRM_ENGINE_NOTE,
            "source_note": (
                "本地 OSRM 静态道路估计（OSM ODbL）；无实时路况；"
                f"整数秒=ceil(原始秒)；吸附偏差见各节点 road_anchor"
            ),
            "source_date": row["source_date"],
        }
        for row in matrix["pairs"]
    ]
    return {
        "dataset": {
            # 取自**输入资料版本**：输入/报告/编译产物/入库版本必须一致
            "key": str(resources.get("version") or RESOURCE_VERSION),
            "title": "长沙真实景点候选资料版本（2026-10-30）",
            "scope": (
                f"{len([n for n in resources['nodes'] if n.get('kind') != START_NODE_KIND])} 个真实景点"
                f" + {len([n for n in resources['nodes'] if n.get('kind') == START_NODE_KIND])} 个研究预设起点；"
                "含来源化位置与本地 OSRM 有向静态交通估计。"
            ),
            "license_reference": OSRM_LICENSE_NOTE + "；票务/时窗为公开页面参考值，逐条标来源与日期。",
            "is_synthetic": False,
            "planning_ready": False,  # 整包未启用
            "applicable_date": on_date,
            "source_file": str(resources.get("source_file", "")),
            "source_date": str(resources.get("generated_on") or RESOURCE_DATE),
        },
        "input_version": str(resources.get("version") or RESOURCE_VERSION),
        "nodes": nodes_out,
        "transport": transport,
        "missing_positions": missing,
    }


def dry_run(
    *,
    resources_path: Path,
    out_dir: Path,
    client: OsrmClient | None = None,
    generated_on: str = RESOURCE_DATE,
    applicable_date: str = DEFAULT_APPLICABLE_DATE,
) -> dict:
    """实际读文件、实际查本地 OSRM、编译快照；**只写证据目录，不写数据库**。"""

    client = client or OsrmClient()
    resources = load_resources(Path(resources_path))
    nodes = list(resources["nodes"])
    ready = [node for node in nodes if position_ready(node)]
    anchors, anchor_failures = road_anchors(ready, client=client)
    for node in nodes:
        if node["code"] in anchors:
            node["road_anchor"] = anchors[node["code"]]
    matrix = build_matrix(ready, anchors, client=client, generated_on=generated_on)
    snapshot = compile_snapshot(resources, matrix, on_date=applicable_date)
    comparisons = [row for node in nodes for row in compare_positions(node)]
    files = write_matrix_files(matrix, Path(out_dir))
    (Path(out_dir) / "编译快照.json").write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf8"
    )
    return {
        "resources": str(resources_path),
        "version": resources.get("version", RESOURCE_VERSION),
        "nodes_total": len(nodes),
        "nodes_with_position": len(ready),
        "nodes_missing_position": len(nodes) - len(ready),
        "anchor_failures": anchor_failures,
        "pairs": len(matrix["pairs"]),
        "unknown_pairs": len(matrix["unknown_pairs"]),
        "expected_pairs": len(ready) * (len(ready) - 1),
        "position_comparisons": comparisons,
        "snapshot": snapshot,
        "matrix": matrix,
        "files": files,
    }


def render_report(result: dict, *, title: str = "真实资料与路网准备（dry-run）") -> str:
    lines = [
        f"# {title}",
        "",
        f"- 资料版本：`{result['version']}`（文件 `{result['resources']}`）",
        f"- 节点：{result['nodes_total']} 个（有可用位置 {result['nodes_with_position']}、"
        f"缺位置 {result['nodes_missing_position']}）",
        f"- 有向点对：{result['pairs']} 个（应有 {result['expected_pairs']} 个；"
        f"无路 unknown {result['unknown_pairs']} 个）",
        "- 本 dry-run **未写数据库**：只产出矩阵、编译快照与报告。",
        "",
        "## 一、缺位置的条目（不补值）",
        "",
    ]
    for row in result["snapshot"]["missing_positions"]:
        lines.append(f"- `{row['code']}` {row['name']}：{row['reason']}")
    lines += ["", "## 二、多来源位置比对（不自动覆盖）", ""]
    if result["position_comparisons"]:
        lines.append("| 节点 | 主来源 | 备选来源 | 距离(m) | 一致 | 说明 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for row in result["position_comparisons"]:
            lines.append(
                f"| {row['code']} | {row['primary_source']} | {row['alternative_source']} "
                f"| {row['distance_m']} | {'是' if row['agree'] else '**否**'} | {row['note']} |"
            )
    else:
        lines.append("（无多来源比对记录）")
    if result["anchor_failures"]:
        lines += ["", "## 三、吸附失败（按未知处理）", ""]
        for row in result["anchor_failures"]:
            lines.append(f"- `{row['code']}`：{row['reason']}")
    return "\n".join(lines) + "\n"


__all__ = [
    "FORBIDDEN_POSITION_SOURCES",
    "OSRM_DEFAULT_BASE",
    "OSRM_ENGINE_NOTE",
    "OSRM_LICENSE_NOTE",
    "POSITION_SOURCES",
    "RESOURCE_DATE",
    "RESOURCE_VERSION",
    "START_NODE_CODE",
    "START_NODE_KIND",
    "OsrmBadResponse",
    "OsrmClient",
    "OsrmError",
    "OsrmUnavailable",
    "attractions",
    "build_matrix",
    "catalog_records",
    "closure_rules_from_text",
    "compare_positions",
    "compile_snapshot",
    "parse_cutoffs",
    "parse_open_entries",
    "resolve_window",
    "search_input_from_snapshot",
    "dry_run",
    "haversine_m",
    "load_resources",
    "meters_int",
    "position_ready",
    "render_report",
    "road_anchors",
    "seconds_from_duration",
    "start_nodes",
    "write_matrix_files",
]
