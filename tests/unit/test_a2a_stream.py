# -*- coding: utf-8 -*-
# pylint: disable=unused-argument
"""Exercise A2A streaming through JSON-RPC and the task store."""
import asyncio
import json

import pytest
from a2a.types import AgentCapabilities
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from agentscope_runtime.engine.deployers.adapter.a2a import (
    A2AFastAPIDefaultAdapter,
    AgentCardWithRuntimeConfig,
)
from agentscope_runtime.engine.schemas.agent_schemas import (
    AgentResponse,
    DataContent,
    Error,
    ImageContent,
    Message,
    MessageType,
    Role,
    RunStatus,
    TextContent,
)


def make_app(run, **config):
    app = FastAPI()
    adapter = A2AFastAPIDefaultAdapter(
        agent_name="Example",
        agent_description="Local test",
        a2a_config=AgentCardWithRuntimeConfig(
            host="localhost",
            **config,
        ),
    )
    adapter.add_endpoint(app, run)
    return app


def client(app):
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        timeout=5,
    )


def request_body(method="message/stream", text="hello", context="chat"):
    return {
        "jsonrpc": "2.0",
        "id": 7,
        "method": method,
        "params": {
            "message": {
                "role": "user",
                "messageId": "question",
                "contextId": context,
                "parts": [{"kind": "text", "text": text}],
            },
        },
    }


def parse_sse(body):
    for line in body.splitlines():
        if line.startswith("data:"):
            payload = json.loads(line[5:])
            assert payload["id"] == 7
            assert "error" not in payload, payload
            yield payload["result"]


async def stream(http, **kwargs):
    response = await http.post("/a2a", json=request_body(**kwargs))
    response.raise_for_status()
    assert "text/event-stream" in response.headers["content-type"]
    events = list(parse_sse(response.text))
    assert events, response.text
    return events


def artifacts(events):
    return [e for e in events if e["kind"] == "artifact-update"]


def text_chunks(events):
    return [
        part["text"]
        for event in artifacts(events)
        for part in event["artifact"]["parts"]
        if part["kind"] == "text"
    ]


async def retrieve(http, task_id):
    response = await http.post(
        "/a2a",
        json={
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tasks/get",
            "params": {"id": task_id},
        },
    )
    response.raise_for_status()
    return response.json()["result"]


def assistant(message_id="answer", **kwargs):
    return Message(id=message_id, role=Role.ASSISTANT, **kwargs)


def delta(message_id, text, index=0):
    return TextContent(
        msg_id=message_id,
        text=text,
        index=index,
        delta=True,
    ).in_progress()


async def chat(request):
    # The runtime emits a content snapshot, then a message snapshot and
    # finally the same message inside a response. Only send each delta once.
    response = AgentResponse()
    yield response.in_progress()
    message = assistant()
    yield message.in_progress()
    yield message.add_delta_content(TextContent(text="hello", delta=True))
    yield message.add_delta_content(
        TextContent(index=0, text=" world", delta=True),
    )
    yield message.content_completed(0)
    yield message.completed()
    response.add_new_message(message)
    yield response.completed()


@pytest.mark.parametrize(
    "config,expected",
    [
        ({}, False),
        ({"streaming": True}, True),
        ({"agent_card": {"capabilities": {"streaming": True}}}, True),
        (
            {
                "streaming": False,
                "agent_card": {
                    "capabilities": AgentCapabilities(streaming=True),
                },
            },
            False,
        ),
    ],
)
async def test_card_matches_runtime_configuration(config, expected):
    async with client(make_app(chat, **config)) as http:
        response = await http.get("/.well-known/agent-card.json")
        assert response.status_code == 200
        caps = response.json()["capabilities"]
        assert caps["streaming"] is expected
        assert not caps["pushNotifications"]
        assert not caps["stateTransitionHistory"]


async def test_stream_round_trip():
    async with client(make_app(chat, streaming=True)) as http:
        events = await stream(http)
        assert events[0]["kind"] == "task"
        task_id = events[0]["id"]
        assert events[0]["status"]["state"] == "submitted"
        assert events[0]["history"][0]["messageId"] == "question"
        assert all(e["contextId"] == "chat" for e in events)
        assert all(e["taskId"] == task_id for e in events[1:])
        assert [e["status"]["state"] for e in events[1:] if "status" in e] == [
            "working",
            "completed",
        ]
        assert [e for e in events if e.get("final")] == [events[-1]]
        assert text_chunks(events) == ["hello", " world"]
        chunks = artifacts(events)
        assert all(c["artifact"]["artifactId"] == "answer" for c in chunks)
        assert not chunks[0]["append"]
        assert all(c["append"] for c in chunks[1:])
        assert not any(c["lastChunk"] for c in chunks[:-1])
        assert chunks[-1]["lastChunk"]
        task = await retrieve(http, task_id)
        assert task["status"]["state"] == "completed"
        (result,) = task["artifacts"]
        assert [p["text"] for p in result["parts"]] == ["hello", " world"]


@pytest.mark.parametrize("enabled", [False, True])
async def test_send_returns_a_single_message(enabled):
    async with client(make_app(chat, streaming=enabled)) as http:
        response = await http.post("/a2a", json=request_body("message/send"))
        assert response.status_code == 200
        result = response.json()["result"]
        assert result["kind"] == "message"
        assert result["role"] == "agent"
        assert result["parts"] == [{"kind": "text", "text": "hello world"}]


async def test_delivery_does_not_wait_for_completion():
    # ASGITransport buffers the entire body. Drive ASGI directly so that
    # collecting the answer and simulating a stream afterwards would hang.
    first_chunk = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()
    messages = []

    async def run(request):
        try:
            yield assistant().in_progress()
            yield delta("answer", "first")
            await release.wait()
            yield delta("answer", " second")
            yield AgentResponse().completed()
        finally:
            closed.set()

    app = make_app(run, streaming=True)
    request = json.dumps(request_body()).encode()
    incoming = asyncio.Queue()
    incoming.put_nowait({"type": "http.request", "body": request})

    async def send(message):
        if message["type"] == "http.response.body":
            messages.append(message.get("body", b""))
            if b'"first"' in b"".join(messages):
                first_chunk.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "path": "/a2a",
        "scheme": "http",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
    }
    sender = asyncio.create_task(app(scope, incoming.get, send))
    try:
        await asyncio.wait_for(first_chunk.wait(), timeout=5)
        assert not sender.done()
        assert not closed.is_set()
        received = list(parse_sse(b"".join(messages).decode()))
        assert text_chunks(received) == ["first"]
    finally:
        release.set()
        await asyncio.wait_for(sender, timeout=5)
    await asyncio.wait_for(closed.wait(), timeout=5)
    events = list(parse_sse(b"".join(messages).decode()))
    assert text_chunks(events) == ["first", " second"]
    assert events[-1]["final"]


async def test_concurrent_runs_can_share_message_ids():
    arrived = asyncio.Queue()
    release = asyncio.Event()

    async def run(request):
        assert request.stream is True
        text = request.input[0].get_text_content()
        yield assistant().in_progress()
        yield delta("answer", text)
        arrived.put_nowait(request)
        await release.wait()
        yield AgentResponse(
            output=[assistant(content=[TextContent(text=text + "!")])],
        ).completed()

    async with client(make_app(run, streaming=True)) as http:
        calls = [
            asyncio.create_task(stream(http, text=name, context=name))
            for name in ("blue", "green")
        ]
        calls.append(
            asyncio.create_task(
                http.post(
                    "/a2a",
                    json=request_body("message/send", "red", "red"),
                ),
            ),
        )
        try:
            requests = [
                await asyncio.wait_for(arrived.get(), timeout=5) for _ in calls
            ]
        finally:
            release.set()
            blue, green, red = await asyncio.wait_for(
                asyncio.gather(*calls),
                timeout=5,
            )

        task_ids = {r.session_id: r.response_id for r in requests}
        assert len(set(task_ids.values())) == 3
        assert red.json()["result"]["parts"][0]["text"] == "red!"
        for name, events in [("blue", blue), ("green", green)]:
            assert events[0]["id"] == task_ids[name]
            assert all(e["contextId"] == name for e in events)
            assert text_chunks(events) == [name, "!"]


async def test_interleaved_artifacts_and_internal_messages():
    async def run(request):
        hidden = assistant("hidden", type=MessageType.REASONING)
        call = assistant("call", type=MessageType.FUNCTION_CALL)
        yield hidden.in_progress()
        yield delta("hidden", "private reasoning")
        yield call.in_progress()
        yield delta("call", "internal arguments")
        yield delta("orphan", "no message")
        yield Message(id="user", role=Role.USER).in_progress()
        yield delta("user", "client input")
        yield assistant("first").in_progress()
        yield assistant("second").in_progress()
        yield delta("second", "B")
        yield delta("first", "A")
        yield delta("second", "2")
        yield assistant("first", content=[TextContent(text="A1")]).completed()
        yield delta("first", "late")
        yield AgentResponse(
            output=[
                hidden,
                call,
                assistant("second", content=[TextContent(text="B2")]),
                assistant("first", content=[TextContent(text="A1")]),
            ],
        ).completed()

    async with client(make_app(run, streaming=True)) as http:
        events = await stream(http)
        assert text_chunks(events) == ["B", "A", "2", "1"]
        task = await retrieve(http, events[0]["id"])
        answers = {
            artifact["artifactId"]: "".join(
                p["text"] for p in artifact["parts"]
            )
            for artifact in task["artifacts"]
        }
        assert answers == {"first": "A1", "second": "B2"}


@pytest.mark.parametrize(
    "status,expected",
    [
        (RunStatus.Failed, "failed"),
        (RunStatus.Canceled, "canceled"),
        (RunStatus.Rejected, "rejected"),
        (RunStatus.Incomplete, "failed"),
        (None, "failed"),
        ("raise", "failed"),
    ],
)
async def test_terminal_failures_are_persisted(status, expected):
    async def run(request):
        yield assistant().in_progress()
        yield delta("answer", "partial")
        if status is None:
            return
        if status == "raise":
            raise RuntimeError("private error")
        yield AgentResponse(
            status=status,
            error=Error(code="internal", message="private error"),
            output=[assistant(content=[TextContent(text="unfinished")])],
        )
        yield AgentResponse().completed()

    async with client(make_app(run, streaming=True)) as http:
        events = await stream(http)
        assert events[-1]["status"]["state"] == expected
        assert [e for e in events if e.get("final")] == [events[-1]]
        assert text_chunks(events) == ["partial"]
        assert "private error" not in json.dumps(events)
        task = await retrieve(http, events[0]["id"])
        assert task["status"]["state"] == expected


async def test_response_only_and_non_text_output():
    async def run(request):
        yield AgentResponse(
            id="different",
            session_id="different",
            output=[
                assistant("no-content"),
                assistant(
                    "result",
                    content=[
                        TextContent(text="found"),
                        DataContent(data={"rows": [1, 2]}),
                        ImageContent(image_url="https://example.org/a.jpg"),
                    ],
                ),
                assistant("summary", content=[TextContent(text="done")]),
            ],
        ).completed()

    async with client(make_app(run, streaming=True)) as http:
        events = await stream(http)
        first, second = artifacts(events)
        assert first["artifact"]["artifactId"] == "result"
        assert second["artifact"]["artifactId"] == "summary"
        assert all(e["lastChunk"] and not e["append"] for e in (first, second))
        assert first["artifact"]["parts"] == [
            {"kind": "text", "text": "found"},
            {"kind": "data", "data": {"rows": [1, 2]}},
            {"kind": "file", "file": {"uri": "https://example.org/a.jpg"}},
        ]
        assert events[-1]["contextId"] == "chat"
        assert events[-1]["taskId"] == events[0]["id"]


@pytest.mark.parametrize(
    "fragments,snapshot,appended,expected",
    [
        (["a", "bc"], ["ab", "cd", "e"], True, ["a", "bc", "d", "e"]),
        (["abc"], ["a", "bc"], True, ["abc"]),
        (["hello"], ["help"], False, ["help"]),
        (["too long"], ["too"], False, ["too"]),
        (["😀", "你"], ["😀你好"], True, ["😀", "你", "好"]),
    ],
)
async def test_snapshot_reconciliation(
    fragments,
    snapshot,
    appended,
    expected,
):
    async def run(request):
        yield assistant().in_progress()
        for text in fragments:
            yield delta("answer", text)
        final = assistant(content=[TextContent(text=t) for t in snapshot])
        yield final.completed()
        yield AgentResponse(output=[final]).completed()

    async with client(make_app(run, streaming=True)) as http:
        events = await stream(http)
        last = artifacts(events)[-1]
        assert last["lastChunk"]
        assert last["append"] is appended
        task = await retrieve(http, events[0]["id"])
        (result,) = task["artifacts"]
        assert [p["text"] for p in result["parts"]] == expected


async def test_content_only_completion_respects_index_order():
    async def run(request):
        yield assistant().in_progress()
        yield delta("answer", "answer")
        yield DataContent(msg_id="answer", index=1, data={"x": 1}).completed()
        yield TextContent(msg_id="answer", index=0, text="answer!").completed()
        yield AgentResponse().completed()

    async with client(make_app(run, streaming=True)) as http:
        events = await stream(http)
        last = artifacts(events)[-1]
        assert last["append"] and last["lastChunk"]
        assert last["artifact"]["parts"] == [
            {"kind": "text", "text": "!"},
            {"kind": "data", "data": {"x": 1}},
        ]
