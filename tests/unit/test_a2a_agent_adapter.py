# -*- coding: utf-8 -*-
import json

import pytest
from a2a.server.agent_execution import RequestContext
from a2a.server.events import EventQueue
from a2a.types import InvalidParamsError, MessageSendParams
from a2a.utils.errors import ServerError

from agentscope_runtime.adapters.agentscope.message import (
    message_to_agentscope_msg,
)
from agentscope_runtime.engine.deployers.adapter.a2a.a2a_agent_adapter import (
    A2AExecutor,
)
from agentscope_runtime.engine.schemas.agent_schemas import (
    AgentResponse,
    DataContent,
    FileContent,
    ImageContent,
    TextContent,
)


async def _execute(parts):
    params = MessageSendParams.model_validate(
        {
            "message": {
                "messageId": "m1",
                "contextId": "s001",
                "role": "user",
                "parts": parts,
            },
        },
    )
    context = RequestContext(request=params, task_id="task-1")
    requests = []

    async def capture(request):
        requests.append(request)
        yield AgentResponse()

    await A2AExecutor(func=capture).execute(context, EventQueue())
    (request,) = requests
    assert request.session_id == "s001"
    assert request.response_id == "task-1"
    assert request.stream is True
    (message,) = request.input
    assert message.role == "user"
    return request


@pytest.mark.asyncio
async def test_mixed_parts_preserve_order_and_keep_data_as_content():
    uri = "https://example.org/chart.png"
    data = {"report": "Q-123", "tools": [{"name": "lookup"}]}
    request = await _execute(
        [
            {"kind": "text", "text": "Compare this chart"},
            {"kind": "file", "file": {"uri": uri, "mimeType": "image/png"}},
            {"kind": "data", "data": data},
            {"kind": "text", "text": "with the report."},
        ],
    )
    assert request.input[0].content == [
        TextContent(text="Compare this chart"),
        ImageContent(image_url=uri),
        DataContent(data=data),
        TextContent(text="with the report."),
    ]
    assert request.tools is None


@pytest.mark.asyncio
async def test_inline_file_preserves_filename_and_base64_payload():
    request = await _execute(
        [
            {
                "kind": "file",
                "file": {
                    "name": "report.pdf",
                    "mimeType": "application/pdf",
                    "bytes": "JVBERi0xLjQ=",
                },
            },
        ],
    )
    assert request.input[0].content == [
        FileContent(
            filename="report.pdf",
            file_url="data:application/pdf;base64,JVBERi0xLjQ=",
        ),
    ]


@pytest.mark.asyncio
async def test_text_only_parts_still_join_with_newlines():
    request = await _execute(
        [
            {"kind": "text", "text": "Find report"},
            {"kind": "text", "text": "Q-123"},
        ],
    )
    assert request.input[0].content == [TextContent(text="Find report\nQ-123")]


@pytest.mark.asyncio
async def test_data_only_reaches_agentscope_as_a_json_text_block():
    data = {"period": "May", "values": [1, 2]}
    request = await _execute([{"kind": "data", "data": data}])
    assert request.input[0].content == [DataContent(data=data)]
    (message,) = message_to_agentscope_msg(request.input)
    (block,) = message.content
    assert block["type"] == "text"
    assert json.loads(block["text"]) == data


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "file, expected",
    [
        (
            {"uri": "https://example.org/notes", "name": "notes.txt"},
            FileContent(
                file_url="https://example.org/notes",
                filename="notes.txt",
            ),
        ),
        (
            {"bytes": "SGk="},
            FileContent(file_url="data:application/octet-stream;base64,SGk="),
        ),
        (
            {"bytes": "iVBORw==", "mimeType": "image/png"},
            ImageContent(image_url="data:image/png;base64,iVBORw=="),
        ),
    ],
)
async def test_file_part_maps_by_mime_type(file, expected):
    request = await _execute([{"kind": "file", "file": file}])
    assert request.input[0].content == [expected]


@pytest.mark.asyncio
@pytest.mark.parametrize("uri", ["file:///tmp/chart.png", "chart.png"])
async def test_file_uri_cannot_reference_a_local_path(uri):
    with pytest.raises(ServerError) as exc:
        await _execute(
            [{"kind": "file", "file": {"uri": uri, "mimeType": "image/png"}}],
        )
    assert isinstance(exc.value.error, InvalidParamsError)
