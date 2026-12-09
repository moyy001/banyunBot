"""Real age, synthetic credentials and Docker I/O; no network or live service."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
AUTHORIZE = "RESTORE\n"
NEEDS_AGE = pytest.mark.skipif(
    not (shutil.which("age") and shutil.which("age-keygen")), reason="age CLI unavailable"
)
pytestmark = pytest.mark.skipif(os.name == "nt", reason="Unix deployment scripts")
MEMBERS = {"database.dump", "volumes.tar", "config.env", "SHA256SUMS"}


@pytest.fixture
def project(tmp_path):
    for name in ["scripts", "bin", ".local", "scratch", "data"]:
        (tmp_path / name).mkdir()
    for name in ["backup.sh", "restore.sh", "lib.sh"]:
        shutil.copyfile(ROOT / "scripts" / name, tmp_path / "scripts" / name)
    (tmp_path / ".env").write_text("CONFIG=synthetic-secret-one\n")
    (tmp_path / "compose.yaml").touch()
    for volume in ["accounts", "relay-snapshots", "logo-templates"]:
        (tmp_path / "data" / volume).mkdir()
    (tmp_path / "data/accounts/state.json").write_text("synthetic-session")
    fake_docker = tmp_path / "bin/docker"
    fake_docker.write_text(
        """#!/bin/sh
set -eu
if [ "$1" = inspect ]; then echo healthy; exit; fi
shift 5
printf '%s\\n' "$*" >> events
case "$1" in
ps) [ ! -f stopped ] && echo cid; exit 0;;
stop) touch stopped;;
up) rm -f stopped;;
exec) case "$*" in *pg_dump*) echo synthetic-pg-dump;; *pg_restore*) cat > restored.dump;; esac;;
run)
 case "$*" in
 *relay.backup_archive*validate*) tar -tf - >/dev/null;;
 *relay.backup_archive*restore*) tar -xOf - accounts/state.json > restored.account;;
 *pause-for-upgrade*) :;;
 *tar*) tar -cf - -C data accounts relay-snapshots logo-templates;;
 *) exit 11;;
 esac;;
*) exit 12;;
esac
"""
    )
    fake_docker.chmod(0o700)
    return tmp_path


def script(root, name, *args, env=None, yes=AUTHORIZE):
    return subprocess.run(
        ["sh", f"scripts/{name}.sh", *args],
        cwd=root,
        input=yes,
        capture_output=True,
        text=True,
        timeout=15,
        env={
            "PATH": str(root / "bin") + os.pathsep + os.environ["PATH"],
            "TMPDIR": str(root / "scratch"),
            **(env or {}),
        },
    )


def keypair(root, name):
    key = root / name
    subprocess.run(["age-keygen", "-o", str(key)], check=True, capture_output=True)
    public = subprocess.check_output(["age-keygen", "-y", str(key)], text=True)
    return key, public


def create_backup(root, env=None):
    receipt = root / "receipt"
    result = script(root, "backup", env={"RELAY_BACKUP_RECEIPT": str(receipt), **(env or {})})
    assert result.returncode == 0, result.stderr
    return Path(receipt.read_text().strip())


@NEEDS_AGE
def test_encrypted_snapshot_and_restore_with_encrypted_rollback(project):
    key, public = keypair(project, "private.agekey")
    (project / ".local/backup-recipients").write_text(public)
    archive = create_backup(project)
    assert (archive / "FORMAT").read_text().strip() == "telegram-relay-age-v1"
    assert {p.name for p in archive.iterdir()} == {"FORMAT", *(m + ".age" for m in MEMBERS)}
    assert all(b"synthetic" not in p.read_bytes() for p in archive.iterdir())
    (project / ".env").write_text("CONFIG=keep-current\n")
    result = script(project, "restore", str(archive), env={"RELAY_BACKUP_IDENTITY_FILE": str(key)})
    assert result.returncode == 0, result.stderr
    assert "synthetic" not in result.stdout + result.stderr
    assert (project / "restored.dump").read_text() == "synthetic-pg-dump\n"
    assert (project / "restored.account").read_text() == "synthetic-session"
    assert (project / ".env").read_text() == "CONFIG=keep-current\n"
    snapshots = list((project / "backups").iterdir())
    assert len(snapshots) == 2
    assert all((p / "config.env.age").is_file() for p in snapshots)
    assert not list((project / "scratch").iterdir())


@NEEDS_AGE
@pytest.mark.parametrize("problem", ["missing-key", "wrong-key", "truncated", "mixed", "no-public"])
def test_bad_encrypted_restore_never_stops_application(project, problem):
    key, public = keypair(project, "private.agekey")
    recipients = project / ".local/backup-recipients"
    recipients.write_text(public)
    archive = create_backup(project)
    if problem == "missing-key":
        key.unlink()
    elif problem == "wrong-key":
        key, _ = keypair(project, "wrong.agekey")
    elif problem == "truncated":
        member = archive / "database.dump.age"
        member.write_bytes(member.read_bytes()[:-8])
    elif problem == "mixed":
        (project / ".env").write_text("synthetic second snapshot\n")
        other = create_backup(project)
        shutil.copyfile(other / "config.env.age", archive / "config.env.age")
    elif problem == "no-public":
        recipients.unlink()
    events = (project / "events").read_bytes()
    result = script(project, "restore", str(archive), env={"RELAY_BACKUP_IDENTITY_FILE": str(key)})
    assert result.returncode != 0
    assert (project / "events").read_bytes() == events
    assert not list((project / "scratch").iterdir())


@pytest.mark.parametrize(
    "configuration",
    [
        {"RELAY_BACKUP_ENCRYPTION": "age"},
        {"RELAY_BACKUP_ENCRYPTION": "ag"},
        {"RELAY_BACKUP_RECIPIENTS_FILE": ""},
        {"RELAY_BACKUP_IDENTITY_FILE": "/missing/key"},
    ],
)
def test_incomplete_configuration_never_falls_back_to_plaintext(project, configuration):
    result = script(project, "backup", env=configuration)
    assert result.returncode != 0
    assert not (project / "backups").exists()
    assert not (project / "events").exists()


@NEEDS_AGE
def test_misplaced_private_key_never_printed_by_preflight(project):
    private, _ = keypair(project, "private.agekey")
    result = script(project, "backup", env={"RELAY_BACKUP_RECIPIENTS_FILE": str(private)})
    assert result.returncode != 0
    assert "AGE-SECRET-KEY-" not in result.stdout + result.stderr
    assert not (project / "backups").exists()


def test_encrypt_error_restarts_running_app_and_does_not_publish(project):
    (project / ".local/backup-recipients").write_text("synthetic-public\n")
    # Pass the probe, then simulate an output/age failure partway through backup.
    tool = project / "bin/age"
    tool.write_text("#!/bin/sh\n[ ! -f stopped ] && exit 0\necho partial-ciphertext; exit 9\n")
    tool.chmod(0o700)
    result = script(project, "backup", env={"RELAY_BACKUP_RECEIPT": str(project / "receipt")})
    assert result.returncode != 0 and not (project / "stopped").exists()
    assert not (project / "receipt").exists()
    assert not list((project / "backups").iterdir())
    assert not list((project / "scratch").iterdir())


def test_missing_encryptor_stops_before_touching_compose(project):
    (project / ".local/backup-recipients").write_text("synthetic-public\n")
    tools = project / "only-shell-tools"
    tools.mkdir()
    for cmd in ("sh", "dirname"):
        (tools / cmd).symlink_to(shutil.which(cmd))
    result = script(project, "backup", env={"PATH": str(tools)})
    assert result.returncode != 0 and "age" in result.stderr
    assert not (project / "backups").exists()
    assert not (project / "events").exists()


@NEEDS_AGE
def test_encrypted_backup_refuses_staging_plaintext_inside_destination(project):
    _, public = keypair(project, "private.agekey")
    (project / ".local/backup-recipients").write_text(public)
    nested = project / "backups/scratch-on-archive-disk"
    nested.mkdir(parents=True)
    result = script(project, "backup", env={"TMPDIR": str(nested)})
    assert result.returncode != 0
    assert not list(nested.iterdir())
    assert not (project / "events").exists()


def test_legacy_full_accepts_historical_checksums_but_not_unlisted_data(project):
    archive = create_backup(project)
    manifest = archive / "SHA256SUMS"
    # Historical hash records remain valid in another order or binary mode.
    rows = manifest.read_text().splitlines()[::-1]
    manifest.write_bytes(("\r\n".join(r.replace("  ", " *") for r in rows) + "\r\n").encode())
    check = script(project, "restore", str(archive), yes="NO\n")
    assert check.returncode == 0 and "已取消" in check.stdout
    assert not (project / "restored.dump").exists()
    manifest.write_text(rows[0] + "\n")
    before = (project / "events").read_bytes()
    rejected = script(project, "restore", str(archive))
    assert rejected.returncode != 0 and (project / "events").read_bytes() == before


def test_legacy_dump_hash_checks_selected_dump_not_old_host_path(project):
    import hashlib

    dump = project / "legacy.dump"
    dump.write_bytes(b"synthetic legacy database")
    digest = hashlib.sha256(dump.read_bytes()).hexdigest()
    sidecar = project / "legacy.dump.sha256"
    sidecar.write_text(f"{digest}  /unmounted-old-host/legacy.dump\n")
    check = script(project, "restore", str(dump), yes="NO\n")
    assert check.returncode == 0 and "已取消" in check.stdout
    dump.write_bytes(b"modified fixture")
    assert script(project, "restore", str(dump)).returncode != 0
    assert not (project / "events").exists()
