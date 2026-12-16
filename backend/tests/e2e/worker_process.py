"""Run a Celery worker with only the model provider replaced."""

import asyncio
import os
from typing import Any

from cubeloop.providers.faux import FauxProvider, faux_assistant_message, faux_text, faux_tool_call
from pytest import MonkeyPatch

from cubeplex.workers.celery_app import app


def provider(snap: Any, slug: str, **kwargs: Any) -> FauxProvider:
    model = FauxProvider(provider_id=slug)
    model.set_responses([faux_assistant_message([faux_text("worker reply")], stop_reason="stop")])
    if os.getenv("MODE") == "profile":

        async def answer(messages: Any, *args: Any) -> Any:
            assert "internal-only" not in str(messages)
            if "hold" in str(messages[-1].content):
                await asyncio.sleep(2)
            return faux_assistant_message("worker reply")

        model.set_responses([answer])
    if os.getenv("MODE") == "read_inbox":

        def reviewed(messages: Any, *args: Any) -> Any:
            assert "inspect receipt" in str(messages)
            return faux_assistant_message("receipt reviewed")

        model.set_responses(
            [
                faux_assistant_message(
                    faux_tool_call("read_task_inbox", {}), stop_reason="tool_use"
                ),
                reviewed,
            ]
        )
    if os.getenv("MODE") == "files":
        model.set_responses(
            [
                *[
                    faux_assistant_message(
                        faux_tool_call(
                            "publish_file",
                            {"name": "notes.txt", "expected_version": version, "content": content},
                        ),
                        stop_reason="tool_use",
                    )
                    for version, content in [(0, "one"), (0, "wrong"), (1, "two")]
                ],
                faux_assistant_message("worker reply"),
            ]
        )
    if os.getenv("MODE") == "delegate":
        model.set_responses(
            [
                faux_assistant_message(
                    faux_tool_call(
                        "delegate_task",
                        {
                            "content": "collect",
                            "agent_id": "supervisor",
                        },
                    ),
                    stop_reason="tool_use",
                ),
                faux_assistant_message("worker reply"),
            ]
        )
    if os.getenv("MODE") == "ask":
        model.set_responses(
            [
                faux_assistant_message(
                    faux_tool_call(
                        "ask_user", {"questions": [{"key": "choice", "prompt": "Continue?"}]}
                    ),
                    stop_reason="tool_use",
                )
            ]
        )
    if os.getenv("MODE") == "steer":
        from redis.asyncio import Redis

        from cubeplex.config import config

        async def gated(*args: Any) -> Any:
            async with Redis.from_url(config.get("redis.url")) as redis:
                assert await redis.blpop(os.environ["TEST_QUEUE"], timeout=10)
            return faux_assistant_message("first response")

        def follow_up(messages: Any, *args: Any) -> Any:
            assert "focus now" in str(messages)
            return faux_assistant_message("worker reply")

        model.set_responses([gated, follow_up])
    if os.getenv("MODE") == "cancel":

        async def blocked(*args: Any) -> Any:
            await asyncio.Event().wait()

        model.set_responses([blocked])
    return model


if __name__ == "__main__":
    if os.getenv("MODE") == "cancel":
        from cubeplex.config import config

        # Keep Celery's configured broker but isolate this subscriber from API wakeups.
        config.set("redis.key_prefix", os.environ["TEST_QUEUE"])
    from cubeplex.config import config

    config.set("multi_agent.workspace_ids", [os.environ["TEST_WS"]])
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
                "-n",
                f"{os.environ['TEST_QUEUE']}-{os.getpid()}@%h",
                "--without-gossip",
                "--without-mingle",
            ]
        )
