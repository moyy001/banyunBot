import tarfile
from io import BytesIO
from pathlib import Path

import pytest

from relay.backup_archive import DATA_DIRECTORIES, restore_archive, validate_archive


def make_archive(extra: tarfile.TarInfo | None = None) -> BytesIO:
    buffer = BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name in DATA_DIRECTORIES:
            directory = tarfile.TarInfo(name)
            directory.type = tarfile.DIRTYPE
            archive.addfile(directory)
            content = f"saved-{name}".encode()
            file = tarfile.TarInfo(f"{name}/saved.txt")
            file.size = len(content)
            archive.addfile(file, BytesIO(content))
        if extra is not None:
            archive.addfile(extra)
    buffer.seek(0)
    return buffer


def test_full_volume_restore_replaces_stale_files_and_preserves_other_data(tmp_path) -> None:
    for name in DATA_DIRECTORIES:
        directory = tmp_path / name
        directory.mkdir()
        (directory / "stale.txt").write_text("stale")
    unrelated = tmp_path / "backups"
    unrelated.mkdir()
    (unrelated / "keep.txt").write_text("keep")
    restore_archive(make_archive(), tmp_path)
    for name in DATA_DIRECTORIES:
        assert (tmp_path / name / "saved.txt").read_text() == f"saved-{name}"
        assert not (tmp_path / name / "stale.txt").exists()
    assert (unrelated / "keep.txt").read_text() == "keep"


@pytest.mark.parametrize(
    "name",
    ["../escape", "/tmp/escape", "accounts/../../escape", "backups/file", "accounts\\escape"],
)
def test_invalid_archive_does_not_change_existing_data(tmp_path, name) -> None:
    existing = tmp_path / "accounts"
    existing.mkdir()
    (existing / "keep.txt").write_text("keep")
    with pytest.raises(ValueError):
        restore_archive(make_archive(tarfile.TarInfo(name)), tmp_path)
    assert (existing / "keep.txt").read_text() == "keep"


@pytest.mark.parametrize("link_type", [tarfile.SYMTYPE, tarfile.LNKTYPE])
def test_backup_rejects_links(link_type) -> None:
    link = tarfile.TarInfo("accounts/link")
    link.type = link_type
    link.linkname = "../../outside"
    with tarfile.open(fileobj=make_archive(link), mode="r:") as archive:
        with pytest.raises(ValueError):
            validate_archive(archive)


def test_missing_volume_is_rejected_before_restore(tmp_path: Path) -> None:
    buffer = BytesIO()
    with tarfile.open(fileobj=buffer, mode="w"):
        pass
    buffer.seek(0)
    with pytest.raises(ValueError, match="missing"):
        restore_archive(buffer, tmp_path)
    assert list(tmp_path.iterdir()) == []
