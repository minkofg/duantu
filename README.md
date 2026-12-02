# 短途旅行规划系统

基于 Django 5.2 + SQLite 开发的短途旅行规划与执行系统，集成对话式 AI 行程助手、路线搜索与统一费用/时间核算、高德/百度双地图切换、行程执行追踪与公开路线分享。

## 效果预览

**首页与行程入口**

![短途旅行规划系统首页](docs/preview/home.png)

**景点目录与开放规则**

![发现景点与开放规则](docs/preview/catalog-preview.png)

## 核心特性

- **AI 行程助手（DeepSeek）**：支持多轮自然语言需求解析、跨日行程草稿、预约时段识别与增量调整；模型负责意图解析与工具调用，行程合法性、预算与时间窗由 Python 业务层统一校验。
- **路线搜索与统一核算**：内置 `routesearch` 与 `tripcalc` 模块，结合景点开放时间、闭馆规则与交通耗时统一核算行程可行性与费用。
- **高德 / 百度双地图适配**：支持右上角动态切换高德或百度地图；登录用户偏好跟随账号，未登录由浏览器记住；未配置密钥或加载异常时自动降级为本地底图。
- **行程执行、分享与管理端**：支持行程状态执行、公开路线只读分享，以及管理端日常运营概览、AI 预算面板与地图连通性检测。

## 技术栈

- **后端**：Python 3.13 / Django 5.2 LTS / SQLite
- **前端**：Django Templates / 原生 JavaScript（渐进增强局部更新）/ Bootstrap
- **外部集成**：DeepSeek API（服务端配置）、高德地图 JS API / 百度地图 JS API

## 目录结构

| 目录 | 说明 |
| --- | --- |
| `config/` | Django 全局配置、总路由与启动入口 |
| `accounts/`、`catalog/`、`planning/` | 用户账号、景点目录与开放规则、AI 行程助手与行程管理 |
| `execution/`、`sharing/`、`maps/` | 行程执行、公开只读分享、高德/百度双地图接入 |
| `aiadapter/`、`routesearch/`、`tripcalc/` | AI 模型适配、路线搜索与统一时间/费用核算 |
| `management/` | 管理端运营概览、AI 预算与地图检测 |
| `templates/`、`static/` | 前端模板与静态资源 |
| `data/`、`docs/`、`experiments/` | 景点数据、系统设计规格与 ADR、路线算法实验 |
| `tests/`、`tools/` | 自动化测试与维护脚本 |

## 本地运行

### 1. 环境准备

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 2. 配置密钥（可选）

密钥文件存放在 `secrets/` 目录（已被 `.gitignore` 忽略，不入库）：

- **AI 助手**：配置环境变量或 `secrets/deepseek.json`
- **高德地图**：配置 `secrets/amap.json`
- **百度地图**：配置 `secrets/baidu.json`（填写 JS API `js_api_key` 并将 `map_enabled` 设为 `true`，同时在控制台添加访问域名）

未配置地图或 AI 密钥时，系统仍可正常启动，地图自动降级为本地底图。

### 3. 启动服务

Windows 下可直接双击 `启动系统.cmd`，或使用命令行：

```powershell
# 默认 8000 端口
powershell -ExecutionPolicy Bypass -File .\start-local.ps1

# 指定其他端口
powershell -ExecutionPolicy Bypass -File .\start-local.ps1 -Port 8001
```

启动后访问：
- 首页：`http://127.0.0.1:8000/`
- 管理端：`http://127.0.0.1:8000/admin/`

## 验证与测试

```powershell
# Django 系统检查
.\.venv\Scripts\python.exe manage.py check

# 运行单元测试
.\.venv\Scripts\python.exe manage.py test
```
