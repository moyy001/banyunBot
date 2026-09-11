from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime

from relay.config import get_settings


def health() -> int:
    settings = get_settings()
    path = settings.health_file
    if not path.is_file():
        print(f"unhealthy: heartbeat missing: {path}", file=sys.stderr)
        return 1
    age = datetime.now(UTC).timestamp() - path.stat().st_mtime
    maximum = max(90, settings.maintenance_interval_seconds * 3)
    if age > maximum:
        print(f"unhealthy: heartbeat age={age:.1f}s max={maximum}s", file=sys.stderr)
        return 1
    print(f"healthy: heartbeat age={age:.1f}s")
    return 0


def config_check() -> int:
    settings = get_settings()
    if not settings.admin_user_ids:
        print("invalid: ADMIN_USER_IDS is empty", file=sys.stderr)
        return 1
    print(f"configuration valid: admins={len(settings.admin_user_ids)} env={settings.app_env}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m relay.cli")
    parser.add_argument("command", choices=("health", "config-check"))
    args = parser.parse_args()
    raise SystemExit(health() if args.command == "health" else config_check())


if __name__ == "__main__":
    main()
