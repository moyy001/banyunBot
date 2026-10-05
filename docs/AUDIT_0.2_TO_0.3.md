# 0.2.0 → 0.3.0 最终规则差距审计与落地

| 最终规则 | 0.2.0 差距 | 0.3.0 落地 | 可执行证据 |
|---|---|---|---|
| 创建时冻结历史终点 | 启动 worker 时才读取 latest，创建与启动之间会漂移 | `history_end_message_id` 与 `normalized_end_message_id` 在 `prepare_draft`/`create` 落库 | `test_task_creation_freezes_endpoint_and_expands_both_album_edges` |
| 起止落在相册中间时扩整组 | 只归一起点到第一条，终点没有模型字段 | `ResolvedMessageLink` 保存相册 first/last；网关 `expand_album_boundary` 扩展冻结终点 | 同上 |
| backfill→draining→live | 仅用 backfilling/catching_up/running 状态且事件缓存在内存 | 新增 `TaskPhase` 与 `relay_tasks.phase`，阶段切换持久化 | 迁移 0005、`RelaySupervisor._bootstrap/_worker` |
| 新消息实时入队但不插队 | 0.2.0 用 `runtime.buffer` 与 `asyncio.Queue`，重启会丢 | `relay_batches` 同表落库，head 按 source first id 排序 | `test_unified_queue_orders_backfill_before_already_persisted_live` |
| 同任务单调度、不同任务并行 | 历史循环和实时 worker 是两条发送路径 | 每任务一个 `PersistentTaskScheduler`；任务 worker 相互独立 | `src/relay/scheduler.py` |
| 最终失败阻塞后续 | 0.2.0 失败后仍推进 latest cursor | 队首 failed/ambiguous/unsupported 阻塞；Bot 重试/skip | `test_failed_head_blocks_later_batches_until_retry_or_explicit_skip` |
| 相册原子发送 | 0.2.0 会筛掉已处理成员后补发部分相册 | 持久批次保存完整成员；耐久路径不拆组；目标返回数不一致即失败 | `MessageBatch.ordered`、`DeliveryInvariantError` |
| 双阶段四种节奏 | 0.2.0 只有历史的 immediate/source/fixed | 历史与 live 独立字段；两者均支持 immediate/source/fixed/random | `HistoryPacingMode`、Bot 两个节奏页面 |
| 后续节奏锚定目标成功时间 | 0.2.0 实时立即发，无持久锚点 | `last_delivery_succeeded_at` + 批次 `planned_delay_seconds/due_at` | `test_random_plan_is_generated_once_and_persisted` |
| 随机每批只抽一次 | 无随机模式 | `_ensure_plan` 仅在 planned 为空时抽取并随会话提交 | 同上 |
| 事件 + 周期缺口回查 | 0.2.0 仅启动时二次 high-water | NewMessage 入队，live worker 定期 `_discover_gap` | `RelaySupervisor.on_live_message/_discover_gap` |
| discovered 与 delivery 分离 | 单个 high_water/latest_processed 混用 | `discovered_highwater` 和 `delivery_cursor` 独立更新 | `test_discovered_highwater_and_delivery_cursor_are_independent` |
| plain/regex + UTF-16 entity | 只改 text/caption，不调整 entities | `apply_replacements_with_entities` 逐规则重映射 UTF-16 边界 | `test_utf16_entity_offset_tracks_replacement_after_astral_character` |
| 去重与发送操作标识 | ProcessingItem 不能区分“已发未提交” | 批次 `operation_key` + `delivery_operations`；重启将 sending 变 ambiguous，停止自动重发 | `test_restart_turns_unconfirmed_send_into_ambiguous_block` |
| 不支持类型不得静默跳过 | `_convert` 将多种 media 当普通媒体，失败路径不明确 | 网关分类；批次持久化为 unsupported 并阻塞、UI 可见 | `test_unsupported_message_is_visible_and_blocks` |
| 账号全局限速/FloodWait | 每任务独立 sleep | 所有任务共享 `AccountRateLimiter`，FloodWait 提升全局 next-allowed | `src/relay/rate_limit.py` |
| 不同步后续编辑/删除 | 未注册编辑/删除 handler，但延迟发送会读取原对象 | 仅注册 NewMessage；发现时持久化文本、entities、媒体文件快照 | `materialize_batch`、`TelethonGateway.install_live_handler` |

## 数据兼容

迁移 `0005` 为旧任务回填 phase、冻结终点、高水位和投递游标；`downgrade` 删除新表与新列，不修改旧 `processing_items`。升级前应执行数据库备份，升级后由启动恢复把未确认的 `sending` 标记为 `ambiguous`，由管理员核对目标频道后选择重试或跳过。

