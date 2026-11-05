# v0.8.2 本地优化补丁（未发布）

本补丁基于 `023c298521d40648abe3e1af1336e7c781e94a9b`，不表示已发布新版本，也不会自动升级生产实例。

## 2026-11-05：工作台 UI

- 依据 frontend-skill 调整运行总览、任务列表与登录页：卡片化统计改为连续的数据区，异常入口与近期任务处于主工作区，运行信息作为次级上下文。
- 任务页保留搜索、筛选、分页、暂停/继续、核对与删除确认等业务行为；手机改为可读的分隔列表，不再让固定操作列遮挡频道名称。
- 登录页突出 ADMIN_WEB_TOKEN 的用途，不展示或保存令牌。沿用服务端 HttpOnly Session/CSRF 验证链路。
- 全局调整字阶、留白、边框、表格和按钮，兼容深色模式与 prefers-reduced-motion。配置入口改为可键盘操作的按钮，手机导航增加项目标识。
- 首次访问默认隐藏重复页签和模板页脚；用户已保存的个人界面配置不强行覆盖。
- 预览和浏览器交互使用独立本机假数据接口，没有向正式源码加入演示账号或接口。

## 行为变化

1. 启动时分别检查主读取账号的来源可读性、候选发送账号的路由资格。主账号没有目标写权限、但其他候选账号有权限时，不再误把任务设为失败。没有合格发送账号、或主读取账号不能读取来源时，仍然阻止运行。
2. 历史任务使用有界预取，并允许消费者按顺序发送，不再等整个历史区间全部下载完毕。`HISTORY_PREFETCH_BATCHES=32` 限制已发现历史队列的预取窗口。初始化期间的发送水位仅推进到已完成预取的来源批次，防止较新的实时消息越过尚未发现的旧消息。
3. 快照任务/总容量不足时，历史预取可中断地等待容量释放，已入队批次继续消费。单个批次本身超过预算、磁盘故障、单媒体过大等仍安全停止。等待不会删除待发送媒体，也不会自动缩短 `SNAPSHOT_RETENTION_DAYS`。如果已成功媒体的保留体积已占满预算，吞吐仍受磁盘预算和保留期共同约束；需要等待正常清理或人工调整预算，不承诺无限容量。
4. 过期快照按每页 200、每轮至多 1,000 个批次处理。新增 `snapshots_purged_at` 检查点；只有文件清理成功后才写入，保留发送记录和去重键。失败后可重试，不把仍受预占保护的文件标为已清理。
5. 任务锁/相册锁使用弱引用注册表，持有者和等待者都保留强引用，避免相册历史无限累积，同时保持串行语义。
6. CI 使用 `requirements-dev.lock` 引入 Docker 的同一份 `requirements.lock`，并检查运行依赖精确版本。开发工具单独锁定；生产镜像不安装开发工具。

## 部署注意

- 新增迁移 `0015_snapshot_cleanup`。必须在停止应用、做好完整备份后执行正常的 `alembic upgrade head`，不要只覆盖 Python 文件而遗漏迁移。
- 本地自动化验证使用 SQLite 和假网关，不等于生产 PostgreSQL、真实 Telegram、Premium 或云图片 API 已验收。
- 验证包提供的 `ROLLBACK.sh` 恢复的是源码字节，不是生产数据库或媒体卷。生产回滚仍需原项目完整备份/旧镜像流程。
- Windows 直接调用 `python ROLLBACK.sh TARGET_COPY`；POSIX 可以 `sh ROLLBACK.sh TARGET_COPY`（需要 `python3`，或设置 `PYTHON` 指定解释器）。只能把待恢复的副本路径作为参数，不要在有未备份个人改动的运行目录盲目执行。

## 本地检查

在源码根目录、使用隔离 Python 3.12 环境执行：

```sh
python -m pip install -r requirements-dev.lock
python -m pip install --no-build-isolation --no-deps -e '.[dev]'
python scripts/check_locked_dependencies.py
python -m pytest -q tests/test_optimization_regressions.py
python -m pytest -q
```

构建工具需满足项目的 setuptools 版本要求；CI 与 Docker 均固定使用 pip 26.2.1、setuptools 84.0.0、wheel 0.48.0。
