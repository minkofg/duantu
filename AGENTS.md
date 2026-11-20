# 项目维护复盘

修改业务流程、AI请求编排或页面交互前，以及交付这些改动前，阅读 [错误复盘与防回归](docs/错误复盘与防回归.md)，检查本轮触及的流程与验证缺口。新增独立验收失败时，把复现条件、根因、回归位置与实测结果追加到同一文档。

## Agent skills

### Issue tracker

GitHub Issues (`minkofg/duantu`, via the `gh` CLI). See `docs/agents/issue-tracker.md`.

### Triage labels

Default five canonical triage roles (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

single-context (one `GLOSSARY.md` at repo root and `docs/adr/`). See `docs/agents/domain.md`.

## 运行环境

- Python 统一使用 `.venv\Scripts\python.exe`，不要用系统 Python。
- 技术栈、模块职责以 `docs/系统设计规格.md` 为准；术语以 `GLOSSARY.md` 为准。

## 核心不变量（任何任务都不得破坏）

- 纯展示/外围功能不得改变 `tripcalc` 核算、`routesearch` 适应度、`aiadapter` 提示词与字节预算。
- 前端隐藏不能替代后端登录、归属与管理员权限校验；私有行程/支出/对话不得进入公开副本。
- 资料版本不可变；`ReviewLog` 留痕、幂等键与 `expected_revision` 乐观锁不得绕过、伪造或清空。
- 业务边界或术语变化须同步 `GLOSSARY.md`（只写业务定义）；ADR 仅在"难逆转、缺上下文费解、真实权衡"同时满足时新增（见 `docs/adr/`）。

## 目录洁净

- 仓库内只留运行与交付所需文件。禁止写入或残留临时脚本、截图、日志、报告、草稿或多余 `.md`。
- 测试产生的临时目录（如 `experiments/artifacts/*_browser_staging/`）收尾必须删除；不得污染 `db.sqlite3` 演示数据。

## 交付前验证

1. `.venv\Scripts\python.exe manage.py check`
2. `.venv\Scripts\python.exe manage.py makemigrations --check --dry-run`
3. 受影响模块的自动化测试；涉及管理端时跑 `测试管理端.py`；涉及页面交互时做真实浏览器验证（1440px 与 390px）。
4. 清理临时产物，检查 `git status`，如实汇报每条命令及退出码。

## 按开工提示词执行时

- 先核对提示词中的基线 commit 与当前 `HEAD`；不一致或工作区有无关改动时，先报告再动手。
- 规格与代码冲突、或规格未覆盖时，停止并报告，不自行补设计。
- 回报：改动文件、验收清单逐条结果、命令与退出码、偏离规格之处。