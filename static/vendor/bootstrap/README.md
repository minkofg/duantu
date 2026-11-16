# 本地 Bootstrap 静态资源

本目录是**本地自带**的前端样式与脚本，页面不引用任何 CDN，断网时基本页面仍可正常显示与操作。

| 文件 | 版本 | 来源 | SHA256 |
| --- | --- | --- | --- |
| `bootstrap.min.css` | 5.3.3 | https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css | `3c8f27e6009ccfd710a905e6dcf12d0ee3c6f2ac7da05b0572d3e0d12e736fc8` |
| `bootstrap.bundle.min.js` | 5.3.3 | https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/js/bootstrap.bundle.min.js | `0833b2e9c3a26c258476c46266e6877fc75218625162e0460be9a3a098a61c6c` |
| `LICENSE` | 5.3.3 | https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/LICENSE | `8c14611ae41ac6fd543c13349f22188eb12c69b3e59105c5eca3925a8e4eca3e` |

- 上游项目：https://github.com/twbs/bootstrap
- 许可：MIT（见同目录 `LICENSE`，Copyright (c) 2011-2024 The Bootstrap Authors）
- 下载日期：2026-10-25；下载方式：`Invoke-WebRequest` 直接取官方分发包中的文件。
- 本项目只使用其样式与折叠导航等基础组件，未修改文件内容；本项目自有样式在 `static/app.css`。
