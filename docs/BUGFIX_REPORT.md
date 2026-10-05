# 生产化测试与缺陷修复报告

日期：2026-08-30（Asia/Shanghai）

本轮不是只补部署文档，而是对核心发送链、数据库恢复、Bot UI、权限识别、安装器和构建链做了真实依赖回归。以下是已经复现并落地修正的主要问题。

## 1. 高优先级修复

### 1.1 FloodWait 错误消耗普通重试次数

旧行为把 Telegram 服务端要求的等待计入普通网络错误重试预算。连续 FloodWait 可能在实际发送尚未失败时提前进入 `failed`。

现行为在单次普通尝试内部等待 `seconds + 1` 后继续，同一次 FloodWait 不消耗普通错误预算。异步测试连续注入两个 FloodWait，再返回成功，验证只增加一次 processing attempt。

### 1.2 进程崩溃遗留 processing 项没有安全恢复入口

新增启动维护流程：超过 `STALE_PROCESSING_MINUTES` 的 `processing` 项会转为 `failed`，写入 `STALE_PROCESSING_RECOVERED`，并设置显式补搬请求。安全恢复游标会回到最早待补搬消息；已成功项仍被持久化去重跳过。

### 1.3 补搬游标会越过早期失败消息

任务已有较新 `latest_processed_message_id` 时，直接从 `latest + 1` 重跑会漏掉较早 failed。现在游标取“正常下一条”和“最早 retry_requested failed”中的较小值。历史重扫期间 success 项不会重复发送。

### 1.4 暂停通过取消任务可能截断正在发送的批次

改为批次安全边界暂停：运行时设置 `stop_requested`，不强制取消活跃发送；当前批次完成数据库落库后停止。应用整体退出仍通过 45 秒 Compose grace period 和有序资源关闭完成。

### 1.5 广播频道管理员权限被误判为不可发送

Telethon `ParticipantPermissions` 直接暴露 `post_messages`，旧逻辑错误地读取不存在的嵌套 `admin_rights`，导致非创建者管理员可能被排除。现已分别处理：

- 广播频道创建者/具备 `post_messages` 的管理员；
- 超级群管理员；
- 普通成员的默认禁言规则；
- 成员级文字和各种媒体限制；
- 已退出成员。

同时增加历史读取探针，避免仅凭本地 peer 缓存把已失去来源访问权误判为可读。

### 1.6 Bot 规则页按钮列表运行时结构错误

两处 `list.extend` 传入多个位置参数，实际打开“文字替换”或“图片检测”页面会抛出异常。严格类型检查定位后改为二维按钮行列表，并增加主键盘/路由导入门禁。

## 2. 数据与状态修复

- SQLite 测试环境的 BigInteger 自增主键改用方言变体，保证真实 ORM 集成测试可插入数据；PostgreSQL 仍使用 BIGINT。
- 初始迁移从运行时 `create_all` 改为冻结的显式 Alembic schema，支持审查、upgrade、downgrade 和 `alembic check`。
- 成功和失败都会原子更新消息状态、任务最新游标与失败计数；成功同时更新每日统计。
- 最终发送失败保持 `failed`，不记作完成；只有管理员显式点击补搬才设置 retry request。
- 启动时只恢复 active 状态任务；单任务权限异常只把该任务置为 `error`，不会拖垮其他映射。
- 循环映射仍是全局硬门禁，启动与新增任务均检查。

## 3. 管理和检测修复

- 完成任务卡片、文字规则增删和测试、OCR/二维码/Logo 规则、提醒模式和测试、失败补搬、处理记录、暂停/恢复与删除流程。
- 提醒读取任务级配置，支持私聊、提醒频道或两者，并对重复目的地去重。
- QR 规则 `*` / `<any>` 表示任意二维码；空规则集合不影响正常搬运。
- Logo 从管理员上传的真实模板文件加载，使用 ORB 特征匹配；模板目录使用独立持久卷并校验删除路径。
- OCR/二维码/Logo 异常只记录错误，不阻塞内容发送；命中只提醒、不修改图片。

## 4. 构建和运维修复

- 固定生产依赖版本，构建后执行 `pip check`。
- Docker 镜像使用非 root 用户、`tini`、只复制运行文件，并安装中文 OCR 与 zbar 运行库。
- Compose 增加数据库和应用健康检查、启动依赖、日志轮转、`no-new-privileges`、能力集清空和 45 秒优雅停止。
- 数据库健康检查改为读取容器自身的 `POSTGRES_USER` / `POSTGRES_DB`，允许手工部署修改默认值。
- 一键安装器避免覆盖已完成安装的数据库口令；中途失败重跑会复用已有强口令。
- 增加 doctor、logs、update、backup、restore、uninstall、test 脚本；备份附带 SHA-256，恢复前自动创建回滚点。
- 增加 GitHub Actions 门禁和 `.dockerignore`，防止 `.env`、Session、备份及缓存进入构建上下文。

## 5. 仍需部署现场完成的外部验收

代码测试不持有用户的 Telegram API 凭据，也不替代 Telegram 服务器端行为。上线前应在专用测试频道完成：真实 StringSession 授权、来源历史读取、目标发布权限、单媒体/文件/相册发送、目标消息无 forward 头、断网与真实 FloodWait、Bot 提醒频道权限、OCR/Logo 阈值校准。步骤已列在部署教程的验收章节。

