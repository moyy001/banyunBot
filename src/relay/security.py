from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from relay.config import Settings


class Operation(StrEnum):
    VIEW = "view"
    CREATE_TASK = "create_task"
    UPDATE_TASK = "update_task"
    PAUSE_TASK = "pause_task"
    RETRY_FAILED = "retry_failed"
    DELETE_TASK = "delete_task"
    EXPORT_BACKUP = "export_backup"
    IMPORT_BACKUP = "import_backup"


@dataclass(slots=True, frozen=True)
class AuthorizationDecision:
    allowed: bool
    reason: str


class AdminAuthorizer:
    """All current management operations require the static administrator role."""

    def __init__(self, settings: Settings) -> None:
        self._admins = settings.admin_user_ids

    def decide(self, user_id: int | None, operation: Operation) -> AuthorizationDecision:
        if user_id is None:
            return AuthorizationDecision(False, "missing_user_identity")
        if user_id not in self._admins:
            return AuthorizationDecision(False, f"not_admin:{operation}")
        return AuthorizationDecision(True, "admin_whitelist")


def redact_secret(value: str, visible_suffix: int = 0) -> str:
    """Return only a presence marker; useful for status pages and startup logs."""
    if not value:
        return "<missing>"
    if visible_suffix <= 0:
        return "<configured>"
    suffix = value[-visible_suffix:]
    return f"<configured:***{suffix}>"
