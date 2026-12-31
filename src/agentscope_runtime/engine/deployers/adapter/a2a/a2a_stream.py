# -*- coding: utf-8 -*-
"""Translate one Agent Runtime event stream into an A2A task.

Only assistant messages are public artifacts. A content event does not
carry a role, so seeing a text fragment alone is never sufficient to
publish it. In particular, tool arguments and reasoning also use content
events. All state here belongs to one request, never to the executor.
"""
import inspect
import logging
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import AsyncIterable, Callable, Optional

from a2a.server.agent_execution import RequestContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskUpdater
from a2a.types import (
    FilePart,
    FileWithUri,
    Part,
    TaskState,
    TextPart,
)
from a2a.utils import new_task

from agentscope_runtime.engine.schemas.agent_schemas import (
    AgentRequest,
    AgentResponse,
    Content,
    DataContent,
    Event,
    FileContent,
    ImageContent,
    Message,
    MessageType,
    Role,
    RunStatus,
    TextContent,
    VideoContent,
)

from .a2a_adapter_utils import agent_content_to_a2a_part

logger = logging.getLogger(__name__)

_TERMINAL = {
    RunStatus.Completed: TaskState.completed,
    RunStatus.Canceled: TaskState.canceled,
    RunStatus.Rejected: TaskState.rejected,
    RunStatus.Failed: TaskState.failed,
    RunStatus.Incomplete: TaskState.failed,
}


def _visible(message: Message) -> bool:
    return (
        message.role == Role.ASSISTANT and message.type == MessageType.MESSAGE
    )


def _part(content: Content) -> Optional[Part]:
    """Convert complete content only. Never open files or fetch URLs."""
    if isinstance(content, TextContent) and content.text:
        return agent_content_to_a2a_part(content)
    if isinstance(content, DataContent) and content.data is not None:
        return agent_content_to_a2a_part(content)
    uri = None
    name = None
    if isinstance(content, ImageContent):
        uri = content.image_url
    elif isinstance(content, FileContent):
        uri = content.file_url
        name = content.filename
    elif isinstance(content, VideoContent):
        uri = content.video_url
    if uri:
        return Part(root=FilePart(file=FileWithUri(uri=uri, name=name)))
    return None


def _remaining(
    sent: str,
    parts: list[Part],
) -> tuple[bool, list[Part]]:
    """Strip a streamed text prefix across part boundaries in linear time.

    A provider may revise an answer or insert a non-text part before text
    it already sent. In that case publish a replacement, not an append.
    """
    if not sent:
        return False, parts
    offset = 0
    for index, part in enumerate(parts):
        if not isinstance(part.root, TextPart):
            break
        text = part.root.text
        length = min(len(text), len(sent) - offset)
        if not sent.startswith(text[:length], offset):
            break
        offset += length
        if offset == len(sent):
            tail = parts[index + 1 :]
            if length < len(text):
                tail.insert(0, Part(root=TextPart(text=text[length:])))
            return True, tail
    return False, parts


@dataclass
class _Artifact:
    """Pending text fragments and content snapshots for one message."""

    fragments: list[str] = field(default_factory=list)
    snapshots: dict[int, Content] = field(default_factory=dict)

    def completed_parts(self, message: Optional[Message]) -> list[Part]:
        content = (
            message.content
            if message and message.content
            else [self.snapshots[i] for i in sorted(self.snapshots)]
        )
        return [part for item in content if (part := _part(item)) is not None]


class _Stream:
    def __init__(self, updater: TaskUpdater):
        self._updater = updater
        self._open: dict[str, _Artifact] = {}
        self._closed: set[str] = set()

    async def _content(self, event: Content) -> None:
        key = event.msg_id
        if not key or key not in self._open:
            return
        state = self._open[key]
        if event.delta:
            # A file URL or a structured value can be invalid mid-stream.
            # Wait for a complete snapshot before emitting those parts.
            if isinstance(event, TextContent) and event.text:
                await self._updater.add_artifact(
                    parts=[agent_content_to_a2a_part(event)],
                    artifact_id=key,
                    append=bool(state.fragments),
                    last_chunk=False,
                )
                state.fragments.append(event.text)
        elif event.status == RunStatus.Completed:
            index = event.index
            if index is None:
                index = len(state.snapshots)
            state.snapshots[index] = event.model_copy(deep=True)

    async def _finish(
        self,
        key: str,
        message: Optional[Message] = None,
    ) -> None:
        if key in self._closed:
            return
        state = self._open.pop(key, _Artifact())
        parts = state.completed_parts(message)
        if not state.fragments and not parts:
            # A message without content may be populated only on the final
            # response. Do not mark its ID as delivered yet.
            return
        if parts:
            append, parts = _remaining("".join(state.fragments), parts)
        else:
            append = True
        # With an exact snapshot an empty append closes the artifact without
        # inserting an extra text part into the task stored by the A2A SDK.
        await self._updater.add_artifact(
            parts=parts,
            artifact_id=key,
            append=append,
            last_chunk=True,
        )
        self._closed.add(key)

    async def _message(self, event: Message) -> None:
        if not _visible(event) or event.id in self._closed:
            return
        if event.status == RunStatus.Completed:
            await self._finish(event.id, event)
        elif event.status in (RunStatus.Created, RunStatus.InProgress):
            self._open.setdefault(event.id, _Artifact())

    async def consume(self, events: AsyncIterable[Event]) -> TaskState:
        """Return one terminal state, including for a truncated stream."""
        async for event in events:
            if isinstance(event, Content):
                await self._content(event)
            elif isinstance(event, Message):
                await self._message(event)
            elif isinstance(event, AgentResponse):
                state = _TERMINAL.get(event.status)
                if state is None:
                    continue
                if state == TaskState.completed:
                    for output in event.output or []:
                        if _visible(output):
                            await self._finish(output.id, output)
                    for key in list(self._open):
                        await self._finish(key)
                return state
        return TaskState.failed


async def stream_response(
    func: Callable,
    request: AgentRequest,
    context: RequestContext,
    queue: EventQueue,
) -> None:
    """Publish a task, incremental artifacts and a single terminal status."""
    if context.current_task is None:
        task = new_task(context.message)
        # RequestContext is authoritative even if runtime response IDs differ.
        task.id = context.task_id
        task.context_id = context.context_id
        await queue.enqueue_event(task)

    updater = TaskUpdater(queue, context.task_id, context.context_id)
    await updater.start_work()
    try:
        events = func(request=request)
        stream = _Stream(updater)
        if inspect.isasyncgen(events):
            async with aclosing(events):
                state = await stream.consume(events)
        else:
            state = await stream.consume(events)
    except Exception:
        # A task must not remain indefinitely 'working' after runner failure.
        # Do not forward exception details or runtime error payloads to peers.
        logger.exception("A2A agent stream failed")
        state = TaskState.failed
    await updater.update_status(state, final=True)
