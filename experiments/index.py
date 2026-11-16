"""证据索引：把**已有**成果编成可回查的索引，不新写镜像测试。

索引来源都是实现仓里真实存在的文件：

- `tests/` 与 `planning/`、`sharing/`、`catalog/`、`maps/`、`execution/` 的测试函数
  （函数名 + docstring 首行 + 文件:行号 + 运行命令）；
- 四个基线小案例与第 5 个「仅返程扩展」：`tools/check_search_cases.py`；
- 35 组 79 轮脚本：`tools/check_ai_scripts.py`；
- A01—A14：按**真实出现**的编号/关键词定位到测试，定位不到的如实标注，
  不编造「已覆盖」；
- 独立探针在编排根（`D:\\ai\\gpt-code\\毕业设计\\docs\\实施\\验证`），只登记路径与名称。
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

from .freeze import ROOT

ORCHESTRATION_ROOT = Path(__file__).resolve().parents[1]
ORCHESTRATION_VERIFY = ORCHESTRATION_ROOT / "docs/实施/验证"

TEST_MODULES: tuple[str, ...] = (
    "tests/test_timeline.py",
    "tests/test_remaining.py",
    "tests/test_corrections.py",
    "tests/test_validation.py",
    "tests/test_sample.py",
    "planning/tests.py",
    "planning/test_search_django.py",
    "planning/test_request_terminal.py",
    "planning/test_replay_determinism.py",
    "planning/test_t5_request_log.py",
    "sharing/tests.py",
    "catalog/tests_data.py",
    "maps/tests.py",
    "execution/tests.py",
    "config/tests_frontend.py",
)

#: 运行入口（管理命令）→ 说明
TEST_COMMANDS = {
    "tests": "python -m unittest discover -s tests -t .",
    "planning": "python manage.py test --noinput planning",
    "sharing": "python manage.py test --noinput sharing",
    "catalog": "python manage.py test --noinput catalog",
    "maps": "python manage.py test --noinput maps",
    "execution": "python manage.py test --noinput execution",
    "config": "python manage.py test --noinput config",
}

#: A01—A14 的编号与关键词（编号命中优先，其次关键词）
A_CODES: tuple[tuple[str, str, str], ...] = (
    ("A01", "五景点完整单日规划", "闭环|五景点|normal|baseline"),
    ("A02", "休息不拆游览、休息地点合法", "rest|休息"),
    ("A03", "已付超预算、仅返程与保留原失败", "return_only|仅返程|超预算|over_budget"),
    ("A04", "预计离开不是事实、旧预览失效", "estimated|预测|forecast|stale"),
    ("A05", "完成与中途离开产生不同必去结果", "left_early|中途离开|completed"),
    ("A06", "资料更新与冻结口径", "catalog|catalog_revision|资料更新|frozen"),
    ("A07", "预约未确认不能正式通过", "reservation|预约"),
    ("A08", "AI 超时/非法ID/重复ID 与纯 GA 兜底", "ai_|非法|illegal|超时|timeout"),
    ("A09", "重复采用与过期请求", "adopt|采用|idempot"),
    ("A10", "越权访问被后端拒绝", "forbidden|越权|other|他人"),
    ("A11", "公开副本不同步、删除后入口关闭", "publish|公开|route|unpublish"),
    ("A12", "断网降级与本地可用", "降级|degrade|offline|no_key"),
    ("A13", "一批候选参与多种子且来源可回查", "seed|候选|candidate|batch"),
    ("A14", "缓存命中直至评价预算耗尽", "cache|预算耗尽|submissions|budget_exhausted"),
)


def _docstring_first_line(node: ast.AST) -> str:
    doc = ast.get_docstring(node) or ""
    for line in doc.splitlines():
        text = line.strip()
        if text:
            return text
    return ""


def _iter_test_functions(path: Path):
    tree = ast.parse(path.read_text(encoding="utf8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            yield node


def _module_docstring(path: Path) -> str:
    tree = ast.parse(path.read_text(encoding="utf8"))
    return _docstring_first_line(tree)


def collect_scenarios() -> list[dict]:
    """收集测试函数级情景（含独立预期来源说明）。

    预期来源分三档，**如实标注**：
    - `function`：函数自己的 docstring（多数直接写明独立手算/枚举结论）；
    - `module`：函数没有 docstring，退回**模块级**说明（例如「预期值来自 T0 手算，不由核算器输出反推」）；
    - `none`：两处都没有，只登记入口，不声称有独立预期。
    """

    rows: list[dict] = []
    for relative in TEST_MODULES:
        path = ROOT / relative
        if not path.exists():
            continue
        module = relative.replace("/", ".")[:-3]
        app = relative.split("/")[0]
        command = TEST_COMMANDS.get(app, f"python manage.py test --noinput {app}")
        module_note = _module_docstring(path)
        for node in _iter_test_functions(path):
            own = _docstring_first_line(node)
            if own:
                expectation, source = own, "function"
            elif module_note:
                expectation, source = module_note, "module"
            else:
                expectation, source = "", "none"
            rows.append(
                {
                    "id": f"{module}::{node.name}",
                    "module": relative,
                    "line": node.lineno,
                    "expectation": expectation,
                    "expectation_source": source,
                    "entry": f"{relative}:{node.lineno}",
                    "command": f"{command}  # {node.name}",
                }
            )
    return rows


def _grep(pattern: str, *, modules: tuple[str, ...] = TEST_MODULES) -> list[str]:
    hits: list[str] = []
    regex = re.compile(pattern)
    for relative in modules:
        path = ROOT / relative
        if not path.exists():
            continue
        for index, line in enumerate(path.read_text(encoding="utf8").splitlines(), start=1):
            if regex.search(line):
                hits.append(f"{relative}:{index}")
    return hits[:8]


def collect_a_codes() -> list[dict]:
    """A01—A14 → 真实定位到的证据（定位不到如实标注）。"""

    rows: list[dict] = []
    for code, title, keywords in A_CODES:
        literal = _grep(rf"\b{code}\b")
        keyword = _grep(keywords) if not literal else []
        rows.append(
            {
                "code": code,
                "title": title,
                "match_kind": "literal" if literal else ("keyword" if keyword else "not-located"),
                "evidence": literal or keyword,
                "note": ""
                if (literal or keyword)
                else "实现仓未定位到同名测试；以编排侧 T2/T5 验收记录为准（不编造覆盖）。",
            }
        )
    return rows


def collect_small_cases() -> list[dict]:
    """四个基线小案例与第 5 个仅返程扩展（来自 tools/check_search_cases.py）。"""

    path = ROOT / "tools/check_search_cases.py"
    if not path.exists():
        return []
    text = path.read_text(encoding="utf8")
    rows: list[dict] = []
    for match in re.finditer(r'print\("(案例\d[^"]*)"\)', text):
        line = text[: match.start()].count("\n") + 1
        rows.append(
            {
                "id": match.group(1),
                "entry": f"tools/check_search_cases.py:{line}",
                "command": "python tools/check_search_cases.py",
                "expectation": "独立枚举 + 手算规则与 GA 结果对照（不依赖核算器输出反推）",
            }
        )
    # 第 5 个情景是「仅返程扩展」：单独登记，便于按任务文件逐项核对
    marker = "仅返程：全部景点已完成"
    if marker in text:
        line = text[: text.index(marker)].count("\n") + 1
        rows.append(
            {
                "id": "第5案例-仅返程扩展",
                "entry": f"tools/check_search_cases.py:{line}",
                "command": "python tools/check_search_cases.py",
                "expectation": "全部景点已完成、无当前活动时，空路线即仅返程且正式通过（与独立枚举一致）",
            }
        )
    return rows


def collect_scripts() -> list[dict]:
    """35 组 79 轮脚本与其它离线工具。"""

    rows: list[dict] = []
    for name, command, note in (
        (
            "35 组 79 轮离线脚本",
            "python tools/check_ai_scripts.py",
            "每组 ≥2 真实步骤，共 79 轮；覆盖引导→确认→采用→执行链路",
        ),
        (
            "四基线小案例",
            "python tools/check_search_cases.py",
            "独立枚举 + 手算对照",
        ),
        (
            "T0 样例与独立手算交叉",
            "python tools/check_synthetic_sample.py",
            "HC-1～HC-5 手算与样例适配交叉核对",
        ),
        (
            "T1 全量核算回归",
            "python -m unittest discover -s tests -t .",
            "核算规则与边界",
        ),
    ):
        path = ROOT / command.split()[-1]
        rows.append(
            {
                "id": name,
                "path": str(path.relative_to(ROOT)).replace("\\", "/"),
                "exists": path.exists(),
                "command": command,
                "note": note,
            }
        )
    return rows


def collect_probes() -> list[dict]:
    """编排根里的独立探针（只登记，不复制、不改）。"""

    if not ORCHESTRATION_VERIFY.exists():
        return []
    rows = []
    for path in sorted(ORCHESTRATION_VERIFY.glob("*")):
        if path.suffix not in {".py", ".mjs"}:
            continue
        rows.append(
            {
                "id": path.stem,
                "path": str(path),
                "kind": "独立探针（编排侧，实现仓未改）",
            }
        )
    return rows


def collect_hand_calc() -> list[dict]:
    """T0 独立手算 HC-1～HC-5：预期来自写明的算式，不调用核算程序。"""

    path = ROOT / "docs/实施/合成样例与独立手算.md"
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf8").splitlines()
    rows: list[dict] = []
    for index, line in enumerate(lines):
        match = re.match(r"^###\s+(HC-\d)\s+(.*)$", line.strip())
        if not match:
            continue
        code, title = match.group(1), match.group(2)
        expectation = ""
        for follow in lines[index + 1 : index + 60]:
            text = follow.strip()
            if text.startswith("### "):
                break
            if text.startswith("- 结论："):
                expectation = text.lstrip("- ").strip()
                break
            if text and expectation == "" and text.startswith("**预期**") is False:
                # 记录「**预期**」之后的第一条实质内容
                if re.match(r"^- ", text) and not expectation:
                    expectation = text.lstrip("- ").strip()
        rows.append(
            {
                "id": code,
                "title": title,
                "expectation": expectation,
                "source": "T0 独立手算（写明的算式，未调用核算程序）",
                "entry": f"docs/实施/合成样例与独立手算.md:{index + 1}",
                "command": "python -m unittest discover -s tests -t .",
            }
        )
    return rows


def collect_a_expectations() -> list[dict]:
    """A01—A14 的可观察预期：优先取编排侧基线文档的表格列，缺失时退回编号表。"""

    path = ORCHESTRATION_ROOT / "docs/系统方案与验收基线.md"
    expectations: dict[str, str] = {}
    location = str(path)
    if path.exists():
        for index, line in enumerate(path.read_text(encoding="utf8").splitlines(), start=1):
            match = re.match(r"^\|\s*(A\d\d)\s*\|\s*([^|]+)\|\s*([^|]+)\|", line)
            if match:
                expectations[match.group(1)] = match.group(3).strip()
                location = f"{path}:{index}"
    rows = []
    for code, title, _keywords in A_CODES:
        rows.append(
            {
                "id": code,
                "title": title,
                "expectation": expectations.get(code, ""),
                "source": "验收基线 A 码的可观察预期",
                "entry": location if expectations.get(code) else "（基线文档不可用，仅有编号与情景名）",
                "command": "python manage.py test --noinput planning",
            }
        )
    return rows


def collect_independent_expectations() -> dict:
    """独立预期清单：**至少约 30 条**，每条都要有预期内容与可定位入口。

    来源（全部引用已有成果，不新写镜像测试）：
    1. T0 独立手算 HC-1～HC-5；
    2. A01—A14 的可观察预期；
    3. 四基线小案例 + 仅返程扩展（独立枚举与手算对照）；
    4. 测试里**函数级 docstring 写明独立预期**的情景。
    """

    hand = collect_hand_calc()
    a_codes = collect_a_expectations()
    small = [
        {
            "id": row["id"],
            "title": row["id"],
            "expectation": row["expectation"],
            "source": "独立枚举 + 手算规则与 GA 结果对照",
            "entry": row["entry"],
            "command": row["command"],
        }
        for row in collect_small_cases()
    ]
    function_level = [
        {
            "id": row["id"],
            "title": row["id"],
            "expectation": row["expectation"],
            "source": "测试函数 docstring（写明独立预期）",
            "entry": row["entry"],
            "command": row["command"],
        }
        for row in collect_scenarios()
        if row["expectation_source"] == "function"
    ]
    rows = hand + a_codes + small + function_level
    with_expectation = [row for row in rows if row["expectation"]]
    calc_scenarios = collect_calc_scenarios()
    calc_summary = calc_scenario_summary(calc_scenarios)
    return {
        "total": len(rows) + len(calc_scenarios),
        "with_expectation_text": len(with_expectation) + len(calc_scenarios),
        "calc_scenarios_total": len(calc_scenarios),
        "calc_scenarios": calc_scenarios,
        "calc_summary": calc_summary,
        "by_source": {
            "T0 独立手算 HC-1～HC-5": len(hand),
            "A01—A14 可观察预期": len(a_codes),
            "四基线小案例与仅返程扩展": len(small),
            "测试函数级 docstring": len(function_level),
            "核算测试手写断言（情景级）": len(calc_scenarios),
        },
        "rows": rows,
        "note": (
            "独立预期指**不依赖核算器输出反推**的预期：手算算式、规格可观察预期、独立枚举、"
            "以及核算测试里**手写断言**的字面量/人工常量。"
            "测试函数名本身不构成独立预期；`collect_calc_scenarios` 只解析断言里的字面量与"
            "`tests/fixtures.py` / `tripcalc/codes.py` 的人工常量，不调用 calculate。"
            "**不要把上面的合计当成「独立场景数」**：其中 "
            f"{calc_summary['indexed_assertions']} 条是**已索引的断言**，"
            f"落在 {calc_summary['functions_with_indexed_assertions']} 个测试函数里"
            f"（核算用例 {calc_summary['functions_using_calculator']} 个、"
            f"夹具辅助 {calc_summary['fixture_helper_functions']} 个）。"
        ),
    }


#: 关键核算情景的来源模块（只用**已有手写断言**，不新建镜像测试）
CALC_SCENARIO_MODULES: tuple[str, ...] = (
    "tests/test_timeline.py",
    "tests/test_remaining.py",
    "tests/test_corrections.py",
    "tests/test_validation.py",
    "tests/test_sample.py",
)

#: 断言方法 → 期望表达模板
_ASSERT_TEMPLATES = {
    "assertEqual": "{expr} == {expected}",
    "assertNotEqual": "{expr} != {expected}",
    "assertIn": "{expected} 出现在 {expr}",
    "assertNotIn": "{expected} 不出现在 {expr}",
    "assertAlmostEqual": "{expr} ≈ {expected}",
    "assertTrue": "{expr} 为真",
    "assertFalse": "{expr} 为假",
    "assertIsNone": "{expr} 为 None",
    "assertIsNotNone": "{expr} 不为 None",
}


def _literal_value(node: ast.AST):
    """把字面量（含常量名 `F.X` / `C.X`）解析成可读文本；解析不了返回 None。"""

    if isinstance(node, ast.Constant):
        return repr(node.value)
    if isinstance(node, (ast.Tuple, ast.List)):
        parts = [_literal_value(item) for item in node.elts]
        if all(part is not None for part in parts):
            left, right = ("[", "]") if isinstance(node, ast.List) else ("(", ")")
            return left + ", ".join(parts) + right
    if isinstance(node, ast.Name):
        value = _CONSTANTS.get(node.id)
        return None if value is None else repr(value)
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        value = _CONSTANTS.get(f"{node.value.id}.{node.attr}")
        return None if value is None else repr(value)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _literal_value(node.left), _literal_value(node.right)
        if left is not None and right is not None:
            try:
                return repr(eval(left) + eval(right))  # noqa: S307 - 两侧都是我们自己渲染的字面量
            except Exception:  # noqa: BLE001
                return None
    return None


def _load_constants() -> dict:
    """`tests/fixtures.py` 与 `tripcalc/codes.py` 里的常量（都是**人工写定**的预期来源）。"""

    table: dict = {}
    for relative, prefix in (("tests/fixtures.py", "F"), ("tripcalc/codes.py", "C")):
        path = ROOT / relative
        if not path.exists():
            continue
        tree = ast.parse(path.read_text(encoding="utf8"))
        for node in tree.body:
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        table[f"{prefix}.{target.id}"] = node.value.value
                        table[target.id] = node.value.value
    return table


_CONSTANTS = _load_constants()


def _class_of(tree: ast.AST) -> dict[int, str]:
    """函数节点 id → 所在 `ClassDef` 名（模块级函数不在表里）。"""

    table: dict[int, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    table[id(item)] = node.name
    return table


def _class_setup_uses_calculator(tree: ast.AST) -> dict[str, bool]:
    """测试类 → 它的 `setUp` 是否调用统一核算（用于判定「核算用例」）。"""

    table: dict[str, bool] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        for item in node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == "setUp":
                dumped = ast.dump(item)
                table[node.name] = "id='calculate'" in dumped or "attr='calculate'" in dumped
    return table


def _uses_calculator(node: ast.AST, *, via_setup: bool) -> bool:
    dumped = ast.dump(node)
    return via_setup or "id='calculate'" in dumped or "attr='calculate'" in dumped


def _unittest_command(module: str, class_name: str, function: str) -> str:
    """可运行的 unittest 定位：类内方法用 `模块.类.方法`；模块级函数用整个模块入口。"""

    target = f"{module}.{class_name}.{function}" if class_name else module
    return f"python -m unittest {target}"


def collect_calc_scenarios() -> list[dict]:
    """从**已有测试的手写断言**里挑出已索引的核算断言。

    - 期望值只取断言里的**字面量或常量名解析值**（`tests/fixtures.py` / `tripcalc/codes.py` 的人工常量），
      **不调用 `calculate`**、不由核算器输出生成预期；
    - 每条登记：情景 ID、人工预期值 / 具体违规结果、测试函数、**断言行号**与**可运行定位**；
    - 注意口径：这是「**已索引的断言**」而不是「独立情景」——同一个测试函数可能贡献多条断言，
      统计见 `calc_scenario_summary`。
    """

    rows: list[dict] = []
    counter = 0
    for relative in CALC_SCENARIO_MODULES:
        path = ROOT / relative
        if not path.exists():
            continue
        source = path.read_text(encoding="utf8")
        tree = ast.parse(source)
        module = relative.replace("/", ".")[:-3]
        class_names = _class_of(tree)
        setup_calc = _class_setup_uses_calculator(tree)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not node.name.startswith("test_"):
                continue
            class_name = class_names.get(id(node), "")
            doc = _docstring_first_line(node)
            for call in ast.walk(node):
                if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                    continue
                method = call.func.attr
                template = _ASSERT_TEMPLATES.get(method)
                if template is None or len(call.args) < 1:
                    continue
                expr = ast.unparse(call.args[0])
                if len(call.args) >= 2:
                    expected = _literal_value(call.args[1])
                    if expected is None:
                        continue  # 期望值不是字面量/人工常量 → 不登记（避免用计算结果充预期）
                    expectation = template.format(expr=expr, expected=expected)
                else:
                    expectation = template.format(expr=expr, expected="")
                counter += 1
                rows.append(
                    {
                        "id": f"SC-{counter:02d}",
                        "expectation": expectation,
                        "kind": "布尔判定" if method in {"assertTrue", "assertFalse"} else "人工数值/违规结果",
                        "test": f"{module}.{class_name}.{node.name}" if class_name else f"{module}.{node.name}",
                        "doc": doc,
                        "assert_line": call.lineno,
                        "entry": f"{relative}:{call.lineno}",
                        "uses_calculator": _uses_calculator(node, via_setup=setup_calc.get(class_name, False)),
                        "command": _unittest_command(module, class_name, node.name),
                    }
                )
    return rows


def calc_scenario_summary(rows: list[dict] | None = None) -> dict:
    """已索引断言的**准确计数**（不把断言数说成独立情景数）。

    - `indexed_assertions`：能从断言里取出字面量/人工常量期望、已登记的断言条数；
    - `functions_with_indexed_assertions`：这些断言落在多少个**测试函数**里（去重）；
    - `functions_using_calculator`：其中多少个是**核算用例**（函数体或其测试类 `setUp` 调用统一核算）；
    - `fixture_helper_functions`：其余的是夹具/适配器辅助测试，不经过核算；
    - `assertions_total_in_modules` / `assertions_not_indexed`：这 5 个模块测试函数里的**全部**断言数
      与**未被索引**的条数——本索引**不是**全部断言的完整提取。
    """

    rows = rows if rows is not None else collect_calc_scenarios()
    functions = {row["test"] for row in rows}
    calc_functions = {row["test"] for row in rows if row.get("uses_calculator")}
    total_assertions = 0
    functions_with_any: set[str] = set()
    for relative in CALC_SCENARIO_MODULES:
        path = ROOT / relative
        if not path.exists():
            continue
        tree = ast.parse(path.read_text(encoding="utf8"))
        module = relative.replace("/", ".")[:-3]
        class_names = _class_of(tree)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not node.name.startswith("test_"):
                continue
            count = sum(
                1
                for call in ast.walk(node)
                if isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr.startswith("assert")
            )
            if not count:
                continue
            total_assertions += count
            class_name = class_names.get(id(node), "")
            functions_with_any.add(
                f"{module}.{class_name}.{node.name}" if class_name else f"{module}.{node.name}"
            )
    return {
        "indexed_assertions": len(rows),
        "functions_with_indexed_assertions": len(functions),
        "functions_using_calculator": len(calc_functions),
        "fixture_helper_functions": len(functions) - len(calc_functions),
        "functions_with_any_assertion": len(functions_with_any),
        "assertions_total_in_modules": total_assertions,
        "assertions_not_indexed": total_assertions - len(rows),
        "modules": list(CALC_SCENARIO_MODULES),
        "note": (
            "口径：本索引登记的是**已索引的断言**（能取到字面量/人工常量期望的断言），"
            "不是「独立情景」数；同一测试函数可贡献多条断言。"
            "「核算用例」= 函数体或其测试类 setUp 调用统一核算；其余为夹具/适配器辅助测试。"
            "本索引不是这 5 个模块全部断言的完整提取。"
        ),
    }


def build_index() -> dict:
    scenarios = collect_scenarios()
    by_source = {
        "function": sum(1 for row in scenarios if row["expectation_source"] == "function"),
        "module": sum(1 for row in scenarios if row["expectation_source"] == "module"),
        "none": sum(1 for row in scenarios if row["expectation_source"] == "none"),
    }
    return {
        "notice": "证据索引：引用实现仓里**已存在**的成果；不新写镜像测试，不把旧日志冒充本轮新跑。",
        "scenario_count": len(scenarios),
        "scenarios_with_function_expectation": by_source["function"],
        "scenarios_with_module_expectation": by_source["module"],
        "scenarios_without_expectation_note": by_source["none"],
        "independent_expectations": collect_independent_expectations(),
        "scenarios": scenarios,
        "a_codes": collect_a_codes(),
        "small_cases": collect_small_cases(),
        "scripts": collect_scripts(),
        "probes": collect_probes(),
    }


def render_index_md(index: dict) -> str:
    independent = index["independent_expectations"]
    lines = [
        "# T6 准备阶段：现有验证证据索引",
        "",
        f"> {index['notice']}",
        "",
        f"- **独立预期条目合计：{independent['total']} 条**"
        f"（其中核算断言 {independent['calc_scenarios_total']} 条 + 其它来源 {len(independent['rows'])} 条）；"
        "**这不是「独立场景数」**——核算部分是按**断言**登记的，去重后的函数级统计见下一节；",
        f"- 测试函数级情景（含名称索引）：**{index['scenario_count']}** 条"
        f"（函数级预期说明 {index['scenarios_with_function_expectation']} 条；"
        f"退回模块级说明 {index['scenarios_with_module_expectation']} 条；"
        f"两处都无说明 {index['scenarios_without_expectation_note']} 条）"
        "——**测试名称本身不算独立预期**，只作定位索引；",
        f"- 四个基线小案例 + 第 5 仅返程扩展：{len(index['small_cases'])} 条",
        f"- 离线脚本入口：{len(index['scripts'])} 个",
        f"- 编排侧独立探针：{len(index['probes'])} 个",
        "",
        "## 独立预期清单（关键核算情景）",
        "",
        f"{independent['note']}",
        "",
        f"来源分布：{json.dumps(independent['by_source'], ensure_ascii=False)}",
        "",
        "### 核算情景（来自已有测试的手写断言，含断言行号）",
        "",
        f"{independent['calc_summary']['note']}",
        "",
        "**准确计数**（不把断言数当独立情景数）：",
        "",
        f"- 已索引断言：**{independent['calc_summary']['indexed_assertions']}** 条；",
        f"- 有已索引断言的测试函数：**{independent['calc_summary']['functions_with_indexed_assertions']}** 个，"
        f"其中**核算用例 {independent['calc_summary']['functions_using_calculator']} 个**、"
        f"夹具/适配器辅助测试 {independent['calc_summary']['fixture_helper_functions']} 个；",
        f"- 这 5 个模块测试函数里的全部断言：{independent['calc_summary']['assertions_total_in_modules']} 条，"
        f"其中**未被索引** {independent['calc_summary']['assertions_not_indexed']} 条"
        "（期望值不是字面量/人工常量，未登记）——**本索引不是全部断言的完整提取**；",
        f"- 覆盖模块：{'、'.join(f'`{name}`' for name in independent['calc_summary']['modules'])}。",
        "",
        "| 情景 ID | 人工独立预期 / 具体违规结果 | 类型 | 核算用例 | 测试函数 | 断言行 | 可运行定位 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in independent["calc_scenarios"]:
        lines.append(
            f"| {row['id']} | {row['expectation']} | {row['kind']} | "
            f"{'是' if row.get('uses_calculator') else '否（夹具辅助）'} | `{row['test']}` | "
            f"`{row['entry']}` | `{row['command']}` |"
        )
    lines += [
        "",
        "### 其它独立预期来源",
        "",
        "| 编号 | 情景 | 独立预期 | 来源 | 定位 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for row in independent["rows"]:
        expectation = row["expectation"] or "（该来源未提供预期文本，仅有编号与情景名）"
        lines.append(
            f"| {row['id']} | {row['title']} | {expectation} | {row['source']} | `{row['entry']}` |"
        )
    lines += [
        "",
        "## A01—A14 定位结果",
        "",
        "| 编号 | 情景 | 定位方式 | 证据 |",
        "| --- | --- | --- | --- |",
    ]
    for row in index["a_codes"]:
        evidence = "、".join(row["evidence"]) if row["evidence"] else row["note"]
        lines.append(f"| {row['code']} | {row['title']} | {row['match_kind']} | {evidence} |")
    lines += ["", "## 四个基线小案例与仅返程扩展", "", "| 编号 | 入口 | 命令 | 独立预期 |", "| --- | --- | --- | --- |"]
    for row in index["small_cases"]:
        lines.append(f"| {row['id']} | {row['entry']} | `{row['command']}` | {row['expectation']} |")
    lines += ["", "## 离线脚本入口", "", "| 名称 | 路径 | 存在 | 命令 |", "| --- | --- | --- | --- |"]
    for row in index["scripts"]:
        lines.append(f"| {row['id']} | `{row['path']}` | {'是' if row['exists'] else '否'} | `{row['command']}` |")
    lines += ["", "## 编排侧独立探针（实现仓未改）", ""]
    for row in index["probes"]:
        lines.append(f"- `{row['path']}`")
    lines += [
        "",
        "## 测试函数级情景（前 60 条，完整清单见同名 JSON）",
        "",
        "| ID | 预期来源 | 独立预期 | 入口 |",
        "| --- | --- | --- | --- |",
    ]
    for row in index["scenarios"][:60]:
        expectation = row["expectation"] or "（无说明）"
        lines.append(f"| `{row['id']}` | {row['expectation_source']} | {expectation} | `{row['entry']}` |")
    lines.append("")
    return "\n".join(lines)


def write_index(out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    index = build_index()
    (out_dir / "证据索引.json").write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf8")
    (out_dir / "证据索引.md").write_text(render_index_md(index), encoding="utf8")
    return index


__all__ = [
    "A_CODES",
    "CALC_SCENARIO_MODULES",
    "ORCHESTRATION_ROOT",
    "ORCHESTRATION_VERIFY",
    "TEST_MODULES",
    "build_index",
    "calc_scenario_summary",
    "collect_a_codes",
    "collect_a_expectations",
    "collect_calc_scenarios",
    "collect_hand_calc",
    "collect_independent_expectations",
    "collect_probes",
    "collect_scenarios",
    "collect_scripts",
    "collect_small_cases",
    "render_index_md",
    "write_index",
]
