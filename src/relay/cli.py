from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime

from relay.config import get_settings
from relay.deployment import pause_for_upgrade
from relay.runtime_health import read_health


def health(*, readiness: bool = False, deployment: bool = False) -> int:
    settings = get_settings()
    path = settings.health_file
    maximum = max(90, settings.maintenance_interval_seconds * 3)
    value = read_health(path, maximum, now=datetime.now(UTC))
    waiting = deployment and value.get("state") == "waiting_account"
    if not value["live"] or (readiness and not value["ready"] and not waiting):
        print(f"unhealthy: {value['state']}", file=sys.stderr)
        return 1
    print(f"healthy: {value['state']} ready={str(bool(value['ready'])).lower()}")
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
    parser.add_argument(
        "command", choices=("health", "ready", "deploy-ready", "pause-for-upgrade", "config-check")
    )
    args = parser.parse_args()
    if args.command == "pause-for-upgrade":
        print(
            json.dumps(
                {
                    "paused_task_ids": asyncio.run(pause_for_upgrade(get_settings())),
                    "manual_resume_required": True,
                }
            )
        )
        return
    raise SystemExit(
        config_check()
        if args.command == "config-check"
        else health(
            readiness=args.command in {"ready", "deploy-ready"},
            deployment=args.command == "deploy-ready",
        )
    )


if __name__ == "__main__":
    main()
