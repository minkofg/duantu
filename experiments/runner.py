"""合成演练运行器：10 任务 × 10 种子 × 2 组 = 200 次，可幂等续跑。

幂等与去重规则：

- 每个逻辑 run 由 `run_key = 任务|组别|种子` 唯一确定；
- JSONL 逐行追加，`kind` 为 `start` / `complete` / `failed`；
- 续跑时：`complete` 且**自校验通过**且冻结摘要一致 → 跳过；`start` 无后续（中断）与
  `failed` → **保留原记录**并重跑一次（旧记录不删、不覆盖）；
- 汇总分母按**逻辑 run 去重**，每个逻辑 run 只计一次，中断/失败/异常都进分母。

不访问数据库、不访问网络、不调用真实模型。
"""

from __future__ import annotations

import csv
import hashlib
import json
import time
import uuid
from collections import Counter, defaultdict
from pathlib import Path

from routesearch import ALGORITHM_VERSION, input_to_dict, run_measured_search

from . import REHEARSAL_LABEL, RehearsalBoundaryError
from . import fixtures as fixture_defs
from . import tasks as task_defs
from .freeze import (
    ROOT,
    atomic_write_bytes,
    build_manifest,
    batch_id,
    content_digest,
    load_manifest,
    verify_manifest,
    write_manifest,
)

EVIDENCE_DIR = ROOT / "docs/实施/证据/T6-准备阶段"
MANIFEST_PATH = EVIDENCE_DIR / "冻结清单.json"
RUNS_PATH = EVIDENCE_DIR / "逐条运行.jsonl"
CSV_PATH = EVIDENCE_DIR / "逐条运行.csv"
SUMMARY_PATH = EVIDENCE_DIR / "汇总.json"
REPORT_PATH = EVIDENCE_DIR / "合成演练报告.md"

#: 逐条记录的 schema；改变它意味着新批次（记录会被身份校验拒绝混用）
RECORD_SCHEMA = 2

#: 允许的记录类型
RECORD_KINDS = ("start", "complete", "failed")

#: 运行类别（互斥，按优先级判定）
CATEGORY_SUCCEEDED = "succeeded"
CATEGORY_CONSTRAINT_FAILED = "constraint_failed"
CATEGORY_MISSING_CATALOG = "missing_catalog"
CATEGORY_NO_FEASIBLE_UNKNOWN = "no_feasible_unknown"
CATEGORY_ANOMALY = "anomaly"
CATEGORY_INTERRUPTED = "interrupted"

CATEGORY_LABELS = {
    CATEGORY_SUCCEEDED: "正式通过（找到可行解）",
    CATEGORY_CONSTRAINT_FAILED: "未找到可行解：约束不可满足（核算完整）",
    CATEGORY_MISSING_CATALOG: "未找到可行解：关键资料缺失/未知金额（不可完整核算）",
    CATEGORY_NO_FEASIBLE_UNKNOWN: "未找到可行解：无可用诊断",
    CATEGORY_ANOMALY: "异常（程序错误或运行失败）",
    CATEGORY_INTERRUPTED: "中断（未完成）",
}

#: 模型相关字段：合成演练**不含**模型调用，一律 null/不适用，绝不用 0 冒充实测
MODEL_FIELDS = {
    "model_calls": 0,
    "model_time_ms": None,
    "model_tokens": None,
    "model_cost_micros": None,
    "model_note": "不适用：合成演练只有随机 GA 与人工候选夹具 GA，没有真实模型调用。",
}


def run_key(task_id: str, group: str, seed: int) -> str:
    return f"{task_id}|{group}|{seed}"


def planned_run_keys() -> list[tuple[str, str, int]]:
    return [
        (spec.task_id, group, seed)
        for spec in task_defs.TASKS
        for seed in task_defs.SEEDS
        for group in (task_defs.GROUP_RANDOM, task_defs.GROUP_FIXTURE)
    ]


def record_digest(record: dict) -> str:
    payload = {key: value for key, value in record.items() if key != "payload_sha256"}
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf8")).hexdigest()


def append_record(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def load_records(path: Path) -> list[dict]:
    """逐行解析（不做容错）；内部/调试用。严格路径见 `load_records_checked`。"""

    if not path.exists():
        return []
    records = []
    for line in path.read_text(encoding="utf8").splitlines():
        line = line.strip()
        if not line:
            continue
        records.append(json.loads(line))
    return records


def tail_backup_path(path: Path) -> Path:
    """尾部备份路径：**同一秒内多次调用也必须唯一**（避免覆盖旧证据）。"""

    stamp = time.strftime("%Y%m%d-%H%M%S")
    return path.with_name(f"{path.name}.tail-{stamp}-{uuid.uuid4().hex[:8]}.bak")


def read_records(path: Path) -> tuple[list[dict], dict]:
    """**只读**解析逐条记录：返回 (完整记录列表, 尾部信息)。**不写任何文件。**

    - 完整行（以换行结尾）必须是合法 JSON 对象且 `kind` 合法，否则**受控拒绝**；
    - 末尾没有换行的残余（半行）**只报告**，由调用方在校验通过后再决定是否恢复。
    """

    meta = {
        "tail_present": False,
        "tail_bytes": b"",
        "complete_lines": 0,
        "bytes": b"",
    }
    if not path.exists():
        return [], meta

    raw = path.read_bytes()
    meta["bytes"] = raw
    if not raw:
        return [], meta

    chunks = raw.split(b"\n")
    tail = b""
    if not raw.endswith(b"\n"):
        tail = chunks[-1]
        chunks = chunks[:-1]

    records: list[dict] = []
    for index, chunk in enumerate(chunks, start=1):
        text = chunk.decode("utf8", "replace").strip()
        if not text:
            continue
        try:
            item = json.loads(text)
        except json.JSONDecodeError as exc:
            raise RehearsalBoundaryError(
                f"逐条记录第 {index} 行不是合法 JSON，拒绝继续（原文件未修改）：{exc}"
            ) from None
        if not isinstance(item, dict):
            raise RehearsalBoundaryError(f"逐条记录第 {index} 行不是 JSON 对象，拒绝继续（原文件未修改）。")
        if item.get("kind") not in RECORD_KINDS:
            raise RehearsalBoundaryError(
                f"逐条记录第 {index} 行的 kind 非法（{item.get('kind')!r}），拒绝继续（原文件未修改）。"
            )
        records.append(item)

    meta["complete_lines"] = len(records)
    if tail.strip():
        meta["tail_present"] = True
        meta["tail_bytes"] = tail
    return records, meta


def repair_tail(path: Path, meta: dict) -> dict:
    """**在校验通过之后**才调用：留存原始尾部并把日志原子修复到最后一个完整行。

    顺序：先把**原始尾部字节**原子写成唯一命名的备份，再用原子替换把主文件改写为
    全部完整行（完整行字节原样保留）。任一步失败都不会留下半写文件。
    """

    if not meta.get("tail_present"):
        return {"recovered_tail": False, "tail_backup": ""}

    raw = meta["bytes"]
    chunks = raw.split(b"\n")[:-1]  # 去掉半行
    body = b"".join(chunk + b"\n" for chunk in chunks if chunk.strip())

    backup = tail_backup_path(path)
    atomic_write_bytes(backup, meta["tail_bytes"])
    atomic_write_bytes(path, body)
    return {"recovered_tail": True, "tail_backup": str(backup), "tail_bytes": meta["tail_bytes"]}


def load_records_checked(path: Path) -> tuple[list[dict], dict]:
    """兼容旧调用：读取 + **立即**恢复尾部。

    注意：`run_batch` 等入口使用「先 `read_records` 校验、后 `repair_tail` 修复」的
    两段式流程；只有确认整批合法时才允许调用本函数（它会写盘）。
    """

    records, meta = read_records(path)
    return records, repair_tail(path, meta)


def verify_records(records: list[dict], manifest: dict, *, strict: bool = True) -> dict:
    """批次一致性 + 记录身份校验；任一条不合规都**受控拒绝**。

    - 缺 `frozen_digest`、异批摘要、非法 `kind`、`run_key` 与 `task_id/group/seed` 不符、
      `task_id/group/seed` 不在冻结清单里 → 拒绝；
    - `complete` 记录还必须与冻结的**参数 / 输入引用 / 候选来源**一致（跳过前的必要条件）。
    - 说明：记录里的 SHA256 只用于发现**意外损坏**；它不承诺防住「故意重算摘要」，
      因此不引入 HMAC，也不把校验说成防篡改承诺。
    """

    digest = manifest["content_digest"]
    task_ids = {spec["task_id"] for spec in manifest["tasks"]}
    seeds = {int(item) for item in manifest["seeds"]}
    groups = set(manifest["groups"])
    fingerprints = expected_input_fingerprints(manifest)
    report = {"checked": 0, "foreign_digest": 0, "missing_digest": 0, "key_mismatch": 0, "schema_mismatch": 0}

    for index, record in enumerate(records, start=1):
        report["checked"] += 1
        kind = record.get("kind")
        if kind not in RECORD_KINDS:
            raise RehearsalBoundaryError(f"第 {index} 条记录 kind 非法：{kind!r}")
        if record.get("record_schema") != RECORD_SCHEMA:
            report["schema_mismatch"] += 1
            raise RehearsalBoundaryError(
                f"第 {index} 条记录 schema 不是当前版本（{record.get('record_schema')!r} != {RECORD_SCHEMA}），"
                "拒绝混用；请归档旧批次后重跑。"
            )
        recorded = record.get("frozen_digest")
        if not recorded:
            report["missing_digest"] += 1
            raise RehearsalBoundaryError(f"第 {index} 条记录缺少 frozen_digest，拒绝继续（疑似混合批次）。")
        if recorded != digest:
            report["foreign_digest"] += 1
            raise RehearsalBoundaryError(
                f"第 {index} 条记录属于其它冻结摘要（{recorded} != {digest}），拒绝混合批次。"
            )

        task_id = record.get("task_id")
        group = record.get("group")
        seed = record.get("seed")
        if task_id not in task_ids or group not in groups or int(seed or 0) not in seeds:
            report["key_mismatch"] += 1
            raise RehearsalBoundaryError(
                f"第 {index} 条记录的身份不在冻结清单里：task_id={task_id!r} group={group!r} seed={seed!r}"
            )
        if record.get("run_key") != run_key(str(task_id), str(group), int(seed)):
            report["key_mismatch"] += 1
            raise RehearsalBoundaryError(
                f"第 {index} 条记录的 run_key 与身份不符：{record.get('run_key')!r} != "
                f"{run_key(str(task_id), str(group), int(seed))!r}"
            )

        if kind == "complete" and strict:
            if record.get("params") != manifest["params"]:
                raise RehearsalBoundaryError(f"第 {index} 条记录的参数与冻结参数不一致，拒绝跳过。")
            expected = fingerprints[(str(task_id), str(group))]
            if (
                record.get("input_snapshot_key") != expected["snapshot_key"]
                or record.get("input_digest") != expected["input_digest"]
            ):
                raise RehearsalBoundaryError(
                    f"第 {index} 条记录的输入引用与当前冻结输入不一致，拒绝跳过（请重跑该 run）。"
                )
            expected_source = expected["candidate_source"]
            actual_source = record.get("candidate_source") or {}
            if actual_source.get("kind") != expected_source["kind"]:
                raise RehearsalBoundaryError(
                    f"第 {index} 条记录的候选来源与组别不符：{actual_source.get('kind')!r} != "
                    f"{expected_source['kind']!r}"
                )
            if expected_source["kind"] == "fixture/manual":
                if [list(route) for route in actual_source.get("routes") or []] != expected_source["routes"]:
                    raise RehearsalBoundaryError(
                        f"第 {index} 条记录的候选夹具与当前夹具定义不一致，拒绝跳过。"
                    )
                if list(actual_source.get("sources") or []) != expected_source["sources"]:
                    raise RehearsalBoundaryError(
                        f"第 {index} 条记录的候选来源标记与当前定义不一致，拒绝跳过。"
                    )
    return report


_INPUT_FINGERPRINTS: dict[tuple, dict] = {}


def expected_input_fingerprints(manifest: dict) -> dict[tuple[str, str], dict]:
    """按冻结任务定义与夹具重建每个 (任务, 组别) 的输入指纹与候选来源。

    结果按内容摘要缓存；用于跳过前的引用校验。
    """

    cache_key = ("fingerprints", manifest["content_digest"])
    if cache_key in _INPUT_FINGERPRINTS:
        return _INPUT_FINGERPRINTS[cache_key]

    table: dict[tuple[str, str], dict] = {}
    for spec in task_defs.TASKS:
        for group in (task_defs.GROUP_RANDOM, task_defs.GROUP_FIXTURE):
            if group == task_defs.GROUP_FIXTURE:
                routes = fixture_defs.routes_for(spec.task_id)
                sources = fixture_defs.sources_for(spec.task_id)
            else:
                routes, sources = (), ()
            search_input = task_defs.build_input(spec, seed_routes=routes, seed_sources=sources)
            payload = input_to_dict(search_input)
            table[(spec.task_id, group)] = {
                "snapshot_key": search_input.snapshot_key,
                "input_digest": hashlib.sha256(
                    json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf8")
                ).hexdigest(),
                "candidate_source": {
                    "kind": "fixture/manual" if routes else "none",
                    "routes": [list(route) for route in routes],
                    "sources": list(sources),
                },
            }
    _INPUT_FINGERPRINTS[cache_key] = table
    return table


def latest_by_run(records: list[dict]) -> dict[str, dict]:
    """每个逻辑 run 的最后一条记录（start 之后没有 complete 即视为中断）。"""

    latest: dict[str, dict] = {}
    for record in records:
        key = str(record.get("run_key"))
        latest[key] = record
    return latest


def is_verified_complete(record: dict, *, manifest: dict) -> bool:
    """能否跳过该 run：类型、schema、摘要、自校验、身份、参数、输入引用、候选来源全部通过。"""

    if record.get("kind") != "complete":
        return False
    if record.get("record_schema") != RECORD_SCHEMA:
        return False
    if record.get("frozen_digest") != manifest["content_digest"]:
        return False
    if record.get("payload_sha256") != record_digest(record):
        return False
    try:
        verify_records([record], manifest, strict=True)
    except RehearsalBoundaryError:
        return False
    return True


def pairing_digest(spec, seed: int) -> str:
    """配对依据：**抹掉候选夹具**后的输入 + 种子 + 参数，两组必须一致。"""

    payload = input_to_dict(task_defs.build_input(spec))
    payload["seed_routes"] = []
    payload["seed_sources"] = []
    payload.pop("snapshot_key", None)
    text = json.dumps(
        {"input": payload, "seed": int(seed), "params": task_defs.PARAMS.as_dict()},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(text.encode("utf8")).hexdigest()


_RESULT_TO_DICT = None


def _calc_payload(result) -> dict | None:
    """完整核算快照：复用现有 `planning.calc_adapter.result_to_dict`（不复制序列化逻辑）。

    只导入 Django 设置与模型类，**不建立数据库连接、不执行任何查询**。
    """

    global _RESULT_TO_DICT

    if result is None:
        return None
    if _RESULT_TO_DICT is None:
        import os

        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
        import django
        from django.apps import apps

        if not apps.ready:
            django.setup()
        from planning.calc_adapter import result_to_dict

        _RESULT_TO_DICT = result_to_dict
    return _RESULT_TO_DICT(result)


def categorize(record: dict) -> str:
    """把一次运行归入**互斥**类别；未知与失败分开，不当作零。

    `no_feasible` 再按**最好诊断**细分：诊断不可完整核算 → 资料缺失；
    诊断完整但硬约束不通过 → 约束不可满足；没有诊断 → 未知。
    """

    if record.get("kind") == "failed" or record.get("error"):
        return CATEGORY_ANOMALY
    if record.get("kind") != "complete":
        return CATEGORY_INTERRUPTED
    status = record.get("status")
    if status == "failed":
        return CATEGORY_ANOMALY
    if status == "succeeded":
        calculation = record.get("calculation") or {}
        return CATEGORY_SUCCEEDED if calculation.get("formally_passed") else CATEGORY_ANOMALY
    diagnostic = record.get("best_diagnostic") or {}
    fully = diagnostic.get("fully_calculable")
    if fully is False:
        return CATEGORY_MISSING_CATALOG
    if fully is True:
        return CATEGORY_CONSTRAINT_FAILED
    return CATEGORY_NO_FEASIBLE_UNKNOWN


def run_one(spec, group: str, seed: int, *, digest: str, batch: str) -> dict:
    """跑一次演练并整理逐条记录。

    计时用**真实时钟边界**分别量四段（互不重叠）：
    `build_ms`（构建输入）→ `search_ms`（只包住 search 调用）→ `serialize_ms`（核算快照与输入序列化）
    → `total_ms`（端到端）；另外保留 GA 内部自测耗时 `ga_ms`。
    """

    if group == task_defs.GROUP_FIXTURE:
        routes = fixture_defs.routes_for(spec.task_id)
        sources = fixture_defs.sources_for(spec.task_id)
    elif group == task_defs.GROUP_RANDOM:
        routes, sources = (), ()
    else:
        raise ValueError(f"未知实验组：{group}")

    started = time.perf_counter()
    search_input = task_defs.build_input(spec, seed_routes=routes, seed_sources=sources)
    built = time.perf_counter()
    run = run_measured_search(search_input, task_defs.PARAMS, seed=seed)
    searched = time.perf_counter()
    outcome = run.outcome
    # 完整核算来自最好个体的**评价**（`outcome.best` 是个体本身，没有核算结果）
    best_evaluation = outcome.best_evaluation
    calculation = _calc_payload(best_evaluation.result if best_evaluation is not None else None)
    payload = input_to_dict(search_input)
    serialized = time.perf_counter()
    record = {
        "kind": "complete",
        "record_schema": RECORD_SCHEMA,
        "label": REHEARSAL_LABEL,
        "run_key": run_key(spec.task_id, group, seed),
        "batch_id": batch,
        "frozen_digest": digest,
        "group": group,
        "group_label": task_defs.GROUP_LABELS[group],
        "task_id": spec.task_id,
        "task_title": spec.title,
        "task_mode": spec.mode,
        "expectation_kind": spec.expectation_kind,
        "expectation": spec.expectation,
        "seed": int(seed),
        "algorithm_version": ALGORITHM_VERSION,
        "params": task_defs.PARAMS.as_dict(),
        # 冻结输入引用
        "input_snapshot_key": search_input.snapshot_key,
        "input_digest": hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf8")
        ).hexdigest(),
        "pairing_digest": pairing_digest(spec, seed),
        # 候选来源与转换（人工夹具，非模型）
        "candidate_source": {
            "kind": "fixture/manual" if routes else "none",
            "source_label": fixture_defs.FIXTURE_BATCH if routes else "",
            "routes": [list(route) for route in routes],
            "sources": list(sources),
        },
        "candidate_conversion": [dict(item) for item in outcome.seed_diagnostics],
        # 结论
        "status": outcome.status,
        "stop_reason": outcome.stop_reason,
        "succeeded": bool(outcome.succeeded),
        "best_order": list(outcome.best.route) if outcome.best is not None else [],
        "calculation": calculation,
        "counts": dict(outcome.counts),
        "first_feasible_submission": outcome.first_feasible_submission,
        "best_diagnostic": None
        if outcome.best_diagnostic is None
        else outcome.best_diagnostic.summary(),
        "final_verification": None
        if outcome.final_verification is None
        else outcome.final_verification.summary(),
        "generations": [item.as_dict() for item in outcome.generations],
        "failure_reason": outcome.failure_reason,
        # 实测耗时：四段真实时钟边界分别记录；GA 内部耗时单独保留
        "timing": {
            "build_ms": round((built - started) * 1000, 3),
            "search_ms": round((searched - built) * 1000, 3),
            "serialize_ms": round((serialized - searched) * 1000, 3),
            "total_ms": round((serialized - started) * 1000, 3),
            "ga_ms": int(outcome.duration_ms),
            "wall_clock_limit_seconds": task_defs.PARAMS.wall_clock_limit_seconds,
            "wall_clock_triggered": outcome.stop_reason == "wall_clock_exhausted",
            "note": (
                "四段用真实时钟边界分别测量：build=构建输入，search=只包住搜索调用，"
                "serialize=核算快照与输入序列化，total=端到端；ga_ms 是引擎内部自测耗时。"
                "耗时为本机实测，不是性能承诺；时间上限先触发时不承诺逐代计数可精确复现。"
            ),
        },
        **MODEL_FIELDS,
    }
    record["payload_sha256"] = record_digest(record)
    return record


def run_batch(
    *,
    resume: bool = True,
    limit: int | None = None,
    manifest: dict | None = None,
    quiet: bool = False,
) -> dict:
    """跑（或续跑）整批演练。返回本次的执行统计。

    写入顺序（所有入口一致）：**先读旧清单与旧逐条记录 → 校验通过 → 才允许写入**。
    校验不通过（清单自身不一致、冻结漂移、混合批次、记录身份/引用不符、文件损坏）时
    **不写任何文件**，旧证据字节不变。
    """

    manifest = manifest or build_manifest()
    digest = manifest["content_digest"]
    batch = batch_id(manifest)

    # ---- 1) 只读阶段：先把旧证据读进来并校验（**不写任何文件**） ----
    stored = load_manifest(MANIFEST_PATH) if MANIFEST_PATH.exists() else None
    if stored is not None:
        verify_manifest(stored, current=manifest)
    records, tail_meta = read_records(RUNS_PATH)
    if records:
        verify_records(records, manifest)

    # ---- 2) 校验全部通过后，才允许写入：先原子留存/修复尾部，再原子写清单 ----
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    recovery = repair_tail(RUNS_PATH, tail_meta)
    write_manifest(MANIFEST_PATH, manifest)

    latest = latest_by_run(records)
    fingerprints = expected_input_fingerprints(manifest)
    executed = skipped = failed = 0
    attempts = 0
    for task_id, group, seed in planned_run_keys():
        key = run_key(task_id, group, seed)
        existing = latest.get(key)
        if resume and existing is not None and is_verified_complete(existing, manifest=manifest):
            skipped += 1
            continue
        # `--limit` 限制**所有实际尝试**（含抛异常的尝试）
        if limit is not None and attempts >= limit:
            break
        attempts += 1
        spec = task_defs.task_by_id(task_id)
        attempt = int(existing.get("attempt", 0)) + 1 if existing else 1
        append_record(
            RUNS_PATH,
            {
                "kind": "start",
                "record_schema": RECORD_SCHEMA,
                "run_key": key,
                "attempt": attempt,
                "batch_id": batch,
                "frozen_digest": digest,
                "task_id": task_id,
                "group": group,
                "seed": int(seed),
            },
        )
        try:
            record = run_one(spec, group, seed, digest=digest, batch=batch)
        except Exception as exc:  # noqa: BLE001 - 失败也要留痕，不覆盖旧记录
            failed += 1
            append_record(
                RUNS_PATH,
                {
                    "kind": "failed",
                    "record_schema": RECORD_SCHEMA,
                    "run_key": key,
                    "attempt": attempt,
                    "batch_id": batch,
                    "frozen_digest": digest,
                    "task_id": task_id,
                    "group": group,
                    "seed": int(seed),
                    "error": f"{type(exc).__name__}: {exc}",
                },
            )
            continue
        record["attempt"] = attempt
        record["payload_sha256"] = record_digest(record)
        append_record(RUNS_PATH, record)
        executed += 1
        if not quiet and attempts % 20 == 0:
            print(
                f"  已尝试 {attempts} 次（成功 {executed}，跳过 {skipped}，失败 {failed}）", flush=True
            )

    records, _tail_after = read_records(RUNS_PATH)
    summary = summarize(
        records,
        manifest=manifest,
        executed=executed,
        skipped=skipped,
        failed=failed,
        attempts=attempts,
        recovery=recovery,
        fingerprints=fingerprints,
    )
    write_csv(records, CSV_PATH)
    SUMMARY_PATH.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf8")
    REPORT_PATH.write_text(render_report(summary), encoding="utf8")
    return summary


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


def summarize(
    records: list[dict],
    *,
    manifest: dict,
    executed: int = 0,
    skipped: int = 0,
    failed: int = 0,
    attempts: int = 0,
    recovery: dict | None = None,
    fingerprints: dict | None = None,
) -> dict:
    """按逻辑 run 去重后汇总；中断/失败/异常都进分母。"""

    latest = latest_by_run(records)
    planned = planned_run_keys()
    planned_keys = {run_key(*item) for item in planned}
    line_counts = Counter(str(record.get("kind")) for record in records)

    by_state: Counter = Counter()
    by_category: Counter = Counter()
    by_group: dict[str, Counter] = defaultdict(Counter)
    by_task: dict[str, Counter] = defaultdict(Counter)
    diagnostics: Counter = Counter()
    ga_ms: list[float] = []
    total_ms: list[float] = []
    wall_clock = 0
    model_calls = 0

    for key, record in latest.items():
        category = categorize(record)
        by_state[category] += 1
        by_category[category] += 1
        by_group[str(record.get("group"))][category] += 1
        by_task[str(record.get("task_id"))][category] += 1
        for item in record.get("candidate_conversion") or ():
            diagnostics[str(item.get("status"))] += 1
        timing = record.get("timing") or {}
        if isinstance(timing.get("ga_ms"), (int, float)):
            ga_ms.append(float(timing["ga_ms"]))
        if isinstance(timing.get("total_ms"), (int, float)):
            total_ms.append(float(timing["total_ms"]))
        if timing.get("wall_clock_triggered"):
            wall_clock += 1
        model_calls += int(record.get("model_calls") or 0)

    # 配对质量：只比较**双边都正式通过**的配对，另报单边与双方失败
    pairs: dict[tuple[str, int], dict[str, dict]] = defaultdict(dict)
    for key, record in latest.items():
        pairs[(str(record.get("task_id")), int(record.get("seed") or 0))][str(record.get("group"))] = record
    both_succeeded: list[dict] = []
    one_side: list[dict] = []
    both_failed: list[dict] = []
    for (task_id, seed), groups in sorted(pairs.items()):
        random_record = groups.get(task_defs.GROUP_RANDOM)
        fixture_record = groups.get(task_defs.GROUP_FIXTURE)
        if random_record is None or fixture_record is None:
            continue
        random_ok = categorize(random_record) == CATEGORY_SUCCEEDED
        fixture_ok = categorize(fixture_record) == CATEGORY_SUCCEEDED
        row = {"task_id": task_id, "seed": seed}
        if random_ok and fixture_ok:
            random_calc = random_record.get("calculation") or {}
            fixture_calc = fixture_record.get("calculation") or {}
            row.update(
                {
                    "random_interest": random_calc.get("interest_score"),
                    "fixture_interest": fixture_calc.get("interest_score"),
                    "random_planned": len(random_calc.get("planned_node_ids") or []),
                    "fixture_planned": len(fixture_calc.get("planned_node_ids") or []),
                    "random_drive_seconds": random_calc.get("total_drive_seconds"),
                    "fixture_drive_seconds": fixture_calc.get("total_drive_seconds"),
                    "random_order": random_record.get("best_order"),
                    "fixture_order": fixture_record.get("best_order"),
                }
            )
            both_succeeded.append(row)
        elif random_ok or fixture_ok:
            row["successful_side"] = task_defs.GROUP_RANDOM if random_ok else task_defs.GROUP_FIXTURE
            one_side.append(row)
        else:
            both_failed.append(row)

    interest_equal = sum(
        1
        for row in both_succeeded
        if row.get("random_interest") is not None and row["random_interest"] == row["fixture_interest"]
    )
    planned_equal = sum(
        1
        for row in both_succeeded
        if row.get("random_planned") is not None and row["random_planned"] == row["fixture_planned"]
    )

    return {
        "label": REHEARSAL_LABEL,
        "notice": "本批为**合成数据演练**，只含随机 GA 与人工候选夹具 GA，不含真实模型调用；不是正式论文实证。",
        "batch_id": batch_id(manifest),
        "content_digest": manifest["content_digest"],
        "algorithm_version": manifest["algorithm_version"],
        "dataset": manifest["dataset"]["dataset_id"],
        "params": manifest["params"],
        "seeds": manifest["seeds"],
        "groups": manifest["groups"],
        "this_run": {
            "attempts": attempts,
            "executed": executed,
            "skipped_complete": skipped,
            "failed": failed,
            "tail_recovered": bool((recovery or {}).get("recovered_tail")),
            "tail_backup": (recovery or {}).get("tail_backup", ""),
        },
        "record_lines": {
            "start": line_counts.get("start", 0),
            "complete": line_counts.get("complete", 0),
            "failed": line_counts.get("failed", 0),
            "total": len(records),
            "note": (
                "行数 ≠ 逻辑 run 数：一个逻辑 run 可能先有 start、再有 complete（或 failed），"
                "重跑还会再追加新的 start/complete。分母只按逻辑 run 去重。"
            ),
        },
        "denominator": {
            "planned_logical_runs": len(planned),
            "recorded_logical_runs": len(latest),
            "unplanned_keys_present": sorted(set(latest) - planned_keys),
            "by_category": {CATEGORY_LABELS[key]: count for key, count in sorted(by_category.items())},
            "note": "同一逻辑 run 只计一次分母；中断与失败同样进分母。",
        },
        "by_group": {group: dict(counter) for group, counter in sorted(by_group.items())},
        "by_task": {task: dict(counter) for task, counter in sorted(by_task.items())},
        "candidate_diagnostics": {
            "accepted": diagnostics.get("accepted", 0),
            "repaired_missing_must_visit": diagnostics.get("repaired", 0),
            "rejected_illegal": diagnostics.get("rejected", 0),
        },
        "pairing": {
            "pairs": len(both_succeeded) + len(one_side) + len(both_failed),
            "both_succeeded": len(both_succeeded),
            "one_side_succeeded": len(one_side),
            "both_failed": len(both_failed),
            "interest_score_equal": interest_equal,
            "planned_count_equal": planned_equal,
            "one_side_detail": one_side,
            "note": "只对双边都正式通过的配对比较质量；不写「AI 优于纯 GA」结论——本组是人工夹具，不是模型候选。",
        },
        "timing": {
            "build_ms_p50": _percentile([float((r.get("timing") or {}).get("build_ms") or 0) for r in latest.values()], 0.5),
            "search_ms_p50": _percentile([float((r.get("timing") or {}).get("search_ms") or 0) for r in latest.values()], 0.5),
            "search_ms_p95": _percentile([float((r.get("timing") or {}).get("search_ms") or 0) for r in latest.values()], 0.95),
            "search_ms_max": max([float((r.get("timing") or {}).get("search_ms") or 0) for r in latest.values()], default=None),
            "serialize_ms_p50": _percentile([float((r.get("timing") or {}).get("serialize_ms") or 0) for r in latest.values()], 0.5),
            "ga_ms_p50": _percentile(ga_ms, 0.5),
            "ga_ms_p95": _percentile(ga_ms, 0.95),
            "ga_ms_max": max(ga_ms) if ga_ms else None,
            "total_ms_p50": _percentile(total_ms, 0.5),
            "total_ms_max": max(total_ms) if total_ms else None,
            "wall_clock_triggered": wall_clock,
            "measured_runs": len(ga_ms),
            "note": (
                "四段分别由真实时钟边界测得：build / search（只包住搜索调用）/ serialize / total（端到端）；"
                "ga_ms 是引擎内部自测耗时。本机实测，不是性能承诺；"
                "时间上限先触发时不承诺逐代计数可精确复现。"
            ),
        },
        "model": {
            "calls": model_calls,
            "time_ms": None,
            "tokens": None,
            "cost_micros": None,
            "note": MODEL_FIELDS["model_note"] + "未知一律为 null，不用 0 冒充实测。",
        },
        "unknown_policy": "未知不当零：未知金额、未发现可行解与中断分别统计。",
    }


CSV_COLUMNS = (
    "run_key",
    "task_id",
    "group",
    "seed",
    "state",
    "status",
    "stop_reason",
    "succeeded",
    "fully_calculable",
    "formally_passed",
    "best_order",
    "planned_count",
    "interest_score",
    "cumulative_ticket_cents",
    "budget_overrun_cents",
    "submissions",
    "calculations",
    "cache_hits",
    "final_verifications",
    "errors",
    "candidate_source",
    "candidate_accepted",
    "candidate_repaired",
    "candidate_rejected",
    "ga_ms",
    "total_ms",
    "wall_clock_triggered",
    "model_calls",
    "model_time_ms",
    "input_snapshot_key",
    "pairing_digest",
    "attempt",
)


def write_csv(records: list[dict], path: Path) -> None:
    latest = latest_by_run(records)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for key in sorted(latest):
            record = latest[key]
            calculation = record.get("calculation") or {}
            counts = record.get("counts") or {}
            timing = record.get("timing") or {}
            conversions = record.get("candidate_conversion") or []
            writer.writerow(
                {
                    "run_key": key,
                    "task_id": record.get("task_id", ""),
                    "group": record.get("group", ""),
                    "seed": record.get("seed", ""),
                    "state": categorize(record),
                    "status": record.get("status", ""),
                    "stop_reason": record.get("stop_reason", ""),
                    "succeeded": record.get("succeeded", ""),
                    "fully_calculable": calculation.get("fully_calculable", ""),
                    "formally_passed": calculation.get("formally_passed", ""),
                    "best_order": ",".join(record.get("best_order") or []),
                    "planned_count": len(calculation.get("planned_node_ids") or []),
                    "interest_score": calculation.get("interest_score", ""),
                    "cumulative_ticket_cents": calculation.get("cumulative_ticket_cents", ""),
                    "budget_overrun_cents": calculation.get("budget_overrun_cents", ""),
                    "submissions": counts.get("submissions", ""),
                    "calculations": counts.get("calculations", ""),
                    "cache_hits": counts.get("cache_hits", ""),
                    "final_verifications": counts.get("final_verifications", ""),
                    "errors": counts.get("errors", ""),
                    "candidate_source": (record.get("candidate_source") or {}).get("kind", ""),
                    "candidate_accepted": sum(1 for item in conversions if item.get("status") == "accepted"),
                    "candidate_repaired": sum(1 for item in conversions if item.get("status") == "repaired"),
                    "candidate_rejected": sum(1 for item in conversions if item.get("status") == "rejected"),
                    "ga_ms": timing.get("ga_ms", ""),
                    "total_ms": timing.get("total_ms", ""),
                    "wall_clock_triggered": timing.get("wall_clock_triggered", ""),
                    "model_calls": record.get("model_calls", 0),
                    "model_time_ms": "" if record.get("model_time_ms") is None else record["model_time_ms"],
                    "input_snapshot_key": record.get("input_snapshot_key", ""),
                    "pairing_digest": record.get("pairing_digest", ""),
                    "attempt": record.get("attempt", ""),
                }
            )


def render_report(summary: dict) -> str:
    denominator = summary["denominator"]
    pairing = summary["pairing"]
    timing = summary["timing"]
    lines = [
        "# T6 准备阶段：合成演练报告",
        "",
        f"> **{summary['label']}** —— 本报告只描述合成数据上的离线演练，",
        "> 不含真实模型调用、不含真实交通数据，**不作为正式论文实证结果**。",
        "",
        "## 批次与环境",
        "",
        f"- 批次号：`{summary['batch_id']}`（内容摘要 `{summary['content_digest']}`）",
        f"- 算法版本：`{summary['algorithm_version']}`（未改动、未调参）",
        f"- 数据集：`{summary['dataset']}`（合成）",
        f"- 参数：`{json.dumps(summary['params'], ensure_ascii=False)}`",
        f"- 种子（10 个）：`{', '.join(str(item) for item in summary['seeds'])}`",
        f"- 实验组：随机初始化 GA / 人工固定候选夹具初始化 GA（fixture/manual，**非真实 AI**）",
        "",
        "## 规模与去重",
        "",
        f"- 计划逻辑 run：**{denominator['planned_logical_runs']}**（10 任务 × 10 种子 × 2 组）",
        f"- 已记录逻辑 run：**{denominator['recorded_logical_runs']}**（同一逻辑 run 只计一次）",
        f"- 本次执行：{summary['this_run']['executed']}；跳过（已完成且自校验通过）："
        f"{summary['this_run']['skipped_complete']}；失败：{summary['this_run']['failed']}",
        f"- 计划外 run_key：{denominator['unplanned_keys_present'] or '无'}",
        "",
        "## 结果分类（分母 = 已记录逻辑 run）",
        "",
        "| 类别 | 数量 |",
        "| --- | --- |",
    ]
    for label, count in denominator["by_category"].items():
        lines.append(f"| {label} | {count} |")
    lines += [
        "",
        "## 候选转换留痕（人工夹具）",
        "",
        f"- 接受：{summary['candidate_diagnostics']['accepted']}",
        f"- 补必去派生：{summary['candidate_diagnostics']['repaired_missing_must_visit']}",
        f"- 非法候选被拒：{summary['candidate_diagnostics']['rejected_illegal']}",
        "",
        "## 配对比较（只比双边都正式通过的配对）",
        "",
        f"- 配对数：{pairing['pairs']}（双边成功 {pairing['both_succeeded']}，"
        f"单边成功 {pairing['one_side_succeeded']}，双方失败 {pairing['both_failed']}）",
        f"- 兴趣分相同：{pairing['interest_score_equal']}；计划景点数相同：{pairing['planned_count_equal']}",
        f"- {pairing['note']}",
        "",
        "## 耗时（本机实测）",
        "",
        f"- GA 耗时 p50/p95/max：{timing['ga_ms_p50']} / {timing['ga_ms_p95']} / {timing['ga_ms_max']} ms",
        f"- 端到端耗时 p50/max：{timing['total_ms_p50']} / {timing['total_ms_max']} ms",
        f"- 触发时间上限的运行数：{timing['wall_clock_triggered']}",
        f"- {timing['note']}",
        "",
        "## 模型口径",
        "",
        f"- 真实模型调用：**{summary['model']['calls']}** 次",
        f"- 模型耗时 / token / 费用：{summary['model']['time_ms']} / {summary['model']['tokens']} / "
        f"{summary['model']['cost_micros']}（不适用，**不用 0 冒充实测**）",
        "",
        "## 如实声明",
        "",
        f"- {summary['unknown_policy']}",
        "- 本批不能支撑任何「AI 优于纯 GA」结论：实验组是**人工手写夹具**，不是模型候选。",
        "- 正式实验依赖真实景点资料/真实交通矩阵/保存许可与真实 AI 候选，见《正式实验待办》。",
        "",
        "## 逐任务分类",
        "",
        "| 任务 | " + " | ".join(CATEGORY_LABELS.values()) + " |",
        "| --- | " + " | ".join("---" for _ in CATEGORY_LABELS) + " |",
    ]
    for task_id, counter in summary["by_task"].items():
        row = [str(counter.get(key, 0)) for key in CATEGORY_LABELS]
        lines.append(f"| {task_id} | " + " | ".join(row) + " |")
    lines.append("")
    return "\n".join(lines)


__all__ = [
    "CATEGORY_ANOMALY",
    "CATEGORY_CONSTRAINT_FAILED",
    "CATEGORY_INTERRUPTED",
    "CATEGORY_LABELS",
    "CATEGORY_MISSING_CATALOG",
    "CATEGORY_NO_FEASIBLE_UNKNOWN",
    "CATEGORY_SUCCEEDED",
    "CSV_PATH",
    "RECORD_KINDS",
    "RECORD_SCHEMA",
    "EVIDENCE_DIR",
    "MANIFEST_PATH",
    "MODEL_FIELDS",
    "REPORT_PATH",
    "RUNS_PATH",
    "SUMMARY_PATH",
    "append_record",
    "categorize",
    "content_digest",
    "is_verified_complete",
    "expected_input_fingerprints",
    "load_records_checked",
    "read_records",
    "repair_tail",
    "tail_backup_path",
    "verify_records",
    "latest_by_run",
    "load_records",
    "pairing_digest",
    "planned_run_keys",
    "record_digest",
    "render_report",
    "run_batch",
    "run_key",
    "run_one",
    "summarize",
    "write_csv",
]
