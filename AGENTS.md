# 项目维护复盘

修改业务流程、AI请求编排或页面交互前，以及交付这些改动前，阅读 [错误复盘与防回归](docs/错误复盘与防回归.md)，检查本轮触及的流程与验证缺口。新增独立验收失败时，把复现条件、根因、回归位置与实测结果追加到同一文档。

## Agent skills

### Issue tracker

GitHub Issues (`minkofg/duantu`, via the `gh` CLI). See `docs/agents/issue-tracker.md`.

### Triage labels

Default five canonical triage roles (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

single-context (one `GLOSSARY.md` at repo root and `docs/adr/`). See `docs/agents/domain.md`.
