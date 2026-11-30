---
status: accepted
---

# 增量工具协议、单一规划入口与渐进增强交互边界

## 背景与决策

为降低长会话下的工具协议字节开销、避免模型重复输出全量景点集合导致的遗漏或误删，同时保持规划入口与交互链路的稳定性，我们在单一裁决与统一草稿状态机之上确立以下协议与交互边界。

## 核心边界与权衡

1. **单一规划工具与增量集合协议**
   - 将规划更新收口为单一工具 `update_plan`，保留 `chat`（仅作问答与追问，不承载规划参数）、`find_places`、`find_trips`、`use_saved_places`、`adjust_remaining`、`open_publish_preview` 与内部 `batch` 组合。
   - 标量字段遵循“仅传变化项、省略保留、空串清空”；集合字段采用增量指令（`add_candidates` / `remove_candidates`、`add_must_visit` / `remove_must_visit`、`exclude_places` / `restore_places`、`confirm_reservations` / `cancel_reservations`），并提供显式全量重设字段 `replace_candidates` 用于“只去这几处”的明确重设。
   - 单日/跨日模式由 `DraftState` 状态机 `transition_draft` 单轨判定（显式 `trip_mode` 优先，其次由跨日字段与既有草稿推演），仅在已生成子行程上禁止切回跨日。
   - 压缩线上传输工具定义，由系统提示词统一承载共享字段说明，确保工具定义与上下文全请求字节数稳定低于 24,000 字节硬上限，同时保持 `aiadapter/` 与保守计费口径不变。

2. **语义裁决边界**
   - 语义理解以系统提示词约束下的模型增量提案为主，后端裁决层聚焦目录编号存在性、日历范围、状态机不变量、结构化待答槽位校验及必要的分句护栏，避免在视图层分散维护重复的规则判断。

3. **渐进增强异步交互边界**
   - 在 PRG、`draft_version` 乐观锁与 `request_key` 幂等回执保证稳态的前提下，助手交互采用渐进增强的异步提交方式：无脚本或请求异常时回退到标准表单 PRG，不引入独立的客户端状态真相源，也不在数据库事务内持有耗时的模型调用或路线搜索。
