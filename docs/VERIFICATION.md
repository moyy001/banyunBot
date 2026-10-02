# 验证记录

## 0.7.2 稳定性修复（2026-10-02，Asia/Shanghai）

本地 Windows / Python 3.12.14 验证：137 个测试通过，1 个 Docker 集成测试按条件跳过；Ruff 检查、格式检查与严格 mypy 均通过。Alembic `base → 0007 → base → 0007` 往返通过；显式保持 Float 字段映射后无模型漂移（同时兼容 SQLAlchemy 2.0 与 2.1）。

新增回归覆盖：

- 网络错误或超时后只执行一次发送，持久队列进入 `ambiguous`，后续批次保持排队；
- 图片检测读取本地媒体快照，不再调用 Telegram 下载；缺文件明确抛出异常；
- 完整卷恢复删除过期文件，保留其他目录；越界路径、符号链接、硬链接和缺失卷归档被拒绝；
- CI 中额外启动独立 Docker Compose 项目、PostgreSQL 与真实数据卷，检查生产数据库迁移、完整备份恢复、媒体/账号/模板内容一致性及损坏备份拒绝。使用休眠测试应用，不连接 Telegram。

本地复核命令：

```bash
python -m ruff check .
python -m ruff format --check .
python -m mypy src/relay
python -m pytest -q
```

具备 Docker 和 POSIX shell 的 Linux 环境可执行：

```bash
RELAY_DOCKER_TEST=1 python -m pytest -q tests/test_backup_integration.py
```

Docker/PostgreSQL 集成结果以对应提交的 GitHub Actions 记录为准。本地没有执行 Docker，也没有连接真实账号；频道权限、真实 FloodWait、Premium 表情显示与重启缺口补齐仍需使用专用来源/目标频道现场验收。

## 0.3.0 发布验证记录（历史）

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
