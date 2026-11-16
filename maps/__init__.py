"""地图应用：高德配置读取、同源服务代理、定位适配与许可闸门。

设计约束（与派发一致）：
- 私有凭据（`web_service_key`、`js_security_code`）只在服务端使用，**不出现在**
  页面、脚本、日志、异常或响应里；只有官方 SDK 必需的 `js_api_key` 允许出现在脚本 URL；
- 服务端配置**只读**：本应用从不写回配置文件；
- 地图数据只用于在线显示：应用不把供应商返回写进数据库、JSON 快照、会话或浏览器存储。
"""

from __future__ import annotations

default_app_config = "maps.apps.MapsConfig"
