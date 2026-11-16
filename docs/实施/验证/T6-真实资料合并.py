"""把检索结果合并进资料版本，并生成来源表（幂等、只写这两个文件，不写数据库）。

输入：
- `docs/实施/T6-准备阶段/真实景点资料-20261030.json`（位置/身份等，本脚本保留）
- `docs/实施/证据/T6-真实资料准备/检索结果-*组.json`（票价/时窗/预约/冲突/未知，由只读检索产出）

输出：
- 同路径的资料版本 JSON（合并后重写）
- `docs/实施/T6-准备阶段/真实景点资料-来源表.md`

纪律：官方优先；官方不可读时用近期公开页面参考值并标来源类别；未知保持 unknown，不补 0；
起价/折扣/夜场/套票/联票一律不作为普通成人基础票价；建议游览时长是**研究者模型参数**，按场馆类型设定并写明理由。
"""

from __future__ import annotations

import json
import re
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

RESOURCES = ROOT / "docs" / "实施" / "T6-准备阶段" / "真实景点资料-20261030.json"
RESEARCH_DIR = ROOT / "docs" / "实施" / "证据" / "T6-真实资料准备"
SOURCE_TABLE = ROOT / "docs" / "实施" / "T6-准备阶段" / "真实景点资料-来源表.md"

#: 建议游览时长：**研究者模型参数**，按场馆类型设定；不假称官方时长或实测，不按算法结果调参
VISIT_RULE = {
    "museum_memorial": (90 * 60, "博物馆/纪念馆/故居类：以参观陈列为主，按 1.5 小时设"),
    "theme_park": (180 * 60, "主题公园/海洋馆/动物园类：园区大、项目多，按 3 小时设"),
    "ancient_town": (150 * 60, "古镇/民俗景区类：以步行为主、含若干院落，按 2.5 小时设"),
    "forest_mountain": (240 * 60, "森林公园/山地类：含登山与往返步道，按 4 小时设"),
    "wetland_park": (120 * 60, "湿地/生态公园/湖泊类：以环湖步行为主，按 2 小时设"),
    "temple_scenic": (90 * 60, "寺庙/宗教景区类：按 1.5 小时设"),
    "resort_spa": (180 * 60, "温泉/度假区类：含更衣与泡池时间，按 3 小时设"),
    "zoo_park": (180 * 60, "动物园类：园区大、展区分散，按 3 小时设"),
}
VISIT_TYPE_BY_CODE = {
    "CS-REAL-01": "theme_park",
    "CS-REAL-02": "theme_park",
    "CS-REAL-03": "ancient_town",
    "CS-REAL-04": "museum_memorial",
    "CS-REAL-05": "museum_memorial",
    "CS-REAL-06": "forest_mountain",
    "CS-REAL-07": "museum_memorial",
    "CS-REAL-08": "ancient_town",
    "CS-REAL-09": "museum_memorial",
    "CS-REAL-10": "zoo_park",
    "CS-REAL-11": "wetland_park",
    "CS-REAL-12": "theme_park",
    "CS-REAL-13": "resort_spa",
    "CS-REAL-14": "temple_scenic",
    "CS-REAL-15": "wetland_park",
    "CS-REAL-16": "ancient_town",
    "CS-REAL-17": "forest_mountain",
    "CS-REAL-18": "wetland_park",
    "CS-REAL-19": "museum_memorial",
    "CS-REAL-20": "ancient_town",
}

TIME_RE = re.compile(r"(\d{1,2}):(\d{2})")


def sod(text: str) -> int | None:
    match = TIME_RE.search(text or "")
    if not match:
        return None
    return int(match.group(1)) * 3600 + int(match.group(2)) * 60


def parse_windows(display: str, status: str) -> list[dict]:
    """把展示字符串解析成 [start, end) 秒窗口列表；解析不出就返回空（保持未知）。"""

    if status not in ("known", "known_seasonal"):
        return []
    windows: list[dict] = []
    for part in re.split(r"[；;]", display or ""):
        part = part.strip()
        if not part or "—" not in part and "-" not in part:
            continue
        label = ""
        label_match = re.match(r"^([^0-9]{1,12})", part)
        if label_match:
            label = label_match.group(1).strip()
        times = TIME_RE.findall(part)
        if len(times) < 2:
            continue
        start = int(times[0][0]) * 3600 + int(times[0][1]) * 60
        end = int(times[1][0]) * 3600 + int(times[1][1]) * 60
        windows.append({"open_start_sod": start, "open_end_sod": end, "label": label})
    return windows


def merge() -> dict:
    resources = json.loads(RESOURCES.read_text(encoding="utf8"))
    research: dict[str, dict] = {}
    files = sorted(RESEARCH_DIR.glob("检索结果-*组.json"))
    for path in files:
        data = json.loads(path.read_text(encoding="utf8"))
        for row in data.get("places", []):
            research[row["code"]] = {**row, "_file": path.name}
    if not research:
        raise SystemExit("没有找到任何检索结果文件。")

    merged_codes = []
    for node in resources["nodes"]:
        code = node["code"]
        row = research.get(code)
        if row is None:
            continue
        merged_codes.append(code)
        price_cny = row.get("ticket_standard_adult_cny")
        node["ticket"] = {
            "status": "known" if price_cny is not None or row.get("ticket_status", "").endswith("official") else "unknown",
            "value_kind": row.get("ticket_status"),
            "adult_cents": None if price_cny is None else int(round(float(price_cny) * 100)),
            "ticket_type_scope": row.get("ticket_type_scope", ""),
            "source_url": row.get("ticket_source_url", ""),
            "source_category": row.get("ticket_source_category", ""),
            "page_date": row.get("ticket_page_date", ""),
            "checked_on": row.get("ticket_checked_on", ""),
            "note": row.get("ticket_note", ""),
        }
        if price_cny is None and row.get("ticket_status", "").startswith("known"):
            node["ticket"]["status"] = "unknown"
            node["ticket"]["value_kind"] = "unknown_despite_reference_search"
        window_status = row.get("open_window_status", "unknown")
        node["window"] = {
            "status": window_status,
            "windows": parse_windows(row.get("open_window_display", ""), window_status),
            "display": row.get("open_window_display", "unknown"),
            "days": row.get("open_days", "未知"),
            "last_entry_display": row.get("last_entry_display", "未知"),
            "last_entry_sod": sod(row.get("last_entry_display", "")),
            "source_url": row.get("open_source_url", ""),
            "source_category": row.get("open_source_category", ""),
            "page_date": row.get("open_page_date", ""),
            "checked_on": row.get("open_checked_on", ""),
        }
        node["reservation"] = {
            "required": row.get("reservation_required"),
            "note": row.get("reservation_note", ""),
        }
        node["conflicts"] = list(row.get("conflicts") or [])
        node["unknown_fields"] = list(row.get("unknown_fields") or [])
        node["research_confidence"] = row.get("confidence", "")
        visit_type = VISIT_TYPE_BY_CODE.get(code)
        if visit_type:
            seconds, rationale = VISIT_RULE[visit_type]
            node["suggested_visit"] = {
                "status": "researcher_model_parameter",
                "seconds": seconds,
                "type": visit_type,
                "rationale": rationale,
                "note": "研究者按场馆类型设定的建模参数，**不是**官方时长、也不是实测；不按算法结果调参",
            }
        node["rest_allowed"] = None  # 未知：资料未明确允许休息的区域
        node["rest_allowed_note"] = "资料未明确该场馆允许休息的区域，保持未知；不把未知设施说成已允许"
        node["source_name"] = "公开页面整理（官方优先，含近期票务/景点页参考值）"
        node["source_note"] = (
            f"逐条来源见 nodes[].ticket/window.source_url 与 conflicts；检索日期 {row.get('ticket_checked_on', '')}；"
            "官方不可读处使用参考值并标来源类别，不称官方实时价"
        )
        node["source_date"] = row.get("ticket_checked_on") or date.today().isoformat()

    # 研究预设起点：本轮**唯一**允许作为休息节点的对象（研究者设定）；真实场馆保持未知
    for node in resources["nodes"]:
        if node.get("kind") != "origin_research_preset":
            continue
        node["rest_allowed"] = True
        node["rest_allowed_note"] = (
            "本轮**只允许**该研究预设出发点作为休息节点（研究者设定）；真实场馆的允许休息区域资料未明确，保持未知"
        )
        node.setdefault("reservation", {"required": False, "note": "研究预设起点不适用预约"})
        node.setdefault(
            "ticket",
            {
                "status": "not_applicable",
                "adult_cents": None,
                "ticket_type_scope": "不适用（起点不是收费场馆）",
                "source_category": "researcher_preset",
                "note": "起点不计门票；旧 SYN 起点的票价语义不变",
            },
        )
        node.setdefault(
            "window",
            {
                "status": "not_applicable",
                "windows": [],
                "display": "不适用",
                "days": "不适用",
                "last_entry_display": "不适用",
                "last_entry_sod": None,
                "source_category": "researcher_preset",
            },
        )
        node.setdefault(
            "suggested_visit",
            {
                "status": "not_applicable",
                "seconds": 0,
                "type": "origin",
                "rationale": "起点不计游览时长",
                "note": "起点不是游览对象",
            },
        )
        node["source_name"] = "研究者预设"
        node["source_note"] = "研究预设的城市中心参考点；不是官方行程起点，不冒称场馆入口"

    resources["version"] = resources.get("version", "REAL-DS-CS/2026-10-30.1")
    resources["merged_from"] = [path.name for path in files]
    resources["merged_codes"] = merged_codes
    resources["suggested_visit_rule"] = {
        "status": "researcher_model_parameter",
        "note": "按场馆类型设定的研究者建模参数；逐条理由见 nodes[].suggested_visit.rationale",
        "types": {key: {"seconds": value[0], "rationale": value[1]} for key, value in VISIT_RULE.items()},
    }
    RESOURCES.write_text(json.dumps(resources, ensure_ascii=False, indent=2), encoding="utf8")
    return resources


def render_source_table(resources: dict) -> str:
    nodes = [n for n in resources["nodes"] if n.get("kind") != "origin_research_preset"]
    lines = [
        "# 真实景点资料与来源表（2026-10-30 版）",
        "",
        f"资料版本：`{resources['version']}`；合并来源文件：{', '.join(resources.get('merged_from') or [])}。",
        "**本表是候选资料**：未入库、未启用、`planning_allowed` 全为 false；位置只用于固定交通估计与展示。",
        "",
        "## 一、逐条来源与数值",
        "",
        "| ID | 名称 | 普通成人票价 | 票种/范围 | 来源类别 | 来源 URL | 页面日期 | 采集日期 | 时窗 | 停止入园 | 预约 | 建议游览（研究者参数） | 位置来源 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for node in nodes:
        ticket = node.get("ticket") or {}
        window = node.get("window") or {}
        visit = node.get("suggested_visit") or {}
        position = node.get("position") or {}
        price = ticket.get("adult_cents")
        price_text = "未知" if price is None else (f"{price / 100:.2f} 元" + ("（免费）" if price == 0 else ""))
        reservation = node.get("reservation") or {}
        required = reservation.get("required")
        reservation_text = "未知" if required is None else ("需预约" if required else "无需预约")
        visit_text = (
            f"{visit.get('seconds', 0) // 60} 分钟（{visit.get('type', '')}）" if visit else "未设定"
        )
        lines.append(
            "| {code} | {name} | {price} | {scope} | {cat} | {url} | {page_date} | {checked} | {window} | {last_entry} | {res} | {visit} | {pos} |".format(
                code=node["code"],
                name=node["name"],
                price=price_text,
                scope=(ticket.get("ticket_type_scope") or "未知").replace("|", "/"),
                cat=ticket.get("source_category") or "未知",
                url=ticket.get("source_url") or "未知",
                page_date=ticket.get("page_date") or "未知",
                checked=ticket.get("checked_on") or "未知",
                window=(window.get("display") or "未知").replace("|", "/"),
                last_entry=(window.get("last_entry_display") or "未知").replace("|", "/"),
                res=reservation_text,
                visit=visit_text,
                pos=f"{position.get('source_kind', '未知')}（{position.get('status')}）",
            )
        )
    lines += ["", "## 二、来源冲突（逐条保留）", ""]
    for node in nodes:
        conflicts = node.get("conflicts") or []
        if not conflicts:
            continue
        lines.append(f"**{node['code']} {node['name']}**")
        lines += [f"- {item}" for item in conflicts]
        lines.append("")
    lines += ["## 三、仍未知的字段", ""]
    for node in nodes:
        unknown = node.get("unknown_fields") or []
        reason = (node.get("position") or {}).get("unknown_reason")
        if not unknown and not reason:
            continue
        lines.append(f"- `{node['code']}` {node['name']}：{'、'.join(unknown) or '（无）'}")
        if reason:
            lines.append(f"  - 位置：{reason}")
    lines += [
        "",
        "## 四、口径提醒",
        "",
        "- 官方当前页面优先；官方不可读处使用**近期公开票务/景点页参考值**，标来源类别，**不称官方实时价**。",
        "- 起价、折扣、夜场、套票、联票、单独付费项目一律未作为普通成人基础票价。",
        "- 建议游览时长是**研究者模型参数**（按场馆类型设定），不是官方时长或实测，也未按算法结果调参。",
        "- 位置来源只用 OSM/Wikidata 等开放数据；同名公交站、同名外地景点、镇中心一律未采用。",
        "- 停车/下客入口与「允许休息区域」本轮**未核实**，保持未知。",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    resources = merge()
    SOURCE_TABLE.write_text(render_source_table(resources), encoding="utf8")
    nodes = [n for n in resources["nodes"] if n.get("kind") != "origin_research_preset"]
    priced = [n for n in nodes if (n.get("ticket") or {}).get("adult_cents") is not None]
    official = [
        n for n in nodes if (n.get("ticket") or {}).get("source_category") in ("official", "government", "venue_site")
    ]
    print(
        json.dumps(
            {
                "merged_codes": resources["merged_codes"],
                "attractions": len(nodes),
                "ticket_known": len(priced),
                "ticket_unknown": len(nodes) - len(priced),
                "ticket_official_or_venue": len(official),
                "source_table": str(SOURCE_TABLE),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
