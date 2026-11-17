"""/manage/experiments/ 只读算法对照结论服务。

严格遵循领域约束：
- 只读读取 `docs/实施/证据/T6-真实资料正式实验/` 下已冻结实验批次，绝不触发新批量实验；
- 首屏突出「纯遗传算法（A 组）vs AI 初始化（B 组）」两张结论对比卡（通过率、平均耗时）；
- 200 条逐条明细按场景与随机种子配对，默认折叠并按需展开分页。
"""

from __future__ import annotations

import json
from pathlib import Path
from statistics import mean
from urllib.parse import urlencode

from django.conf import settings
from django.core.paginator import Paginator

from planning.templatetags.management_ui import STOP_LABELS

from .services import format_yuan_from_micros

FROZEN_BATCH_ROOT = Path(settings.BASE_DIR) / "docs/实施/证据/T6-真实资料正式实验"
PAIRS_PER_PAGE = 10


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None


def _read_jsonl(path: Path) -> list[dict] | None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]
    except (OSError, ValueError):
        return None


def _discover_batches() -> list[dict]:
    if not FROZEN_BATCH_ROOT.exists():
        return []
    found: list[dict] = []
    for entry in sorted(FROZEN_BATCH_ROOT.iterdir(), key=lambda p: p.name, reverse=True):
        if not entry.is_dir() or entry.is_symlink():
            continue
        summary = _read_json(entry / "汇总.json")
        if summary is None or not (entry / "逐条运行.jsonl").is_file():
            continue
        found.append(
            {
                "id": entry.name,
                "path": entry,
                "label": summary.get("label") or entry.name,
                "summary": summary,
            }
        )
    return found


def _format_search_ms(value: float | int | None) -> str:
    if value is None or isinstance(value, bool):
        return "—"
    numeric = float(value)
    if numeric < 1000:
        return f"{numeric:.2f} 毫秒"
    return f"{numeric / 1000:.2f} 秒"


def _format_drive_seconds(value: float | int | None) -> str:
    if value is None or isinstance(value, bool):
        return "—"
    total_sec = round(float(value))
    minutes, seconds = divmod(total_sec, 60)
    if minutes:
        return f"{minutes} 分 {seconds} 秒"
    return f"{seconds} 秒"


def _build_comparison_cards(complete_rows: list[dict]) -> list[dict]:
    groups = {"random": [], "fixture": []}
    for row in complete_rows:
        group_key = row.get("group")
        if group_key in groups:
            groups[group_key].append(row)

    specs = (
        ("random", "纯遗传算法", "A 组 · 随机初始化"),
        ("fixture", "AI 初始化", "B 组 · 模型候选初始化"),
    )
    cards: list[dict] = []
    for key, title, subtitle in specs:
        group_rows = groups[key]
        count = len(group_rows)
        passed = sum(1 for item in group_rows if item.get("formally_passed") is True)
        pass_rate = (passed / count) if count else None
        times = [
            (item.get("timing") or {}).get("search_ms")
            for item in group_rows
            if isinstance((item.get("timing") or {}).get("search_ms"), (int, float))
            and not isinstance((item.get("timing") or {}).get("search_ms"), bool)
        ]
        mean_ms = round(mean(times), 2) if times else None
        cards.append(
            {
                "key": key,
                "title": title,
                "subtitle": subtitle,
                "count": count,
                "passed": passed,
                "pass_rate": pass_rate,
                "pass_rate_display": f"{pass_rate:.1%}" if pass_rate is not None else "不适用",
                "mean_ms": mean_ms,
                "mean_ms_display": _format_search_ms(mean_ms),
                "timed": len(times),
            }
        )
    return cards


def build_experiments_query_string(
    *,
    batch_id: str = "",
    task: str = "",
    seed: str = "",
    page: int | str | None = None,
    show_details: bool = False,
) -> str:
    params: list[tuple[str, str]] = []
    if batch_id:
        params.append(("batch", batch_id))
    if task:
        params.append(("task", task))
    if seed:
        params.append(("seed", seed))
    if page is not None:
        try:
            page_num = int(page)
        except (TypeError, ValueError):
            page_num = 1
        if page_num > 1:
            params.append(("page", str(page_num)))
    if show_details:
        params.append(("show_details", "1"))
    return urlencode(params)


def build_experiments_context(
    *,
    batch_id: str = "",
    task: str = "",
    seed: str = "",
    page_number: int | str | None = None,
    show_details: str = "",
) -> dict:
    batches = _discover_batches()
    if not batches:
        return {"has_batch": False, "batches": []}

    clean_batch_id = (batch_id or "").strip()
    selected = next((b for b in batches if b["id"] == clean_batch_id), None) or batches[0]
    summary = selected["summary"]
    step = _read_json(selected["path"] / "冻结-第一步-请求前.json") or {}
    records = _read_jsonl(selected["path"] / "逐条运行.jsonl")
    if records is None:
        return {"has_batch": False, "batches": []}

    complete_rows = [row for row in records if row.get("kind") == "complete"]
    comparison_cards = _build_comparison_cards(complete_rows)

    all_tasks = sorted({str(row.get("task_id") or "") for row in complete_rows if row.get("task_id")})
    clean_task = (task or "").strip()
    if clean_task not in all_tasks:
        clean_task = ""
    clean_seed = (seed or "").strip()

    filtered_rows = complete_rows
    if clean_task:
        filtered_rows = [row for row in filtered_rows if row.get("task_id") == clean_task]
    if clean_seed:
        filtered_rows = [row for row in filtered_rows if str(row.get("seed")) == clean_seed]

    pairs_map: dict[tuple[str, str], list[dict]] = {}
    for row in filtered_rows:
        key = (str(row.get("task_id") or ""), str(row.get("seed") or ""))
        quality = row.get("quality") or {}
        timing = row.get("timing") or {}
        stop_code = str(row.get("stop_reason") or "")
        group_code = str(row.get("group") or "")
        formatted_row = {
            "task_id": key[0],
            "seed": key[1],
            "group": group_code,
            "group_label": "A 组 · 纯遗传算法" if group_code == "random" else ("B 组 · AI 初始化" if group_code == "fixture" else str(row.get("group_label") or group_code)),
            "fault_injected": bool(row.get("fault_injected")),
            "formally_passed": row.get("formally_passed") is True,
            "interest_score": quality.get("interest_score"),
            "planned_count": quality.get("planned_count"),
            "drive_display": _format_drive_seconds(quality.get("drive_seconds")),
            "search_ms_display": _format_search_ms(timing.get("search_ms")),
            "stop_label": STOP_LABELS.get(stop_code, stop_code or "—"),
        }
        pairs_map.setdefault(key, []).append(formatted_row)

    for pair in pairs_map.values():
        pair.sort(key=lambda item: {"random": 0, "fixture": 1}.get(item["group"], 2))

    all_pairs_count = len({(str(row.get("task_id") or ""), str(row.get("seed") or "")) for row in complete_rows})
    pairs_list = list(pairs_map.values())
    pair_page = Paginator(pairs_list, PAIRS_PER_PAGE).get_page(page_number)

    try:
        requested_page = int(page_number) if page_number not in (None, "") else 1
    except (TypeError, ValueError):
        requested_page = 1

    details_open = bool(
        clean_task or clean_seed or requested_page > 1 or str(show_details or "").strip() == "1"
    )

    denom = summary.get("denominator") or {}
    model_cost = (summary.get("model") or {}).get("cost") or {}
    estimated_micros = model_cost.get("estimated_by_frozen_price_micros")
    requested_model = ((step.get("model_request") or {}).get("requested_model")) or "—"

    batch_param = selected["id"] if len(batches) > 1 else ""
    prev_query = (
        build_experiments_query_string(
            batch_id=batch_param,
            task=clean_task,
            seed=clean_seed,
            page=pair_page.previous_page_number(),
            show_details=True,
        )
        if pair_page.has_previous()
        else ""
    )
    next_query = (
        build_experiments_query_string(
            batch_id=batch_param,
            task=clean_task,
            seed=clean_seed,
            page=pair_page.next_page_number(),
            show_details=True,
        )
        if pair_page.has_next()
        else ""
    )

    return {
        "has_batch": True,
        "batches": [{"id": b["id"], "label": b["label"], "active": b["id"] == selected["id"]} for b in batches],
        "batch_id": selected["id"],
        "batch_label": selected["label"],
        "batch_notice": summary.get("notice") or "",
        "comparison_cards": comparison_cards,
        "overview": {
            "planned_runs": denom.get("planned_logical_runs", len(complete_rows)),
            "main_control_runs": denom.get("main_control_runs", 0),
            "diagnostic_runs": denom.get("diagnostic_runs", 0),
            "live_calls": (summary.get("source_counts") or {}).get("live", 0),
            "estimated_cost_yuan": format_yuan_from_micros(estimated_micros),
            "estimated_cost_micros": estimated_micros,
            "requested_model": requested_model,
            "pairing_equal": (summary.get("quality_on_both_succeeded") or {}).get("equal", 0),
            "compared_pairs": (summary.get("quality_on_both_succeeded") or {}).get("compared_pairs", 0),
        },
        "total_runs_count": len(complete_rows),
        "total_pairs_count": all_pairs_count,
        "filtered_pairs_count": len(pairs_list),
        "tasks": all_tasks,
        "filters": {
            "task": clean_task,
            "seed": clean_seed,
            "has_active_filters": bool(clean_task or clean_seed),
        },
        "details_open": details_open,
        "pair_page": pair_page,
        "prev_query": prev_query,
        "next_query": next_query,
    }
