# 0.3.0 发布验证记录

验证日期：2026-08-30（Asia/Shanghai）  
验证对象：`telegram-channel-relay 0.3.0`

## 自动门禁

| 门禁 | 结果 |
|---|---|
| 0.2.0 baseline | `35 passed`；Ruff、mypy 通过 |
| 0.3.0 pytest | `45 passed` |
| Ruff lint | `All checks passed!` |
| Ruff format | `53 files already formatted` |
| mypy strict | `Success: no issues found in 29 source files` |
| compileall/import | 通过；包版本 `0.3.0` |
| Alembic 空库往返 | `base → 0005 → base → 0005` 通过 |
| Alembic drift | `No new upgrade operations detected.` |
| Alembic 0.2 数据回放 | 旧 running 行升级为 `('live', 88, 88, 88, 77)`，降级保留旧行 |
| shell 语法 | `INSTALL.sh` 与 `scripts/*.sh` 的 `sh -n` 通过 |

机器可复核的完整命令、字面输出、退出状态、发布 ZIP 解压回放及回滚副本测试记录位于发布物同级 `VERIFICATION.txt`。

## 新增回归覆盖

- 创建任务冻结历史终点，并把起点/终点扩展到完整相册边界；
- live 批次先被发现时，统一队列仍让更小 message_id 的 backfill 批次先发送；
- `discovered_highwater` 与 `delivery_cursor` 独立推进；
- failed 队首阻塞后续，管理员 retry/skip 后恢复；
- unsupported 批次可见并阻塞；
- sending 跨重启恢复为 ambiguous；
- 随机计划只生成一次并持久保存；
- astral Unicode 字符前后的 Telegram UTF-16 entity 偏移重映射；
- 同账号固定间隔与 FloodWait 由同一协调器控制；
- 目标相册成员数不一致时整批失败，不拆组记成功。

## 部署后现场验收

使用实际账号时按 `DEPLOYMENT_0.3_ZH.md` 完成：来源/目标权限、文字/图片/视频/文件/相册、无 forward 来源头、backfill 期间注入 live 消息、真实 FloodWait、进程中断产生 ambiguous 后人工核对、备份恢复和媒体快照卷容量监控。
