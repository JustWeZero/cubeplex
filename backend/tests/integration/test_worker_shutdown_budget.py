"""Check worker startup with and without a deployment shutdown deadline."""

import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize("grace", [None, "1320", "2460"])
def test_prefork_fits_within_the_deployment_shutdown_budget(grace: str | None) -> None:
    env = {
        **os.environ,
        "CUBEPLEX_MULTI_AGENT__BROKER_URL": "redis://broker.test:6379/0",
        "CUBEPLEX_MULTI_AGENT__ATTEMPT_TIMEOUT_SECONDS": "2400",
    }
    key = "CUBEPLEX_MULTI_AGENT__STOP_GRACE_SECONDS"
    if grace is None:
        env.pop(key, None)
    else:
        env[key] = grace

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from cubeplex.workers.celery_app import app; print(app.conf.task_time_limit)",
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    if grace == "1320":
        assert result.returncode != 0
        assert "WORKER_STOP_GRACE_SECONDS" in result.stderr
        assert "2460" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "2460"
