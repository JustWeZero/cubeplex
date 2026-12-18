from datetime import UTC, datetime, timedelta

from cubeplex.models import ExecutionAttempt
from cubeplex.services.orchestration.limits import project


def test_missing_history_differs_from_a_measured_zero() -> None:
    now = datetime.now(UTC)
    attempt = ExecutionAttempt(
        intent={"autonomous": True},
        status="completed",
        created_at=now,
        deadline=now + timedelta(seconds=45),
    )
    assert project(attempt, now, 1800)["timing"] is None
    attempt.status = "queued"
    view = project(attempt, now, 1800)
    assert view["timing"]["queue"] == 0
    assert view["timing_live_seconds"] == 45
