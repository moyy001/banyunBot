from __future__ import annotations

from relay.maintenance import MaintenanceService


def test_snapshot_cleanup_is_confined_to_snapshot_root(tmp_path) -> None:
    root = tmp_path / "snapshots"
    inside = root / "1" / "message-1" / "1.bin"
    outside = tmp_path / "outside.bin"
    inside.parent.mkdir(parents=True)
    inside.write_bytes(b"inside")
    outside.write_bytes(b"outside")
    rows = [
        (1, [{"media": {"kind": "snapshot", "path": str(inside)}}]),
        (2, [{"media": {"kind": "snapshot", "path": str(outside)}}]),
    ]

    purged = MaintenanceService._purge_snapshot_files(rows, root)

    assert purged == 1
    assert not inside.exists()
    assert outside.read_bytes() == b"outside"
