"""Validate and restore the three persistent application data directories."""

from __future__ import annotations

import shutil
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from typing import BinaryIO

DATA_DIRECTORIES = ("accounts", "relay-snapshots", "logo-templates")


def validate_archive(archive: tarfile.TarFile) -> None:
    roots: set[str] = set()
    names: set[str] = set()
    for member in archive:
        path = PurePosixPath(member.name)
        if (
            path.is_absolute()
            or ".." in path.parts
            or "\\" in member.name
            or not path.parts
            or path.parts[0] not in DATA_DIRECTORIES
            or not (member.isfile() or member.isdir())
            or str(path) in names
        ):
            raise ValueError(f"invalid backup member: {member.name}")
        names.add(str(path))
        if len(path.parts) == 1:
            if not member.isdir():
                raise ValueError(f"backup root must be a directory: {member.name}")
            roots.add(path.parts[0])
    if roots != set(DATA_DIRECTORIES):
        raise ValueError("backup is missing an application data directory")


def restore_archive(source: BinaryIO, data_root: Path) -> None:
    # Validate and stage everything before replacing any mounted volume contents.
    with tempfile.TemporaryFile() as saved:
        shutil.copyfileobj(source, saved)
        saved.seek(0)
        with tarfile.open(fileobj=saved, mode="r:") as archive:
            validate_archive(archive)
            with tempfile.TemporaryDirectory(prefix="relay-restore-") as temporary:
                staging = Path(temporary)
                archive.extractall(staging, filter="data")
                for name in DATA_DIRECTORIES:
                    destination = data_root / name
                    destination.mkdir(parents=True, exist_ok=True)
                    for child in destination.iterdir():
                        if child.is_dir() and not child.is_symlink():
                            shutil.rmtree(child)
                        else:
                            child.unlink()
                    for child in (staging / name).iterdir():
                        shutil.move(str(child), destination / child.name)


def main() -> None:
    if sys.argv[1:] == ["validate"]:
        with tarfile.open(fileobj=sys.stdin.buffer, mode="r|*") as archive:
            validate_archive(archive)
    elif sys.argv[1:] == ["restore"]:
        restore_archive(sys.stdin.buffer, Path("/data"))
    else:
        raise SystemExit("usage: python -m relay.backup_archive validate|restore")


if __name__ == "__main__":
    main()
