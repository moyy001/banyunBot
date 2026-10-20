from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
import stat
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote
from weakref import WeakKeyDictionary, WeakValueDictionary

LEDGER_NAME = ".snapshot-storage.sqlite3"


class SnapshotDownloadStopped(asyncio.CancelledError):
    """A requested stop cancelled discovery/download, never an outgoing send."""


async def finish_safely[T](awaitable: Awaitable[T]) -> T:
    """Let cleanup finish even when cancellation is requested more than once."""
    task = asyncio.ensure_future(awaitable)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        task.result()
        raise


async def storage_io[T](function: Callable[..., T], *args: Any) -> T:
    """to_thread cannot stop a disk mutation: wait for it before caller cleanup."""
    return await finish_safely(asyncio.to_thread(function, *args))


@dataclass(frozen=True)
class SnapshotReservation:
    size: int
    reused: bool


class SnapshotStorage:
    """Single-writer service ledger, stored alongside the snapshots it measures.

    A process' first media access rebuilds in a thread, including orphan .part files.
    Subsequent admissions use O(1) aggregate counters, not SUM/filesystem scans.
    Durable pre-reservations protect concurrent task budgets. A crash may overcount
    until the next rebuild, never silently free an in-progress reservation.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.path = root / LEDGER_NAME
        self._mutex = threading.RLock()
        self._initialized = False

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=10)
        try:
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _safe_path(self, path: Path) -> tuple[str, int]:
        relative = path.relative_to(self.root)
        if len(relative.parts) < 2 or not relative.parts[0].isdecimal():
            raise ValueError("snapshot path is not in a managed task directory")
        task_id = int(relative.parts[0])
        if task_id <= 0 or path.resolve() == self.root or self.root not in path.resolve().parents:
            raise ValueError("snapshot path escapes snapshot root")
        current = path
        while current != self.root:
            if current.is_symlink():
                raise ValueError("snapshot path contains a symbolic link")
            current = current.parent
        return relative.as_posix(), task_id

    def _scan(self) -> list[tuple[str, int, int]]:
        files: list[tuple[str, int, int]] = []
        for task_root in self.root.iterdir():
            if not task_root.name.isdecimal() or int(task_root.name) <= 0:
                continue  # Image-API cache and ledger metadata have separate lifecycles.
            if task_root.is_symlink():
                raise ValueError("snapshot task directory is a symbolic link")
            if not task_root.is_dir():
                continue
            for parent, directories, names in os.walk(task_root, followlinks=False):
                for name in directories:
                    if (Path(parent) / name).is_symlink():
                        raise ValueError("snapshot directory contains a symbolic link")
                for name in names:
                    path = Path(parent) / name
                    relative, task_id = self._safe_path(path)
                    try:
                        info = path.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if not stat.S_ISREG(info.st_mode):
                        raise ValueError("snapshot is not a regular file")
                    files.append((relative, task_id, info.st_size))
        return files

    def rebuild(self) -> None:
        """Explicit reconciliation; caller must quiesce active materializations first."""
        with self._mutex:
            if self._initialized:
                with self._connection() as connection:
                    pending = connection.execute(
                        "SELECT EXISTS(SELECT 1 FROM reservations) "
                        "OR EXISTS(SELECT 1 FROM cache_reservations)"
                    ).fetchone()
                    if pending is not None and pending[0]:
                        raise RuntimeError("cannot reconcile snapshots during active reservations")
            self.root.mkdir(parents=True, exist_ok=True)
            if self.path.is_symlink():
                raise ValueError("snapshot ledger is a symbolic link")
            # A corrupt ledger is not a reason to trust empty counters. Preserve it
            # for diagnosis and reconstruct from the actual managed files instead.
            try:
                with closing(sqlite3.connect(self.path)) as check:
                    if check.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                        raise sqlite3.DatabaseError("invalid snapshot ledger")
            except sqlite3.DatabaseError:
                self.path.replace(self.path.with_name(f"{LEDGER_NAME}.corrupt-{time.time_ns()}"))
            files = self._scan()
            with self._connection() as connection:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS files "
                    "(path TEXT PRIMARY KEY, task_id INTEGER NOT NULL, size INTEGER NOT NULL)"
                )
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS reservations "
                    "(path TEXT PRIMARY KEY, task_id INTEGER NOT NULL, size INTEGER NOT NULL)"
                )
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS totals "
                    "(task_id INTEGER PRIMARY KEY, used INTEGER NOT NULL, "
                    "reserved INTEGER NOT NULL, count INTEGER NOT NULL)"
                )
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT)"
                )
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS disk (id INTEGER PRIMARY KEY, reserved INTEGER)"
                )
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS cache_reservations "
                    "(path TEXT PRIMARY KEY, size INTEGER)"
                )
                connection.execute("DELETE FROM files")
                connection.execute("DELETE FROM reservations")
                connection.execute("DELETE FROM totals")
                connection.execute("DELETE FROM cache_reservations")
                connection.execute("INSERT OR REPLACE INTO disk VALUES (1, 0)")
                connection.executemany("INSERT INTO files VALUES (?, ?, ?)", files)
                totals: dict[int, tuple[int, int]] = {0: (0, 0)}
                for _, task_id, size in files:
                    for key in (0, task_id):
                        used, count = totals.get(key, (0, 0))
                        totals[key] = (used + size, count + 1)
                connection.executemany(
                    "INSERT INTO totals VALUES (?, ?, 0, ?)",
                    [(key, used, count) for key, (used, count) in totals.items()],
                )
                self._touch(connection)
            self._initialized = True

    def _initialize(self) -> None:
        if not self._initialized:
            self.rebuild()

    @staticmethod
    def _touch(connection: sqlite3.Connection) -> None:
        connection.execute(
            "INSERT OR REPLACE INTO metadata VALUES ('updated_at', ?)", (str(time.time()),)
        )

    @staticmethod
    def _adjust(
        connection: sqlite3.Connection,
        task_id: int,
        used: int = 0,
        reserved: int = 0,
        count: int = 0,
    ) -> None:
        for key in (0, task_id):
            connection.execute("INSERT OR IGNORE INTO totals VALUES (?, 0, 0, 0)", (key,))
            connection.execute(
                "UPDATE totals SET used=used+?, reserved=reserved+?, count=count+? WHERE task_id=?",
                (used, reserved, count, key),
            )

    def _account_file(self, connection: sqlite3.Connection, path: Path) -> int | None:
        relative, task_id = self._safe_path(path)
        previous = connection.execute("SELECT size FROM files WHERE path=?", (relative,)).fetchone()
        try:
            info = path.stat(follow_symlinks=False)
        except FileNotFoundError:
            if previous is not None:
                self._adjust(connection, task_id, used=-previous[0], count=-1)
                connection.execute("DELETE FROM files WHERE path=?", (relative,))
            return None
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("snapshot is not a regular file")
        self._adjust(
            connection,
            task_id,
            used=info.st_size - (previous[0] if previous is not None else 0),
            count=0 if previous is not None else 1,
        )
        connection.execute(
            "INSERT OR REPLACE INTO files VALUES (?, ?, ?)", (relative, task_id, info.st_size)
        )
        return info.st_size

    def reserve(
        self,
        path: Path,
        expected: int | None,
        max_media_bytes: int,
        max_task_bytes: int,
        max_total_bytes: int | None,
        min_free_bytes: int,
    ) -> SnapshotReservation:
        with self._mutex:
            self._initialize()
            relative, task_id = self._safe_path(path)
            with self._connection() as connection:
                existing = self._account_file(connection, path)
                if existing is not None:
                    if existing > max_media_bytes:
                        raise ValueError("media exceeds MAX_MEDIA_BYTES")
                    self._touch(connection)
                    return SnapshotReservation(existing, reused=True)
                partial = path.with_name(path.name + ".part")
                # Restart reconciliation counts an orphan part. Remove it only once
                # the same task lock has established that no current writer owns it.
                partial.unlink(missing_ok=True)
                self._account_file(connection, partial)
                if expected is not None and (expected < 0 or expected > max_media_bytes):
                    raise ValueError("media exceeds MAX_MEDIA_BYTES")
                connection.execute("INSERT OR IGNORE INTO totals VALUES (?, 0, 0, 0)", (task_id,))
                used, reserved = connection.execute(
                    "SELECT used, reserved FROM totals WHERE task_id=?", (task_id,)
                ).fetchone()
                total_used, total_reserved = connection.execute(
                    "SELECT used, reserved FROM totals WHERE task_id=0"
                ).fetchone()
                task_available = max_task_bytes - used - reserved
                total_available = (
                    max_total_bytes - total_used - total_reserved
                    if max_total_bytes is not None
                    else max_media_bytes
                )
                wanted = expected if expected is not None else 1
                if task_available < wanted:
                    raise ValueError(f"task {task_id} exceeds MAX_TASK_SNAPSHOT_BYTES")
                if total_available < wanted:
                    raise ValueError("snapshots exceed MAX_TOTAL_SNAPSHOT_BYTES")
                disk_reserved = connection.execute(
                    "SELECT reserved FROM disk WHERE id=1"
                ).fetchone()[0]
                disk_available = shutil.disk_usage(self.root).free - min_free_bytes - disk_reserved
                if disk_available < wanted:
                    raise OSError("insufficient free disk space for media snapshot")
                allowance = (
                    expected
                    if expected is not None
                    else min(max_media_bytes, task_available, total_available, disk_available)
                )
                connection.execute(
                    "INSERT INTO reservations VALUES (?, ?, ?)", (relative, task_id, allowance)
                )
                self._adjust(connection, task_id, reserved=allowance)
                connection.execute("UPDATE disk SET reserved=reserved+? WHERE id=1", (allowance,))
                self._touch(connection)
            path.parent.mkdir(parents=True, exist_ok=True)
            self._safe_path(path)
            return SnapshotReservation(allowance, reused=False)

    def settle(self, path: Path, remove: bool = False) -> int:
        """Commit actual bytes; failed unlink is charged, not silently forgotten."""
        with self._mutex:
            self._initialize()
            relative, task_id = self._safe_path(path)
            first_error: OSError | None = None
            with self._connection() as connection:
                reservation = connection.execute(
                    "SELECT size FROM reservations WHERE path=?", (relative,)
                ).fetchone()
                for candidate in (path, path.with_name(path.name + ".part")):
                    if remove and reservation is not None:
                        try:
                            candidate.unlink(missing_ok=True)
                        except OSError as exc:
                            first_error = first_error or exc
                    self._account_file(connection, candidate)
                if reservation is not None:
                    self._adjust(connection, task_id, reserved=-reservation[0])
                    connection.execute(
                        "UPDATE disk SET reserved=reserved-? WHERE id=1", (reservation[0],)
                    )
                    connection.execute("DELETE FROM reservations WHERE path=?", (relative,))
                row = connection.execute(
                    "SELECT size FROM files WHERE path=?", (relative,)
                ).fetchone()
                self._touch(connection)
            if first_error is not None:
                raise first_error
            return int(row[0]) if row is not None else 0

    def reserve_cache(self, path: Path, size: int, min_free_bytes: int) -> bool:
        """Reserve shared disk headroom, without charging cache to task/global budgets."""
        with self._mutex:
            self._initialize()
            relative = path.relative_to(self.root)
            if not relative.parts or relative.parts[0] != ".image-api":
                raise ValueError("cache path must be inside .image-api")
            current = path
            while current != self.root:
                if current.is_symlink():
                    raise ValueError("cache path contains a symbolic link")
                current = current.parent
            if self.root not in path.resolve().parents:
                raise ValueError("cache path escapes snapshot root")
            if path.exists():
                if not path.is_file():
                    raise ValueError("cache is not a regular file")
                return False
            with self._connection() as connection:
                reserved = connection.execute("SELECT reserved FROM disk WHERE id=1").fetchone()[0]
                if shutil.disk_usage(self.root).free - min_free_bytes - reserved < size:
                    raise OSError("insufficient free disk space for image cache")
                connection.execute(
                    "INSERT INTO cache_reservations VALUES (?, ?)", (relative.as_posix(), size)
                )
                connection.execute("UPDATE disk SET reserved=reserved+? WHERE id=1", (size,))
            path.parent.mkdir(parents=True, exist_ok=True)
            return True

    def settle_cache(self, path: Path, remove: bool = False) -> None:
        with self._mutex:
            self._initialize()
            relative = path.relative_to(self.root).as_posix()
            with self._connection() as connection:
                reservation = connection.execute(
                    "SELECT size FROM cache_reservations WHERE path=?", (relative,)
                ).fetchone()
                if reservation is None:
                    return
                partial = path.with_name(path.name + ".part")
                if remove:
                    # If unlink fails retain the durable disk reservation until restart.
                    partial.unlink(missing_ok=True)
                    path.unlink(missing_ok=True)
                connection.execute("DELETE FROM cache_reservations WHERE path=?", (relative,))
                connection.execute(
                    "UPDATE disk SET reserved=reserved-? WHERE id=1", (reservation[0],)
                )

    def purge(self, path: Path) -> bool:
        """Maintenance deletion and its decrement are serialized with admissions."""
        with self._mutex:
            relative, _ = self._safe_path(path)
            if not self._initialized and not self.path.exists():
                # Legacy cleanup need not create a ledger just to delete one file.
                try:
                    path.unlink()
                    return True
                except FileNotFoundError:
                    return False
            self._initialize()
            with self._connection() as connection:
                if connection.execute(
                    "SELECT 1 FROM reservations WHERE path=?", (relative,)
                ).fetchone():
                    return False
                try:
                    path.unlink()
                except FileNotFoundError:
                    self._account_file(connection, path)
                    self._touch(connection)
                    return False
                self._account_file(connection, path)
                self._touch(connection)
                return True


_stores: dict[Path, SnapshotStorage] = {}
_stores_mutex = threading.Lock()


def snapshot_storage(root: Path) -> SnapshotStorage:
    root = root.resolve()
    with _stores_mutex:
        return _stores.setdefault(root, SnapshotStorage(root))


_task_locks: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, Path, str], asyncio.Lock] = (
    WeakValueDictionary()
)


def snapshot_lock(root: Path, identity: int | str) -> asyncio.Lock:
    key = (asyncio.get_running_loop(), root, str(identity))
    return _task_locks.setdefault(key, asyncio.Lock())


def write_snapshot_file(path: Path, data: bytes, private: bool = False) -> None:
    partial = path.with_name(path.name + ".part")
    with partial.open("wb") as stream:
        if private:
            os.chmod(partial, 0o600)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    partial.replace(path)


async def save_snapshot_bytes(
    snapshot_root: Path,
    task_id: int,
    path: Path,
    data: bytes,
    *,
    max_task_snapshot_bytes: int,
    max_total_snapshot_bytes: int | None,
    min_free_disk_bytes: int,
) -> int:
    """Store an immutable derived snapshot through the same budget as downloads."""
    root = await storage_io(snapshot_root.resolve)
    path = await storage_io(path.absolute)
    store = snapshot_storage(root)
    _, actual_task_id = await storage_io(store._safe_path, path)
    if actual_task_id != task_id:
        raise ValueError("snapshot task does not match destination task")
    async with snapshot_lock(root, task_id):
        try:
            reservation = await storage_io(
                store.reserve,
                path,
                len(data),
                2**63 - 1,  # Derived snapshots have no separate media-size policy.
                max_task_snapshot_bytes,
                max_total_snapshot_bytes,
                min_free_disk_bytes,
            )
            if reservation.reused:
                # Callers must use content-addressed names; existing bytes stay frozen.
                return reservation.size
            await storage_io(write_snapshot_file, path, data)
            return await storage_io(store.settle, path)
        except BaseException:
            await storage_io(store.settle, path, True)
            raise


async def save_cache_bytes(
    snapshot_root: Path, path: Path, data: bytes, *, min_free_disk_bytes: int
) -> int:
    """Content-addressed cache writes share disk reservations, not task quota."""
    root = await storage_io(snapshot_root.resolve)
    path = await storage_io(path.absolute)
    store = snapshot_storage(root)
    async with snapshot_lock(root, str(path)):
        try:
            created = await storage_io(store.reserve_cache, path, len(data), min_free_disk_bytes)
            if not created:
                return await storage_io(lambda: path.stat().st_size)
            await storage_io(write_snapshot_file, path, data, True)
            await storage_io(store.settle_cache, path)
            return len(data)
        except BaseException:
            await storage_io(store.settle_cache, path, True)
            raise


def inspect_usage(root: Path) -> dict[str, object]:
    """Read counters only: no directories, scans, or ledger creation on a status page."""
    path = root / LEDGER_NAME
    if not path.is_file() or path.is_symlink():
        return {"state": "unknown", "used_bytes": None, "reserved_bytes": None, "file_count": None}
    try:
        uri = f"file:{quote(str(path.absolute().as_posix()), safe='/:')}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.2)) as connection:
            connection.execute("PRAGMA query_only=ON")
            row = connection.execute(
                "SELECT used, reserved, count FROM totals WHERE task_id=0"
            ).fetchone()
            timestamp = connection.execute(
                "SELECT value FROM metadata WHERE key='updated_at'"
            ).fetchone()
            disk_reserved = connection.execute("SELECT reserved FROM disk WHERE id=1").fetchone()
            if row is None:
                raise sqlite3.DatabaseError("missing ledger totals")
            return {
                "state": "ready",
                "used_bytes": row[0],
                "reserved_bytes": row[1],
                "file_count": row[2],
                "disk_reserved_bytes": disk_reserved[0] if disk_reserved is not None else 0,
                "updated_at": float(timestamp[0]) if timestamp is not None else None,
            }
    except (sqlite3.Error, OSError, ValueError):
        return {
            "state": "unavailable",
            "used_bytes": None,
            "reserved_bytes": None,
            "file_count": None,
        }


class _DownloadPool:
    def __init__(self) -> None:
        self.condition = asyncio.Condition()
        self.active = 0
        self.limit = 2

    async def acquire(self, limit: int) -> None:
        async with self.condition:
            self.limit = limit
            await self.condition.wait_for(lambda: self.active < self.limit)
            self.active += 1

    async def release(self) -> None:
        async with self.condition:
            self.active -= 1
            self.condition.notify_all()


_pools: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[Path, _DownloadPool]] = (
    WeakKeyDictionary()
)


def download_pool(root: Path) -> _DownloadPool:
    pools = _pools.setdefault(asyncio.get_running_loop(), {})
    return pools.setdefault(root, _DownloadPool())
