from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from relay import __version__


def read_health(path: Path, maximum_age: float, *, now: datetime | None = None) -> dict[str, Any]:
    """Liveness is distinct from readiness; support old plain heartbeat files."""
    current = now or datetime.now(UTC)
    try:
        raw = path.read_text(encoding="utf-8")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            if raw.strip():
                return {"live": False, "ready": False, "state": "heartbeat_invalid"}
            payload = None
        if isinstance(payload, dict) and payload.get("updated_at"):
            updated = datetime.fromisoformat(str(payload["updated_at"]))
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=UTC)
            age = max(0.0, (current - updated).total_seconds())
            if age > maximum_age:
                return {
                    "live": False,
                    "ready": False,
                    "state": "heartbeat_stale",
                    "age_seconds": age,
                }
            if not isinstance(payload.get("live"), bool) or not isinstance(
                payload.get("ready"), bool
            ):
                return {"live": False, "ready": False, "state": "heartbeat_invalid"}
            return {**payload, "age_seconds": age}
        if payload is not None:
            return {"live": False, "ready": False, "state": "heartbeat_invalid"}
        age = max(0.0, current.timestamp() - path.stat().st_mtime)
        return {
            "live": age <= maximum_age,
            "ready": age <= maximum_age,
            "state": "legacy",
            "age_seconds": age,
        }
    except (OSError, ValueError, TypeError):
        return {"live": False, "ready": False, "state": "heartbeat_missing_or_invalid"}


class RuntimeHealth:
    def __init__(self, path: Path, *, interval: float = 15.0) -> None:
        self.path = path
        self.interval = interval
        self.state = "starting"
        self.started_at = datetime.now(UTC)
        self.components: dict[str, asyncio.Task[Any]] = {}
        self.readiness_checks: dict[str, Callable[[], bool]] = {}
        self.task: asyncio.Task[None] | None = None

    def snapshot(self) -> dict[str, Any]:
        components = {
            name: "cancelled" if task.cancelled() else "exited" if task.done() else "running"
            for name, task in self.components.items()
        }
        live = self.state != "stopping" and all(value == "running" for value in components.values())
        checks = {name: check() for name, check in self.readiness_checks.items()}
        ready = live and self.state == "ready" and all(checks.values())
        return {
            "live": live,
            "ready": ready,
            "state": ("degraded" if self.state == "ready" and not ready else self.state)
            if live
            else "critical_component_exited",
            "version": __version__,
            "started_at": self.started_at.isoformat(),
            "updated_at": datetime.now(UTC).isoformat(),
            "components": components,
            "readiness_checks": checks,
        }

    def publish(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + ".pending")
        temporary.write_text(json.dumps(self.snapshot()), encoding="utf-8")
        os.replace(temporary, self.path)

    def start(self) -> None:
        self.publish()
        self.task = asyncio.create_task(self.run(), name="relay-health-publisher")

    async def run(self) -> None:
        while True:
            self.publish()
            await asyncio.sleep(self.interval)

    async def close(self) -> None:
        self.state = "stopping"
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.publish()


async def guarded[T](awaitable: Awaitable[T], components: Mapping[str, asyncio.Task[Any]]) -> T:
    """A critical task ending must not be silently detached, even before reader login."""
    operation = asyncio.ensure_future(awaitable)
    try:
        done, _ = await asyncio.wait(
            [operation, *components.values()], return_when=asyncio.FIRST_COMPLETED
        )
        for name, task in components.items():
            if task in done:
                cause = None if task.cancelled() else task.exception()
                raise RuntimeError(f"critical component exited: {name}") from cause
        return await operation
    finally:
        if not operation.done():
            operation.cancel()
            await asyncio.gather(operation, return_exceptions=True)
