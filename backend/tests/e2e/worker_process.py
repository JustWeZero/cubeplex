"""Run a Celery worker with only the model provider replaced."""

import os
from typing import Any

from cubeloop.providers.faux import FauxProvider, faux_assistant_message, faux_text
from pytest import MonkeyPatch

from cubeplex.workers.celery_app import app


def provider(*args: Any, **kwargs: Any) -> FauxProvider:
    model = FauxProvider(provider_id="worker")
    model.set_responses([faux_assistant_message([faux_text("worker reply")], stop_reason="stop")])
    return model


if __name__ == "__main__":
    with MonkeyPatch.context() as patch:
        patch.setattr("cubeplex.llm.builder.build_provider", provider)
        app.worker_main(
            [
                "worker",
                "-P",
                "solo" if os.name == "nt" else "prefork",
                "-c",
                "1",
                "-Q",
                os.environ["TEST_QUEUE"],
                "--without-gossip",
                "--without-mingle",
            ]
        )
