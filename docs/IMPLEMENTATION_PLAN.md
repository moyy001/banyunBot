# Telegram 频道无来源搬运系统：可实施落地方案

## 0. 结论与实施口径

本系统采用单体异步服务起步，进程内同时运行两个 Telegram 客户端：

1. **MTProto 用户账号客户端（Telethon）**：读取来源、追历史、接实时事件、主动回查相册、无来源发送到目标。
2. **管理 Bot 客户端（aiogram）**：只处理管理员交互、任务/规则配置、提醒和状态展示。

两者共享 PostgreSQL 领域数据，但职责严格分离。实际内容始终由用户账号发送，避免相册被 Bot 与用户账号拆开，也避免 Telegram 的“转发自”来源标记。

MVP 以 **Linux + Docker Compose + PostgreSQL + 单应用副本** 为交付形态。单副本是有意约束：它让任务级严格顺序可由进程锁清晰保证。需要横向扩容时，再引入 durable queue 和分布式锁。

---

## 1. 范围、目标与明确边界

### 1.1 目标

- 独立维护 `A -> B`、`C -> D`、`D -> F` 等任务；每个任务拥有自己的起点、规则、状态、计数和失败队列。
- 从用户指定的来源消息开始，**包含起点本身**，有序追到创建时的高水位，再无缝转实时。
- 链接落在相册任意成员时，创建前主动查出 `grouped_id` 全组并将起点归一到成员最小 `message_id`。
- 文字、媒体、文件、视频和相册均以新消息形式发到目标，不使用 forward。
- 去重始终开启；历史重扫、重启、实时重复事件和显式补搬不会重复成功项。
- 图片命中只触发提醒；原图片和搬运动作不受修改。
- 最终失败保持可见、可追踪、可显式补搬。

### 1.2 不在同步范围

- 来源消息发送后的编辑。
- 来源消息发送后的删除。
- 来源消息的浏览量、反应、评论线程、投票状态和转发统计。
- 多个来源汇总到一个逻辑流水线；每条映射都作为独立任务。
- 默认横向多副本工作进程。

### 1.3 “无来源”的准确含义

系统调用用户账号的 `send_message` / `send_file` 创建新消息，不调用 Telegram forward。目标消息因此不携带 `forward_from` / `forward_from_chat` 来源头。内容本身原有的水印、署名、链接不会自动消失；只按显式文字替换规则处理文字，图片不改。

---

## 2. 系统架构

```text
                         ┌───────────────────────────┐
管理员私聊 ────────────>│ aiogram 管理 Bot          │
                         │ 首页 / FSM / 提醒 / 状态   │
                         └─────────────┬─────────────┘
                                       │ application service
                                       v
┌──────────────┐             ┌───────────────────────────┐
│ 来源频道 A/C │── MTProto ─>│ Relay Supervisor          │
└──────────────┘             │ 任务注册 / 历史-实时衔接   │
                              └─────────────┬─────────────┘
                                            │ task queue
                      ┌─────────────────────┼────────────────────┐
                      v                     v                    v
                 ┌─────────┐          ┌─────────┐          ┌─────────┐
                 │Task A→B │          │Task C→D │          │Task D→F │
                 │顺序锁   │          │顺序锁   │          │顺序锁   │
                 └────┬────┘          └────┬────┘          └────┬────┘
                      └─────────────────────┼────────────────────┘
                                            v
                              ┌───────────────────────────┐
                              │ Batch Processor           │
                              │ 去重→规则→检测→发送→状态   │
                              └──────┬─────────────┬──────┘
                                     │             │
                                     v             v
                               PostgreSQL     目标频道 B/D/F
                               状态/规则/审计   用户账号发送
```

### 2.1 运行单元

- `Bot UI`：仅接受白名单管理员的 update。
- `TelegramGateway`：封装 Telethon，屏蔽链接解析、权限探测、历史迭代、相册查找、媒体引用发送和 FloodWait 差异。
- `RelaySupervisor`：为每个任务建立独立 runtime；处理高水位、实时缓冲、追历史、catch-up 和稳定运行。
- `BatchAssembler`：普通消息变单成员批次；相册执行 settle、主动回查和二次校验。
- `BatchProcessor`：持久化占位、文字替换、图片检测、发送、重试、成功/失败状态落库。
- `Notifier`：根据任务设置发到 Bot 私聊、提醒频道或两者。
- `Maintenance`：日志清理、过期 FSM 清理、备份、日计数翻转、stale processing 恢复。

### 2.2 数据流原则

- Telegram 事件不是事实完成记录，PostgreSQL 才是。
- 成功去重键为 `task_id + source_chat_id + source_message_id`；任务维度必须保留，否则同一来源发往不同目标会互相错误去重。
- 相册既记录整体，也记录每个成员；只有全组发送成功，所有成员才一起变为 `success`。
- `latest_processed_message_id` 是扫描游标和 UI 指标，不取代逐消息唯一键。

---

## 3. 模块拆分与职责

| 模块 | 主要职责 | 不承担的职责 |
|---|---|---|
| `config.py` | 环境配置、secret 类型、范围校验 | Bot 内修改 secret |
| `telegram_gateway.py` | MTProto、消息链接、历史、权限、发送、媒体内存读取 | 业务状态和重试决策 |
| `bot_ui.py` | 首页、任务页、添加流程、按钮交互 | 实际内容搬运 |
| `fsm_storage.py` | Bot 输入状态持久化和过期 | 长期任务状态 |
| `task_service.py` | 任务草稿、权限和循环校验、创建 | 消息发送 |
| `supervisor.py` | 高水位、buffer、catch-up、任务并行 | 规则具体算法 |
| `batching.py` | 相册聚合、顺序、二次校验 | 去重和目标发送 |
| `rules.py` | 普通/正则替换、优先级、大小写 | 图片内容修改 |
| `detectors.py` | OCR、QR、Logo 插件 | 阻断搬运 |
| `processing.py` | 去重、状态、检测、发送、重试 | Bot 配置交互 |
| `repositories.py` | SQL 查询与原子状态操作 | Telegram I/O |
| `notifier.py` | 提醒目标路由 | 失败状态判定 |
| `locks.py` | 单进程任务锁和相册锁 | 多副本一致性 |
| `startup.py` | 启动配置、DB、Session、任务权限自检 | 自动修改错误配置 |

---

## 4. 数据库 Schema

数据库使用 PostgreSQL 16。时间统一存 `timestamptz`，应用日志统一 UTC，UI 按 `TIMEZONE` 展示。

### 4.1 `relay_tasks`

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | bigint PK | 任务 ID |
| `source_chat_id` | bigint | Telegram 规范化来源 peer ID |
| `source_title` | varchar(255) | UI 快照名 |
| `target_chat_id` | bigint | 目标 peer ID |
| `target_title` | varchar(255) | UI 快照名 |
| `start_message_id` | int | 管理员原始选择的消息 |
| `normalized_start_message_id` | int | 相册归一后的真正起点 |
| `high_water_message_id` | int nullable | 最近一次追赶高水位 |
| `latest_processed_message_id` | int nullable | 最新完成扫描的来源 ID |
| `status` | enum-string | creating/backfilling/catching_up/running/paused/error/deleting |
| `paused` | bool | 快速筛选位 |
| `failure_count` | int | 可缓存；权威数来自 processing_items 查询 |
| `today_success_count` | int | 当日成功计数缓存 |
| `stats_day` | timestamptz | 计数所属日期 |
| `version` | int | 乐观并发版本预留 |
| `created_at/updated_at` | timestamptz | 审计时间 |

约束：

- `UNIQUE(source_chat_id, target_chat_id)` 防止完全重复任务。
- `CHECK(source_chat_id <> target_chat_id)` 防止直接自环。
- 创建服务基于全映射图再检查间接环，例如 `A->B, B->C, C->A`。

### 4.2 `processing_items`

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | bigint PK | 处理项 ID |
| `task_id` | FK | 所属任务 |
| `source_chat_id` | bigint | 来源频道 |
| `source_message_id` | int | 来源消息 |
| `grouped_id` | bigint nullable | 相册组 |
| `status` | enum-string | pending/processing/success/failed |
| `attempt_count` | int | 实际发送尝试数 |
| `retry_requested` | bool | 管理员显式补搬标记 |
| `next_retry_at` | timestamptz nullable | 自动重试调度预留 |
| `target_message_ids` | jsonb nullable | 成功后的目标消息 ID 列表 |
| `error_code/error_detail` | varchar/text | 最后错误 |
| `processing_started_at/completed_at` | timestamptz | 状态时间 |

核心唯一键：`UNIQUE(task_id, source_chat_id, source_message_id)`。

显式补搬不会直接把 failed 当成功，也不会绕过唯一键；它设置 `retry_requested=true`。重扫到该消息时，处理器只对“全批次成员均 failed 且均明确请求重试”的批次重新占位。

### 4.3 `albums`

- 唯一键：`task_id + source_chat_id + grouped_id`。
- 保存 `member_message_ids`、首尾 ID、成员数、`complete` 和异常详情。
- `processing_items` 仍逐成员存在；`albums` 是组级事实和诊断记录。

### 4.4 规则与提醒

- `text_rules`：`kind`、`pattern`、`replacement`、`ignore_case`、`enabled`、`priority`。任务内 priority 唯一。
- `detector_rules`：`detector=ocr|qr|logo`、`pattern`、`options jsonb`、`enabled`。
- `notification_settings`：`mode=private|channel|both`、私聊管理员、提醒频道和事件开关。

### 4.5 证据与管理状态

- `detection_events`：命中的检测器、规则、详情、消息 ID 和提醒结果。
- `run_logs`：可供 Bot 查询的结构化事件摘要；详细进程日志同时写 stdout。
- `audit_logs`：管理员、动作、对象、before/after，不记录 secrets。
- `bot_conversations`：管理 FSM 状态、临时 payload、过期时间。

### 4.6 索引

- `relay_tasks(status)`、`relay_tasks(source_chat_id)`。
- `processing_items(task_id,status)`。
- `processing_items(status,next_retry_at)`。
- `run_logs(task_id,created_at)`。
- `detection_events(task_id,created_at)`。

---

## 5. 状态机

### 5.1 任务状态机

```text
creating
   │ 创建成功 + 权限通过
   v
backfilling ─────异常────> error
   │ 到创建高水位             │ 恢复/重试
   v                         │
catching_up ────异常─────────┘
   │ 二次高水位完成 + buffer 排空
   v
running <────恢复──── paused
   │                    ^
   └──────暂停──────────┘

任意非删除态 ──删除确认──> deleting ──事务删除──> removed
```

暂停发生时：停止接收该任务的新队列项，取消 worker；数据库成功项保留。恢复时从归一起点重扫，唯一键快速跳过成功项，因此不会重复发送。

### 5.2 消息/相册状态机

```text
未记录
  │ reserve（唯一键）
  v
pending
  │ 获取任务顺序锁
  v
processing ──成功──> success（终态，默认永不重发）
  │
  ├─ FloodWait ─等待秒数+1─> processing
  ├─ 可重试错误 ─退避──────> processing
  └─ 尝试耗尽──────────────> failed
                                  │ 管理员补搬
                                  v
                         retry_requested=true
                                  │ 历史重扫重新占位
                                  └────────> processing
```

进程崩溃可能留下 `processing`。维护任务在启动时将超过阈值（如 15 分钟）的 stale processing 恢复为 `pending`/重试请求，并保留异常审计；这是 MVP 收尾必须接上的恢复动作。

---

## 6. 普通消息处理流程

1. Supervisor 按来源 chat ID 路由到所有独立任务 runtime。
2. 任务暂停则忽略实时入队；恢复时由历史扫描补齐。
3. 获取任务顺序锁。
4. 普通消息形成单成员 `MessageBatch`。
5. 以每个来源消息 ID 查询/写入持久化去重项。
6. 已成功、已占用或未请求补搬的 failed 项直接跳过。
7. 按 priority 应用文字规则：只修改 `message` 或 `caption` 字符串。
8. 图片媒体按任务规则进入检测流水线；命中先记库并提醒。
9. 用户账号调用 send 创建新消息；媒体优先复用 Telegram InputMedia 文件引用，不 forward、不为搬运落盘。
10. 目标返回消息 ID 后，事务性标记 success 并更新任务游标/计数。
11. 失败按策略重试；耗尽后标记 failed，游标可继续前进，后续消息继续处理。

注意：`latest_processed_message_id` 前进表示“该 ID 已有明确处理结论”，不是“它一定成功”。失败页仍以 `processing_items.status=failed` 为准。

---

## 7. 相册处理流程

### 7.1 添加任务时

1. 解析消息链接并读取指定消息。
2. 若 `grouped_id` 为空，起点保持不变。
3. 若存在 `grouped_id`，围绕该消息 ID 主动查询相邻窗口，筛出同 grouped_id 成员。
4. 以最小 message ID 作为 `normalized_start_message_id`。
5. UI 明确展示“原选择 ID / 归一起点 ID / 相册成员数”。

### 7.2 历史阶段

- Telethon 以 message ID 正序迭代。
- 流式分组器只保留当前相册，遇到下一普通消息或新 grouped_id 就输出上一组。
- 组内按 message ID 升序发送，避免一次性把整个历史加载进内存。

### 7.3 实时阶段

1. 收到任意相册成员事件后获取 `(task_id, grouped_id)` 相册锁。
2. 等待 `ALBUM_SETTLE_MS`，允许 Telegram 事件到齐。
3. 围绕触发成员主动回查整组。
4. 再等待 `ALBUM_RECHECK_MS` 后二次回查。
5. 两次成员 ID 相同：按该列表处理。
6. 两次不一致或为空：记录 anomaly 并提醒，使用第二次结果；第二次为空时退到第一次，再为空时至少搬运触发成员。
7. 后续成员事件因持久化唯一键被整组跳过。

### 7.4 原子语义

- 发送前为所有成员建立 processing item。
- 目标发送返回完整目标 ID 列表后，全组一起 success。
- 任一发送异常时，全组一起进入重试/failed。
- 目标响应成员数与来源不符时视为异常，不把该组误记 success。

---

## 8. 历史到实时的无缝衔接

采用“**先装监听、再取双高水位、期间缓冲**”算法：

1. 进程连接用户 Session。
2. 安装一个全局 `NewMessage` handler。
3. 为任务建 runtime，模式为 `buffering`。
4. 读取第一次高水位 `H1=latest_message_id`。
5. 从归一起点正序处理到 H1（包含两端）。这期间实时事件进入内存 buffer。
6. 再读取 `H2`，主动历史查询 `H1+1..H2`，弥补断线、handler 延迟等情况。
7. 从 buffer 去重取出 `message_id > H2` 的事件并排序。
8. 同一事件循环 tick 内清空 buffer 并切换 `running`；这一步中间不 await，因此事件只会落在快照或 running queue 之一。
9. 把快照按 ID 放入该任务队列，随后实时事件直接入队。
10. 数据库唯一键作为最终兜底。

崩溃恢复时不依赖内存 buffer；重新从起点或安全游标重扫，成功项由唯一键过滤，failed 项保留。

### 8.1 可选任务模式

- `history_and_live`：从链接归一起点追历史，再经双高水位切换实时；
- `history_only`：只处理第一次高水位以内的历史，完成后写入 `completed` 并自动停止；
- `live_only`：首次启动把当前高水位写成持久化基线，不发送更老内容；此后重启仍从该基线安全补齐停机期间消息。

### 8.2 历史时间轴节奏

默认 `source_interval` 原速模式不连续灌入历史，而是把源频道时间轴整体平移到目标：

```text
delay(n) = source_time(n) - source_time(n-1)
target_due(n) = actual_target_time(n-1) + delay(n)
remaining = max(0, target_due(n) - now)
```

普通消息或整组相册是一个 batch；相册只计算一次间隔。任务锁覆盖“等待 + 发送 + 落库”，保证同任务顺序；等待使用可中断的 `asyncio.Event`/timeout，不占线程，也不阻塞其他任务。每批完成后持久化：

- `history_last_source_time`：上一批在源频道的实际时间；
- `history_last_target_time`：上一批在目标侧完成尝试的实际时间。

进程在长等待期间重启时，用这两个锚点重算 `remaining`，因此只等待剩余时间。任务也支持压缩倍率、最小/最大等待、固定间隔和立即发送；原速模式以 `speed_factor=1, min=0, max=0` 表示无上限精确保留。

---

## 9. 文字替换

### 9.1 普通替换

- 默认不区分大小写。
- pattern 按字面量处理，内部 `re.escape`，避免用户误写正则符号。
- 使用回调作为 replacement，避免普通规则中的 `\\1` 被误解释。

### 9.2 正则替换

- 单独的规则类型和 UI 页面。
- 保存前编译验证；坏正则不入库。
- 支持 capture group。
- V1 增加超时/复杂度保护，防止灾难性回溯。

### 9.3 顺序

- 按 priority 从小到大稳定执行。
- 后一条规则看到前一条规则的结果。
- “测试替换”页面显示原文、结果和逐规则命中，不触碰真实消息。

### 9.4 文本实体

替换可能改变 Telegram entity 偏移。MVP 建议在发生替换后以普通文本/Markdown 重建，不盲目复用旧 offsets；未发生替换的消息可保留安全实体。自定义 emoji、嵌套实体和复杂格式需单独联调。

---

## 10. 图片检测流水线

```text
Telegram media ref
    │ 仅检测需要时读取 bytes
    v
大小/MIME/像素预检
    ├── OCR：文字、@用户名、域名（默认忽略大小写）
    ├── QR：解码文本，再匹配指定值；空规则可表示任意二维码
    └── Logo：MVP ORB 模板；V1 可换 ONNX embedding
    │
    v
DetectionHit 落库 ──> Bot 私聊 / 提醒频道 / 两者
    │
    └── 原媒体引用继续正常发送，图片不修改
```

### 10.1 资源控制

- 默认仅处理图片 MIME。
- 设置最大字节数、最大像素、单图检测超时和每任务并发上限。
- OCR、OpenCV 放入线程池，避免阻塞 asyncio 事件循环。
- 临时数据写入专用 `TEMP_DIR` 时使用随机名、0600 权限、finally 删除；优先 BytesIO。
- 检测失败记 `image_detection_failed`，不阻断搬运。

### 10.2 检测准确率

- OCR 受语言包、压缩、旋转、背景影响；规则页需提供测试图片功能。
- 域名匹配应同时做 Unicode/IDNA 归一和边界判断，防止子串误报。
- Logo ORB 适用于尺寸/旋转变化有限的平面图案；复杂场景 V1 用经过校准的视觉 embedding，并为每模板配置阈值。

---

## 11. 管理 Bot UI 状态流

### 11.1 首页

```text
首页
├─ 添加搬运
├─ 搬运任务
├─ 全局设置
└─ 运行状态
```

### 11.2 添加搬运

```text
点击“添加搬运”
  -> waiting_start_link
用户发来源消息链接
  -> 解析频道/消息
  -> 相册主动回查并归一起点
  -> 来源读取权限校验
  -> 展示可写目标频道按钮
管理员选择目标
  -> 目标发消息/媒体权限校验
  -> 重复映射和循环图校验
  -> 保存 relay_task + notification_setting
  -> Supervisor 动态激活任务
  -> 返回任务页
```

### 11.3 任务卡片

展示：

- 来源标题/ID → 目标标题/ID。
- `status`、是否暂停。
- 原始起点和相册归一起点。
- 最新处理 ID、高水位。
- 今日成功数、当前 failed 数。

入口：

- 搬运规则。
- 文字替换：普通规则、正则规则、优先级、启停、测试。
- 图片检测：OCR/二维码/Logo、阈值、测试。
- 提醒设置：私聊/频道/两者、测试提醒。
- 起点与补搬：查看起点、失败项、指定范围补搬。
- 运行记录：按时间、消息 ID、结果筛选。
- 暂停/恢复。
- 删除：二次确认。

每个编辑流程统一采用“按钮 → 只输入必要内容 → 校验 → 保存 → 返回当前任务页”。取消和超时均清除 FSM，不写半成品。

### 11.4 全局设置

- 日志保留天数。
- 备份/导出与导入入口。
- 默认提醒位置。
- 并发和检测默认值。
- 密钥仅显示“已配置/缺失”，永不显示内容。
- 去重没有开关。

### 11.5 失败任务页

- 按任务、错误类型、时间筛选。
- 显示来源消息链接、attempt_count、最后错误。
- 支持单条、相册整组、选中项或任务全部补搬。
- success 项不出现在补搬候选中；强制重发应作为另一个明确的高级动作并产生审计记录，MVP 不开放。

---

## 12. 并发与锁策略

### 12.1 单副本 MVP

- 每个任务一个 runtime 和 worker。
- `task_lock[task_id]`：同一任务的历史批次、实时批次和补搬严格串行。
- `album_lock[(task_id,grouped_id)]`：防止多个成员事件同时主动回查/发送整组。
- `Semaphore(MAX_TASK_CONCURRENCY)`：限制同时 backfill 的任务数。
- 不同任务拥有不同锁，可并行，即使来源频道相同也互不共享完成状态。
- PostgreSQL 唯一键兜底进程重启和重复事件。

### 12.2 锁顺序

统一按：`task lock -> album lock -> DB transaction`。代码中不允许反向获取，避免死锁。数据库事务不跨长时间 Telegram 网络调用；发送前后使用短事务状态切换。

### 12.3 多副本 V1+

升级条件：吞吐量或高可用确实需要多个 worker。

- 事件先写 durable inbox（PostgreSQL/Redis Streams/NATS JetStream）。
- 消费分区键使用 task_id，确保一个任务落到一个有序分区。
- task lock 改 PostgreSQL advisory lock 或带 fencing token 的 Redis lock。
- processing claim 使用 `SELECT ... FOR UPDATE SKIP LOCKED` / 原子 upsert。
- Supervisor leader 选举与 Telegram Session 单活；同一个用户 Session 不在多个副本抢收。

---

## 13. 错误、FloodWait 与重试策略

### 13.1 错误分类

| 分类 | 例子 | 行为 |
|---|---|---|
| FloodWait | Telegram 明确返回等待秒数 | 等待 `seconds+1` 后原位继续 |
| 瞬时网络 | timeout、connection reset | 指数退避 + jitter |
| 文件引用 | FILE_REFERENCE_EXPIRED | 重新读取来源消息刷新引用，再试一次 |
| 权限 | CHAT_WRITE_FORBIDDEN | 快速失败、提醒，任务可转 error |
| 内容限制 | protected content、不可复用媒体 | failed + 明确错误，不误记完成 |
| 规则错误 | 坏正则 | 保存前阻止 |
| 检测错误 | OCR/QR/Logo 异常 | 记录提醒，继续搬运 |
| DB 错误 | 连接中断/死锁 | 短事务重试，网络发送结果需防“双发不确定性” |

### 13.2 退避

默认尝试 5 次：`base * 2^(attempt-1) + 0~20% jitter`，封顶 `RETRY_MAX_SECONDS`。FloodWait 使用 Telegram 的精确秒数，不与普通退避叠加。

### 13.3 不确定发送结果

最难的边界是“Telegram 已接受消息，但客户端在收到目标 message ID 前断线”。数据库仍为 processing，盲重试可能重复。V1 应：

1. 发送前生成短期 correlation marker（仅内部可识别时）。
2. 断线后先查询目标频道最近消息，以内容指纹、媒体 ID、时间窗核对。
3. 核对成功则回填 success；不确定则进入 `failed/needs_review`，不自动盲发。

MVP 骨架已保留 processing 和目标 ID 字段；上线前必须把该故障注入用例跑通。

---

## 14. 认证、授权与安全

### 14.1 身份模型

| 身份 | 能力 |
|---|---|
| 非管理员 Telegram 用户 | 所有管理 update 静默丢弃 |
| 白名单管理员 | 查看、创建、修改、暂停、补搬、删除、备份 |
| MTProto 用户 Session | 来源读取、目标发送 |
| Bot Token | 管理交互和提醒，不发送搬运内容 |

当前只有 admin 一种管理角色。多人细分权限时，再增加 RBAC，不把来源频道权限等同于管理权限。

### 14.2 授权矩阵

| 操作 | 非管理员 | 管理员 | 额外对象校验 |
|---|---:|---:|---|
| 首页/任务状态 | 拒绝 | 允许 | task 存在 |
| 创建任务 | 拒绝 | 允许 | 来源可读、目标可发、无环 |
| 改规则 | 拒绝 | 允许 | task 存在、规则可编译 |
| 暂停/恢复 | 拒绝 | 允许 | task 存在、状态转换合法 |
| 补搬 | 拒绝 | 允许 | 仅 failed/明确范围 |
| 删除 | 拒绝 | 允许 | 二次确认 |
| 导入备份 | 拒绝 | 允许 | 文件签名/格式/版本/大小校验 |

### 14.3 Secret 管理

- `API_ID` 可作为普通配置；`API_HASH`、Bot Token、StringSession 作为 secret。
- `.env` 只用于本地/小型部署，权限 0600，不提交 Git。
- 生产优先 Docker secrets、systemd credentials、Vault/云 Secret Manager。
- Bot 页面和日志只输出 `<configured>`，异常对象也要经过脱敏。
- Session 代表完整用户账号能力，应独立账号、最小频道成员关系、开启 Telegram 2FA、限制宿主访问。
- 备份默认不包含 `.env` 和 Session。

### 14.4 启动自检

硬失败项：

- 必需配置缺失或格式错误。
- 管理员白名单为空。
- 数据库连接/迁移失败。
- 用户 Session 未授权。
- 任一 active 任务来源不可读或目标不可发文字/媒体。
- 映射图存在环。
- 临时/备份目录不可用。

软告警项：OCR 引擎缺语言包、Logo 模板未加载、提醒频道不可用。软告警应出现在运行状态页。

---

## 15. 项目目录

```text
telegram-channel-relay/
├─ README.md
├─ pyproject.toml
├─ .env.example
├─ Dockerfile
├─ compose.yaml
├─ alembic.ini
├─ migrations/
│  ├─ env.py
│  └─ versions/0001_initial.py
├─ docs/
│  └─ IMPLEMENTATION_PLAN.md
├─ scripts/
│  ├─ backup.sh
│  └─ restore.sh
├─ src/relay/
│  ├─ main.py                 # composition root
│  ├─ config.py               # typed config
│  ├─ domain.py               # enums/value objects
│  ├─ contracts.py            # gateway/detector/notifier ports
│  ├─ db.py / models.py       # persistence
│  ├─ repositories.py
│  ├─ security.py
│  ├─ startup.py
│  ├─ task_service.py
│  ├─ telegram_gateway.py
│  ├─ batching.py
│  ├─ rules.py
│  ├─ detectors.py
│  ├─ processing.py
│  ├─ locks.py
│  ├─ supervisor.py
│  ├─ notifier.py
│  ├─ fsm_storage.py
│  └─ bot_ui.py
└─ tests/
   ├─ test_domain.py
   ├─ test_rules.py
   └─ test_security.py
```

---

## 16. 技术栈建议

| 层 | 选择 | 原因 |
|---|---|---|
| 语言 | Python 3.12 | Telegram 异步生态成熟，开发速度快 |
| MTProto | Telethon 1.x | 用户 Session、事件、历史和媒体支持成熟 |
| Bot | aiogram 3.x | asyncio 原生、Router/FSM 清晰 |
| DB | PostgreSQL 16 | 唯一约束、JSONB、事务、advisory lock 升级空间 |
| ORM/迁移 | SQLAlchemy 2 async + Alembic | 显式 async 和可维护迁移 |
| 配置 | pydantic-settings | 类型/范围/secret 校验 |
| 日志 | structlog JSON | 容器采集和字段检索 |
| OCR | Tesseract adapter | MVP 易部署；中文按需装语言包 |
| QR | pyzbar/libzbar | 常见码识别稳定 |
| Logo | OpenCV ORB；V1 ONNX | 先低成本模板匹配，再升级模型 |
| 测试 | pytest + pytest-asyncio | 纯逻辑和异步适配器测试 |

不建议 MVP 引入 Kafka/Kubernetes/微服务。任务量和消息吞吐达到单进程瓶颈前，这些组件只会增加一致性和运维成本。

---

## 17. Docker/Linux 部署

### 17.1 主机建议

- Debian 12 / Ubuntu 24.04 LTS。
- 2 vCPU、4 GB RAM 起步；OCR/Logo 高并发时 4 vCPU、8 GB。
- 磁盘主要给 PostgreSQL、日志和备份；正常搬运不保存媒体。
- 主机时间启用 NTP。

### 17.2 流程

1. 在受控机器用同一 API_ID/API_HASH 生成 Telethon StringSession。
2. 创建 `.env` 或 secret 文件，权限 0600。
3. 设置独立强 PostgreSQL 密码，不沿用示例密码。
4. `docker compose build`。
5. `docker compose run --rm app alembic upgrade head`。
6. `docker compose up -d`。
7. 查看结构化日志和 Bot 运行状态。
8. 添加第一个测试频道任务，小样本通过后再接生产频道。

容器以 uid 10001 非 root 运行，`tini` 处理信号。应用保持一个副本。`stop_grace_period=45s` 让当前批次有机会收尾。

### 17.3 备份/恢复

- 每日 `pg_dump -Fc`，保留 7/30 天策略按业务设定。
- 备份文件包含任务、规则、状态和审计，不包含环境 secrets。
- 恢复先进入维护窗口，停止 app，校验 dump，恢复数据库，跑迁移，再启动。
- 导入前校验 schema 版本；生产导入必须先自动生成回滚备份。

### 17.4 可观测性

- stdout JSON 接 Loki/ELK/云日志。
- 健康指标：MTProto 连接、Bot polling、DB、active runtimes、队列深度、最老 pending、failed 数、FloodWait 总秒数、检测耗时。
- MVP 可先由 Bot “运行状态”展示；V1 增加 Prometheus `/metrics` 和独立 healthcheck。

---

## 18. MVP 到 V1 阶段

### Phase 0：账号与环境验证（0.5–1 天）

- 建测试来源/目标/提醒频道。
- 用户账号加入来源并成为目标管理员。
- 生成 StringSession，验证读取、发文字、发单图、发相册、发文件。
- 验证目标消息没有 forward 来源。

### MVP-1：核心搬运闭环（2–4 天）

- 初始迁移、任务 CRUD、白名单。
- 链接解析和相册起点归一。
- 历史正序、高水位、实时 buffer/catch-up。
- 普通消息和相册发送。
- 唯一键去重、状态机、任务顺序锁。
- FloodWait 和自动重试。

退出标准：在测试频道完成 1,000 条混合消息追历史转实时，零重复、顺序符合定义。

### MVP-2：管理与失败闭环（2–3 天）

- 完整任务卡片、暂停/恢复、删除。
- 普通/正则规则 CRUD 与测试。
- failed 页、单条/整组/全任务补搬。
- Bot 私聊/提醒频道/两者和测试提醒。
- 启动权限自检、循环检测、结构化运行记录。

### MVP-3：图片检测（2–4 天）

- OCR 指定文字、用户名、域名。
- QR 任意/指定内容。
- Logo 模板录入、测试和阈值。
- 资源限制、超时、命中证据和提醒。

### V1：可靠性与运维（3–6 天）

- stale processing 恢复。
- FILE_REFERENCE_EXPIRED 刷新来源引用。
- 不确定发送结果核对。
- 数据库备份/导入导出 Bot 页面。
- 日计数翻转、日志清理、FSM 清理。
- Prometheus 指标、健康检查、告警。
- 完整故障注入和 24–72 小时 soak test。

### V1.1：规模化（按实际指标触发）

- durable inbox、分区消费、分布式锁。
- Session 单活/leader election。
- 多副本 failover。

---

## 19. 测试清单

### 19.1 单元测试

- 普通替换默认忽略大小写。
- 普通 pattern 中的正则字符按字面量。
- 正则 capture group、优先级、禁用规则、空 caption。
- 坏正则拒绝。
- 消息批次和相册 message ID 排序。
- 混合 grouped_id 不被误认同一相册。
- 管理员/非管理员授权。
- secret 脱敏。
- 映射图直接环、间接环、无环。
- 指数退避上下限和 jitter 范围。
- OCR/QR/Logo 命中与不命中夹具。

### 19.2 数据库集成测试

- 相同任务/来源/消息并发 reserve 只有一个成功。
- 相同来源消息在不同任务可各成功一次。
- 相册所有成员一起成功/失败。
- 重启重扫 success 不再发送。
- failed 未补搬时不自动变成功。
- 显式 retry_requested 后仅该失败批次可重试。
- 级联删除规则、日志、处理项。
- 迁移从空库升级、降级测试。

### 19.3 Telegram 集成测试

- 公共频道链接和 `t.me/c/...` 私有链接。
- 起点是普通消息。
- 起点是相册第一、中间、最后成员，均归一到第一条。
- 纯文字、单图+caption、视频、文件、10 图相册、混合媒体相册。
- 来源在 backfill 时持续发新消息，转实时零漏、零重复。
- 同一来源两个独立目标任务。
- `A->B, B->C` 合法；再加 `C->A` 被拒绝。
- 来源无权、目标无发言权、权限中途撤销。
- FloodWait 模拟与真实小规模触发。
- 断网、Telegram 重连、PostgreSQL 短断。
- 编辑和删除来源后目标保持不动。
- 提醒三种模式。
- 受保护内容、过期引用、超大文件得到明确 failed。

### 19.4 相册故障注入

- 只收到 1 个成员事件，主动回查补全。
- 第一次回查少成员、第二次完整，触发异常提醒且按第二次正常发。
- 两次回查成员不同。
- 进程在相册发送前、发送中、发送后状态落库前崩溃。
- 相册成员重复事件并发到达。

### 19.5 UI 测试

- 非白名单 update 不产生数据变化。
- 每个按钮回到正确页面。
- 输入超时/取消不留半成品。
- 任务卡片各计数准确。
- 删除二次确认。
- Bot 页面不出现 API Hash、Token、Session。
- 测试替换不保存规则，保存后再次测试结果一致。

### 19.6 性能/稳定性

- 1,000/10,000 条历史追赶内存稳定。
- 8 个任务并行，单任务顺序不乱。
- OCR 开/关的吞吐和内存基线。
- 24–72 小时 soak，无持续队列增长、连接泄漏、临时文件残留。

---

## 20. 验收标准

1. 指定普通消息为起点时，该消息被包含，历史直到最新全部得到 success 或明确 failed 结论。
2. 指定相册任意成员为起点时，从该相册第一成员开始；目标为一组相册，顺序与来源 message ID 一致。
3. backfill 期间持续向来源发消息，切到实时后对比来源范围：零漏发、零重复成功发送。
4. 目标消息不含 Telegram forward 来源字段。
5. 重启、重复扫描、暂停恢复和未指定成功项的补搬均不重复发送 success 项。
6. 自动重试耗尽后状态为 failed、发送提醒、任务继续处理后续项；显式补搬成功后变 success。
7. 同一任务目标消息顺序与批次来源顺序一致；不同任务可同时前进。
8. FloodWait 按返回秒数等待后继续，不导致任务永久停止。
9. 普通和正则文字规则只影响正文/caption；默认普通规则忽略大小写；图片字节不改。
10. OCR/二维码/Logo 命中时在配置位置提醒，目标仍收到原图。
11. 编辑/删除来源不改变既有目标消息。
12. 非管理员不能查看或改变任务；任何 Bot 页面和日志都不回显 secrets。
13. 创建任务前确认来源可读、目标可发文字/媒体，循环映射被拒绝。
14. 日志、处理项和目标 ID 足以解释每次跳过、成功、失败和补搬。
15. Docker Compose 从空数据卷完成迁移并启动；备份可在隔离环境恢复并通过一致性检查。

---

## 21. 风险与边界

### 21.1 Telegram 平台限制

- 用户账号自动化受 Telegram ToS、账号风控和速率限制影响。FloodWait 是必须遵守的服务器信号。
- 来源启用 protected content 时，媒体引用复用可能受限。
- 文件引用会过期；应重新读取来源消息刷新，不默认落盘搬运。
- 账号被移出频道或目标权限撤销后任务会失败。
- Telegram 相册、caption 长度、文件大小和媒体类型有平台上限。

### 21.2 “不落盘搬运”的边界

- 主搬运链优先复用 MTProto InputMedia 引用，不下载到本地。
- 图片检测可把媒体读取为内存 bytes；大图可使用专用临时目录且立即清理。
- 若 Telegram 不接受引用复用，本系统按需求应明确 failed，而不是偷偷启用长期本地缓存。是否允许“小于阈值的纯内存下载再上传”应作为明确配置决策。

### 21.3 顺序定义

- 同一任务按来源 message ID/批次顺序调用发送。
- failed 不永久阻塞后续项；否则一个坏文件会让任务完全停摆。
- failed 后补搬会在目标出现得更晚，这是可靠性与绝对目标时间顺序之间的明确取舍。UI 需展示这一点。

### 21.4 文本和格式

- 替换会改变 entity offsets；复杂格式需要重建。
- 链接预览、网页卡片、投票和某些服务消息不一定能 1:1 重建。

### 21.5 单副本

- MVP 单副本没有即时进程级高可用，但由数据库去重支持安全重启。
- 直接把 app replicas 调成 2 会破坏任务锁与 Session 单活假设，部署文件因此固定 1。

---

## 22. 当前代码骨架与继续开发优先级

当前目录已经包含领域模型、数据库表、迁移、Telethon gateway、管理 Bot 基础页面、持久化 FSM、历史/实时 supervisor、相册装配、替换、检测、重试、Docker 和基础测试。

进入真实开发联调时，按以下顺序收口：

1. 用测试账号跑通 StringSession、自检和消息链接两种格式。
2. 校准 Telethon `InputMedia` 发送对照片、视频、文件、相册的兼容性；加入文件引用刷新。
3. 为相册目标返回数量加硬断言并持久化 `albums` 记录。
4. 接完任务页的规则/检测/提醒 CRUD，而不是只保留入口。
5. 完成 stale processing 与不确定发送结果恢复。
6. 接 daily stats、日志清理、备份导入导出 UI。
7. 扩充 PostgreSQL/Testcontainers 和 Telegram 沙盒集成测试。
8. 完成 soak test 后再接真实生产频道。

