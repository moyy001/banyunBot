from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import select

from relay.config import Settings
from relay.db import Database
from relay.deployment import pause_for_upgrade
from relay.domain import TaskStatus
from relay.models import AuditLog, Base, RelayTask

SHELL = os.environ.get("RELAY_TEST_SHELL") or shutil.which("sh")
pytestmark = pytest.mark.skipif(not SHELL, reason="requires a POSIX shell (Git sh is supported)")

FAKE_DOCKER = r"""
import json,os,re,sys
from pathlib import Path
root=Path(os.environ['FAKE_ROOT'])
def native(value):
    if os.name=='nt' and re.match(r'^/[a-zA-Z]/',value): return value[1]+':'+value[2:]
    return value
def event(value):
    with (root/'events.jsonl').open('a') as f: f.write(json.dumps(value)+'\n')
args=sys.argv[1:]
scenario=os.environ.get('FAKE_SCENARIO','success')
if args==['backup']:
    event('backup')
    assert (root/'app-state').read_text()=='stopped'
    if scenario=='backup_failure': raise SystemExit(8)
    folder=root/'backups'/'final.backup'; folder.mkdir(parents=True,exist_ok=True)
    (folder/'FORMAT').write_text('synthetic test fixture')
    if 'RELAY_BACKUP_RECEIPT' in os.environ:
        Path(native(os.environ['RELAY_BACKUP_RECEIPT'])).write_text(str(folder)+'\n')
    raise SystemExit(0)
if args==['restore']:
    assert sys.stdin.readline().strip()=='RESTORE'
    event('restore'); raise SystemExit(0)
if args[0]=='compose':
    cmd=next(a for a in args[1:] if a in {'config','ps','build','run','stop','up','exec','logs'})
    event(cmd)
    if cmd=='ps': print('fixture-container')
    elif cmd=='build' and scenario=='build_failure': raise SystemExit(7)
    elif cmd=='stop': (root/'app-state').write_text('stopped')
    elif cmd=='up':
        (root/'app-state').write_text('running')
        if scenario=='up_failure': raise SystemExit(5)
    elif cmd=='exec' and any('pg_restore' in arg for arg in args):
        assert (root/'app-state').read_text()=='stopped'
        assert sys.stdin.read()=='synthetic dump'
        event('restore_database')
    elif cmd=='run' and 'relay.backup_archive' in args:
        action=args[-1]
        assert (root/'app-state').read_text()==('running' if action=='validate' else 'stopped')
        assert sys.stdin.read()=='synthetic volumes'
        event(action+'_volumes')
    elif cmd=='run':
        assert (root/'app-state').read_text()=='stopped'
        assert args[-1]=='pause-for-upgrade'
        event('pause_tasks')
        if scenario=='pause_failure': raise SystemExit(6)
        print(json.dumps({'paused_task_ids':[1,2],'manual_resume_required':True}))
    raise SystemExit(0)
if args[0]=='inspect':
    fmt=args[args.index('--format')+1]
    if '.Config.Image' in fmt: print('relay-fixture:old')
    elif fmt=='{{.Image}}': print('sha256:old')
    else: print('unhealthy' if scenario=='health_failure' else 'healthy')
elif args[:2]==['image','inspect']: print('sha256:candidate')
elif args[0]=='tag':
    event('tag')
    with (root/'tags.jsonl').open('a') as f: f.write(json.dumps(args[1:])+'\n')
else: raise SystemExit('Unexpected fake docker command: '+repr(args))
"""


@pytest.fixture
def deployment(tmp_path):
    root = tmp_path / "project"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    source = Path(__file__).resolve().parents[1]
    for name in ("update.sh", "lib.sh", "rollback-update.sh"):
        (scripts / name).write_text(
            (source / "scripts" / name).read_text(encoding="utf-8"), encoding="utf-8", newline="\n"
        )
    (root / "compose.yaml").write_text("services:\n  app:\n    image: relay-fixture:old\n")
    (root / ".env").write_text("SYNTHETIC_FIXTURE=1\n")
    (root / "app-state").write_text("running")
    fake = root / "fake_docker.py"
    fake.write_text(FAKE_DOCKER)
    bindir = root / "bin"
    bindir.mkdir()
    docker = bindir / "docker"
    docker.write_text('#!/bin/sh\nexec "$PYTHON_EXECUTABLE" "$FAKE_DOCKER" "$@"\n', newline="\n")
    docker.chmod(0o755)
    for name, action in (("backup.sh", "backup"), ("restore.sh", "restore")):
        (scripts / name).write_text(
            f'#!/bin/sh\nexec "$PYTHON_EXECUTABLE" "$FAKE_DOCKER" {action}\n', newline="\n"
        )
    env = {
        **{
            key: value
            for key, value in os.environ.items()
            if key in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP"}
        },
        "PATH": str(bindir)
        + os.pathsep
        + str(Path(SHELL).parent)
        + os.pathsep
        + os.environ["PATH"],
        "PYTHON_EXECUTABLE": sys.executable,
        "FAKE_DOCKER": str(fake),
        "FAKE_ROOT": str(root),
    }
    return root, env


def run_update(root, env, scenario):
    result = subprocess.run(
        [SHELL, (root / "scripts/update.sh").as_posix()],
        env={**env, "FAKE_SCENARIO": scenario},
        cwd=root,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=20,
    )
    assert (root / "events.jsonl").exists(), result.stdout + result.stderr
    events = [json.loads(line) for line in (root / "events.jsonl").read_text().splitlines()]
    return result, events


def test_upgrade_builds_before_stop_and_backs_up_only_stopped_state(deployment):
    root, env = deployment
    result, events = run_update(root, env, "success")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (
        events.index("build")
        < events.index("stop")
        < events.index("run")
        < events.index("backup")
        < events.index("up")
    )
    assert events.count("up") == 1
    states = list((root / ".local/upgrades").iterdir())
    assert (states[0] / "state").read_text().strip() == "completed"
    assert json.loads((states[0] / "paused-tasks.json").read_text())["manual_resume_required"]
    retained = (states[0] / "old-image-retained-tag").read_text().strip()
    assert retained.startswith("telegram-relay-rollback:")
    tags = [json.loads(line) for line in (root / "tags.jsonl").read_text().splitlines()]
    assert tags[0] == ["sha256:old", retained]
    assert events.index("tag") < events.index("build")


def test_failed_build_does_not_stop_original_service(deployment):
    root, env = deployment
    result, events = run_update(root, env, "build_failure")
    assert result.returncode != 0
    assert "stop" not in events and "backup" not in events and "up" not in events
    assert (root / "app-state").read_text() == "running"


def test_failed_candidate_health_stays_stopped_and_retains_final_backup(deployment):
    root, env = deployment
    result, events = run_update(root, env, "health_failure")
    assert result.returncode != 0
    assert events[-1] == "stop" and (root / "app-state").read_text() == "stopped"
    state = next((root / ".local/upgrades").iterdir())
    assert (state / "state").read_text().startswith("failed:checking")
    assert Path((state / "backup-path").read_text().strip()).is_dir()
    assert (state / "old-image-id").read_text().strip() == "sha256:old"


def test_explicit_rollback_stops_and_restores_after_final_backup(deployment):
    root, env = deployment
    result, _ = run_update(root, env, "success")
    assert result.returncode == 0
    state = next((root / ".local/upgrades").iterdir())
    rolled = subprocess.run(
        [SHELL, (root / "scripts/rollback-update.sh").as_posix(), state.as_posix()],
        input=b"ROLLBACK\nRESTORE\n",
        env=env,
        cwd=root,
        capture_output=True,
        timeout=20,
    )
    assert rolled.returncode == 0, rolled.stdout + rolled.stderr
    events = [json.loads(line) for line in (root / "events.jsonl").read_text().splitlines()]
    assert events[-3:] == ["stop", "tag", "restore"]


@pytest.mark.parametrize("scenario", ["pause_failure", "backup_failure"])
def test_failed_pre_switch_phase_does_not_offer_nonexistent_backup_rollback(deployment, scenario):
    root, env = deployment
    result, events = run_update(root, env, scenario)
    assert result.returncode != 0
    assert events[-1] == "stop" and (root / "app-state").read_text() == "stopped"
    assert "up" not in events and events.count("tag") == 1
    assert "最终备份尚未完成" in result.stderr
    assert "sh scripts/rollback-update.sh" not in result.stderr


@pytest.mark.parametrize("confirmation", [b"ROLLBACK\nCANCEL\n", b"ROLLBACK\n"])
def test_cancelled_second_rollback_confirmation_leaves_running_service_untouched(
    deployment, confirmation
):
    root, env = deployment
    result, before = run_update(root, env, "success")
    assert result.returncode == 0
    state = next((root / ".local/upgrades").iterdir())
    rolled = subprocess.run(
        [SHELL, (root / "scripts/rollback-update.sh").as_posix(), state.as_posix()],
        input=confirmation,
        env=env,
        cwd=root,
        capture_output=True,
        timeout=20,
    )
    assert rolled.returncode == 0, rolled.stdout + rolled.stderr
    assert "回滚完成" not in rolled.stdout.decode("utf-8")
    assert (root / "app-state").read_text() == "running"
    after = [json.loads(line) for line in (root / "events.jsonl").read_text().splitlines()]
    assert before == after


@pytest.mark.parametrize("full", [True, False], ids=["full-backup", "legacy-dump"])
@pytest.mark.parametrize("pause_failure", [False, True], ids=["success", "pause-fails"])
def test_restore_pauses_before_starting_and_fails_closed(deployment, full, pause_failure):
    if full and not shutil.which("sha256sum"):
        pytest.skip("requires sha256sum for full-backup verification")
    root, env = deployment
    source = Path(__file__).resolve().parents[1] / "scripts" / "restore.sh"
    restore = root / "scripts" / "restore.sh"
    restore.write_text(source.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    if full:
        backup = root / "test.backup"
        backup.mkdir()
        entries = {
            "FORMAT": b"telegram-relay-full-v1\n",
            "database.dump": b"synthetic dump",
            "volumes.tar": b"synthetic volumes",
        }
        for name, content in entries.items():
            (backup / name).write_bytes(content)
        (backup / "SHA256SUMS").write_text(
            "".join(
                f"{hashlib.sha256(content).hexdigest()}  {name}\n"
                for name, content in entries.items()
            ),
            encoding="utf-8",
            newline="\n",
        )
    else:
        backup = root / "legacy.dump"
        backup.write_bytes(b"synthetic dump")

    result = subprocess.run(
        [SHELL, restore.as_posix(), backup.as_posix()],
        input="RESTORE\n",
        env={**env, "FAKE_SCENARIO": "pause_failure" if pause_failure else "success"},
        cwd=root,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=20,
    )
    events = [json.loads(line) for line in (root / "events.jsonl").read_text().splitlines()]
    assert events.index("stop") < events.index("backup") < events.index("restore_database")
    assert events.index("restore_database") < events.index("pause_tasks")
    if full:
        assert events.index("validate_volumes") < events.index("stop")
        assert events.index("restore_database") < events.index("restore_volumes")
        assert events.index("restore_volumes") < events.index("pause_tasks")
    if pause_failure:
        assert result.returncode != 0
        assert "up" not in events and (root / "app-state").read_text() == "stopped"
        assert "app 保持停止" in result.stderr
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert events.count("up") == 1 and events.index("pause_tasks") < events.index("up")
        assert (root / "app-state").read_text() == "running"
        assert "手动继续" in result.stdout


@pytest.mark.parametrize("scenario", ["up_failure", "health_failure"])
def test_restore_stops_app_if_start_or_health_check_fails(deployment, scenario):
    root, env = deployment
    source = Path(__file__).resolve().parents[1] / "scripts" / "restore.sh"
    restore = root / "scripts" / "restore.sh"
    restore.write_text(source.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    backup = root / "legacy.dump"
    backup.write_bytes(b"synthetic dump")
    result = subprocess.run(
        [SHELL, restore.as_posix(), backup.as_posix()],
        input="RESTORE\n",
        env={**env, "FAKE_SCENARIO": scenario},
        cwd=root,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=20,
    )
    events = [json.loads(line) for line in (root / "events.jsonl").read_text().splitlines()]
    assert result.returncode != 0
    assert events.index("pause_tasks") < events.index("up") < len(events) - 1
    assert events[-1] == "stop"
    assert (root / "app-state").read_text() == "stopped"
    assert "恢复完成" not in result.stdout


async def test_offline_upgrade_pause_preserves_progress_and_configuration(tmp_path):
    settings = Settings(
        _env_file=None,
        telegram_bot_token="123456:TEST_TOKEN",
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'upgrade.db').as_posix()}",
        admin_user_ids_raw="10001",
    )
    database = Database(settings)
    try:
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        statuses = list(TaskStatus)
        async with database.session() as session:
            for index, status in enumerate(statuses, 1):
                session.add(
                    RelayTask(
                        source_chat_id=-1000 - index,
                        target_chat_id=-2000 - index,
                        source_title="synthetic source",
                        target_title="synthetic target",
                        start_message_id=1,
                        normalized_start_message_id=1,
                        status=status,
                        paused=status == TaskStatus.PAUSED,
                        discovered_highwater=42,
                        delivery_cursor=37,
                        version=8,
                    )
                )
        expected = [
            index
            for index, status in enumerate(statuses, 1)
            if status in {TaskStatus.BACKFILLING, TaskStatus.CATCHING_UP, TaskStatus.RUNNING}
        ]
        assert await pause_for_upgrade(settings) == expected
        assert await pause_for_upgrade(settings) == []
        async with database.session() as session:
            tasks = list(await session.scalars(select(RelayTask).order_by(RelayTask.id)))
            for index, task in enumerate(tasks, 1):
                assert task.discovered_highwater == 42
                assert task.delivery_cursor == 37 and task.version == 8
                if index in expected:
                    assert task.paused and task.status == TaskStatus.PAUSED
                else:
                    assert task.status == statuses[index - 1]
            logs = list(
                await session.scalars(
                    select(AuditLog).where(AuditLog.action == "deployment.pause_all")
                )
            )
            assert len(logs) == 1
            assert logs[0].after == {"task_ids": expected, "manual_resume_required": True}
    finally:
        await database.close()


async def test_offline_upgrade_lock_rejection_closes_without_writing(monkeypatch):
    class LockedDatabase:
        closed = False

        async def acquire_instance_lock(self):
            raise RuntimeError("synthetic live instance holds lock")

        def session(self):
            raise AssertionError("Must not mutate tasks while another instance holds the lock")

        async def close(self):
            self.closed = True

    database = LockedDatabase()
    monkeypatch.setattr("relay.deployment.Database", lambda settings: database)
    with pytest.raises(RuntimeError, match="holds lock"):
        await pause_for_upgrade(None)
    assert database.closed
