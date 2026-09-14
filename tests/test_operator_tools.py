from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from relay.domain import BatchStatus, TaskStatus
from relay.operator_tools import candidate_rules, storage_status, task_health
from relay.rules import InvalidRule


@pytest.mark.parametrize(
    "status,paused,loaded,head,expected",
    [
        (TaskStatus.RUNNING, False, True, None, "idle"),
        (TaskStatus.RUNNING, True, True, {"status": BatchStatus.QUEUED}, "paused"),
        (TaskStatus.RUNNING, False, False, {"status": BatchStatus.QUEUED}, "unloaded"),
        (TaskStatus.ERROR, False, True, None, "blocked"),
        (TaskStatus.COMPLETED, False, False, None, "completed"),
        (TaskStatus.COMPLETED, False, True, {"status": BatchStatus.QUEUED}, "inconsistent"),
    ],
)
def test_task_health_states(status, paused, loaded, head, expected):
    task = SimpleNamespace(
        status=status, paused=paused, blocked_batch_id=None, last_delivery_succeeded_at=None
    )
    assert task_health(task, head, loaded=loaded, now=datetime.now(UTC))["state"] == expected


def test_health_waiting_and_stalled_distinguish_normal_pacing():
    now = datetime.now(UTC)
    task = SimpleNamespace(
        status=TaskStatus.RUNNING,
        paused=False,
        blocked_batch_id=None,
        last_delivery_succeeded_at=now - timedelta(hours=1),
    )
    head = {
        "status": BatchStatus.QUEUED,
        "created_at": now - timedelta(hours=1),
        "due_at": now + timedelta(days=2),
    }
    assert task_health(task, head, loaded=True, now=now)["state"] == "scheduled"
    head["due_at"] = now - timedelta(minutes=10)
    assert task_health(task, head, loaded=True, now=now)["state"] == "suspected_stalled"
    task.last_delivery_succeeded_at = now - timedelta(seconds=1)
    assert task_health(task, head, loaded=True, now=now)["state"] == "queued"


def test_storage_check_does_not_create_missing_directories(tmp_path):
    path = tmp_path / "missing" / "nested"
    result = storage_status(path)
    assert result["status"] in ("ok", "low")
    assert result["exists"] is False
    assert not path.exists()


def test_preview_rule_count_is_bounded():
    with pytest.raises(InvalidRule):
        candidate_rules([{"pattern": "a", "replacement": "b"}] * 21)
