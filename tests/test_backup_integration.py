"""Opt-in Docker/PostgreSQL round trip, isolated from any existing deployment."""

import os
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("RELAY_DOCKER_TEST") != "1", reason="requires Docker and a POSIX shell"
)


def test_complete_backup_and_restore_with_postgres_and_real_volumes(tmp_path) -> None:
    repository = Path(__file__).resolve().parents[1]
    project = tmp_path / "project"
    project.mkdir()
    for name in ("src", "scripts", "migrations", "frontend"):
        shutil.copytree(
            repository / name,
            project / name,
            ignore=shutil.ignore_patterns("node_modules", "dist", "__pycache__", "*.egg-info"),
        )
    for name in (
        "Dockerfile",
        ".dockerignore",
        "pyproject.toml",
        "requirements.lock",
        "README.md",
        "alembic.ini",
    ):
        shutil.copy2(repository / name, project / name)
    compose = (repository / "compose.yaml").read_text()
    compose = compose.replace(
        "    build: .", '    build: .\n    entrypoint: ["sleep"]\n    command: ["infinity"]'
    ).replace('["CMD", "python", "-m", "relay.cli", "health"]', '["CMD", "true"]')
    (project / "compose.yaml").write_text(compose)
    (project / ".env").write_text(
        "TELEGRAM_API_ID=0\nTELEGRAM_API_HASH=\nTELEGRAM_USER_SESSION=\n"
        "TELEGRAM_BOT_TOKEN=123456:TEST_TOKEN\nADMIN_USER_IDS=10001\n"
        "POSTGRES_DB=relay\nPOSTGRES_USER=relay\nPOSTGRES_PASSWORD=test-only-password\n"
        "DATABASE_URL=postgresql+asyncpg://relay:test-only-password@db:5432/relay\n"
        "ADMIN_WEB_ENABLED=false\nQR_ENABLED=false\nADMIN_WEB_PORT=18080\n"
    )
    environment = dict(
        os.environ, COMPOSE_PROJECT_NAME=f"relay-backup-test-{uuid.uuid4().hex[:12]}"
    )

    def run(*args, input=None, check=True):
        result = subprocess.run(
            args,
            cwd=project,
            env=environment,
            input=input,
            capture_output=True,
            text=True,
            check=False,
            timeout=600,
        )
        if check:
            assert result.returncode == 0, result.stdout + result.stderr
        return result

    def docker(*args):
        return run(
            "docker",
            "compose",
            "--project-directory",
            str(project),
            "-f",
            str(project / "compose.yaml"),
            *args,
        )

    def sql(statement):
        return docker(
            "exec", "-T", "db", "psql", "-U", "relay", "-d", "relay", "-At", "-c", statement
        ).stdout.strip()

    try:
        docker("up", "--build", "-d", "--wait")
        docker("exec", "-T", "app", "alembic", "upgrade", "head")
        sql("CREATE TABLE backup_probe (value text); INSERT INTO backup_probe VALUES ('saved');")
        docker(
            "exec",
            "-T",
            "app",
            "sh",
            "-c",
            "printf session > /data/accounts/account.txt; "
            "printf media > /data/relay-snapshots/media.bin; "
            "printf logo > /data/logo-templates/logo.bin",
        )
        run("sh", "scripts/backup.sh")
        backup = next((project / "backups").glob("*.backup"))
        assert (backup / "config.env").read_text() == (project / ".env").read_text()
        sql("UPDATE backup_probe SET value='changed';")
        docker(
            "exec",
            "-T",
            "app",
            "sh",
            "-c",
            "printf changed > /data/accounts/account.txt; "
            "printf stale > /data/relay-snapshots/stale.bin",
        )
        run("sh", "scripts/restore.sh", str(backup), input="RESTORE\n")
        assert sql("SELECT value FROM backup_probe") == "saved"
        contents = docker(
            "exec",
            "-T",
            "app",
            "sh",
            "-c",
            "cat /data/accounts/account.txt /data/relay-snapshots/media.bin "
            "/data/logo-templates/logo.bin; test ! -e /data/relay-snapshots/stale.bin",
        ).stdout
        assert contents == "sessionmedialogo"
        # Corruption must be rejected before the running deployment is stopped.
        (backup / "volumes.tar").write_bytes(b"damaged")
        rejected = run("sh", "scripts/restore.sh", str(backup), input="RESTORE\n", check=False)
        assert rejected.returncode != 0
        assert docker("ps", "--status", "running", "-q", "app").stdout.strip()
        assert sql("SELECT value FROM backup_probe") == "saved"
    finally:
        docker("down", "-v", "--remove-orphans")
