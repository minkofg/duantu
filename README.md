# 短途旅行规划系统

这里是从当前运行版本整理的独立项目目录。包含源码、当前数据库、AI/地图配置、运行依赖和正式实验资料；不包含旧交付包、独立QA报告、截图、历史日志和AI工具缓存。

## 打开与运行

1. 用 PyCharm 打开本文件所在目录，选择项目内 `.venv/Scripts/python.exe` 为解释器。
2. 选择“运行网站（本机演示）”，点击绿色三角；也可直接双击 `启动系统.cmd`。
3. 首页：http://127.0.0.1:8000/ ；管理端：http://127.0.0.1:8000/admin/ 。

如果原目录的网站仍占用8000端口，请先停止原服务；或者运行 `powershell -ExecutionPolicy Bypass -File .\start-local.ps1 -Port 8001`，使用 http://127.0.0.1:8001/ 。两个目录各用自己的数据库，不会同步后续修改。

本目录保留当前本机API配置和账号数据，AI助手无需重新接入。Python/Node依赖一并保留，版本声明与锁文件位于根目录；浏览器测试使用本机Edge。

## 地图配置与切换

用户可在地图右上角选择高德或百度。登录用户的选择跟随账号，未登录时仅由当前浏览器记住；定位、标记和导航入口跟随所选服务，路线时间与费用仍按现有资料核算。

- 高德沿用 `secrets/amap.json`。
- 百度使用 `secrets/baidu.json`：填写 JS API 的 `js_api_key`（AK），将 `map_enabled` 改为 `true`，并在供应商控制台配置实际访问域名。也可用 `BAIDU_MAP_CONFIG_PATH` 指定本机配置文件。
- 保存配置后刷新页面。未配置或加载异常时显示本地底图，不自动切换供应商。
- 管理端总览分别显示两家的配置与最近检测结果；点击“检测连接”才会加载官方地图并记录本浏览器的检测时间。已配置不代表已经在线。

## 目录说明

| 目录 | 用途 |
| --- | --- |
| `config` | Django设置、总路由、启动 |
| `accounts`、`catalog`、`planning` | 账号、景点、AI助手与行程 |
| `execution`、`sharing`、`maps` | 行程执行、公开分享、地图 |
| `aiadapter`、`routesearch`、`tripcalc` | AI接入、路线搜索、统一核算 |
| `templates`、`static` | 页面与前端资源 |
| `data`、`docs`、`experiments` | 景点数据、项目规范、正式实验及回查资料 |
| `tests`、`tools` | 项目测试源码和维护工具 |
| `secrets` | 当前本机运行配置 |
| `.venv`、`node_modules` | 已安装的运行和浏览器测试依赖 |

`db.sqlite3` 是整理时刻的一致性数据库副本。运行后产生的 `.local-run` 是新日志，不包含旧目录的历史产物。

维护前阅读 `docs/错误复盘与防回归.md`。基本检查：`.venv\Scripts\python.exe manage.py check`。
