"""Loopback-only Chat Completions fixture for the opt-in Hermes gateway test."""

import argparse
import asyncio
import json
import os
import secrets
import time

from aiohttp import web

MODEL = "Qwen3.8-27B-w8a8"


async def models(request: web.Request) -> web.Response:
    return web.json_response({"object": "list", "data": [{"id": MODEL, "object": "model"}]})


async def complete(request: web.Request) -> web.StreamResponse:
    if not secrets.compare_digest(
        request.headers.get("Authorization", ""), "Bearer " + os.environ["HERMES_MODEL_API_KEY"]
    ):
        raise web.HTTPUnauthorized()
    body = await request.json()
    inputs = [str(m["content"]) for m in body["messages"] if m["role"] == "user"]
    if body["model"] != MODEL or not inputs or any("private" in text for text in inputs):
        raise web.HTTPBadRequest()
    text = inputs[-1]
    if "demo-p6-refuse" in text:
        return web.json_response(
            {"error": {"message": "Test refusal", "type": "invalid_request_error"}}, status=400
        )
    if "demo-p6-slow" in text:
        await asyncio.sleep(22)  # Exceed the default 20-second read timeout.
    elif "demo-p6-cancel" in text:
        await asyncio.sleep(7)
    turns = sum("demo-p6-" in item for item in inputs)
    reply = f"offline-done-{turns}"
    metadata = {
        "id": "chatcmpl-" + secrets.token_hex(8),
        "created": int(time.time()),
        "model": MODEL,
    }
    if not body.get("stream"):
        message = {"role": "assistant", "content": reply}
        choice = {"index": 0, "message": message, "finish_reason": "stop"}
        return web.json_response({**metadata, "object": "chat.completion", "choices": [choice]})
    response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
    await response.prepare(request)
    for part in ({"role": "assistant"}, {"content": "offline"}, {"content": reply[7:]}, {}):
        choice = {"index": 0, "delta": part, "finish_reason": None if part else "stop"}
        event = {**metadata, "object": "chat.completion.chunk", "choices": [choice]}
        await response.write(f"data: {json.dumps(event)}\n\n".encode())
    await response.write(b"data: [DONE]\n\n")
    return response


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    if not os.getenv("HERMES_MODEL_API_KEY"):
        parser.error("Set a fresh HERMES_MODEL_API_KEY for this test")
    app = web.Application()
    app.router.add_get("/v1/models", models)
    app.router.add_post("/v1/chat/completions", complete)
    web.run_app(app, host="127.0.0.1", port=args.port, access_log=None)
