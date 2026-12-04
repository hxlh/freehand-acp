"""Freehand's headless JSON events (schema 1) as ACP session updates.

`freehand -p --json` prints one object per line: `session`, `model_call`, `text` and `reasoning` deltas,
`tool_start`/`tool_end` for each command, `context_edit` when the model edits its own transcript, `retry`,
`transport_fallback`, the `compaction*` events of the optional automatic compaction, and finally `result`. Tools run
one at a time, so a `tool_end` closes the oldest open `tool_start`.
"""
from __future__ import annotations

import itertools
import re
from collections import deque
from typing import Any

from acp.schema import (
    AgentMessageChunk,
    AgentThoughtChunk,
    ContentToolCallContent,
    SessionUpdateCompactionUpdate,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
    UserMessageChunk,
)

SUPPORTED_SCHEMA = 1
OUTPUT_LIMIT = 20000               # characters of a command's output shown in the client
_EXIT = re.compile(r"\[exit (-?\d+)[^\]]*\]\s*$")
_KILLED = re.compile(r"\[killed[^\]]*\]\s*$")


def text(value: str) -> TextContentBlock:
    return TextContentBlock(type="text", text=value)


def fenced(body: str, lang: str = "") -> str:
    longest = max((len(list(g)) for k, g in itertools.groupby(body) if k == "`"), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{lang}\n{body.rstrip(chr(10))}\n{fence}"


def clip(output: str, limit: int = OUTPUT_LIMIT) -> str:
    """The start and, mostly, the end of a long output: errors and results are usually at the end."""
    if len(output) <= limit:
        return output
    head = limit // 5
    tail = limit - head
    return f"{output[:head]}\n… {len(output) - limit:,} characters not shown …\n{output[-tail:]}"


def command_title(args: dict[str, Any]) -> str:
    """What the client shows for a command: the model's own description, else the command's first line."""
    description = str(args.get("description") or "").strip()
    if description:
        return description
    command = str(args.get("command") or "").strip()
    first = command.splitlines()[0] if command else "bash"
    return first if len(first) <= 80 else first[:79] + "…"


def tool_status(output: str) -> str:
    """Freehand ends a command's output with `[exit N, …]` or `[killed …]`; anything but exit 0 is a failure."""
    tail = output.rstrip()[-200:]
    m = _EXIT.search(tail)
    if m:
        return "completed" if m.group(1) == "0" else "failed"
    if _KILLED.search(tail):
        return "failed"
    return "completed"


def tool_start_update(tool_call_id: str, name: str, args: dict[str, Any]) -> ToolCallStart:
    if name == "bash":
        command = str(args.get("command") or "")
        return ToolCallStart(tool_call_id=tool_call_id, title=command_title(args), kind="execute",
                             status="in_progress", raw_input=args,
                             content=[ContentToolCallContent(type="content", content=text(fenced(command, "sh")))])
    return ToolCallStart(tool_call_id=tool_call_id, title=name, kind="other", status="in_progress", raw_input=args)


def tool_end_update(tool_call_id: str, name: str, args: dict[str, Any], output: str,
                    status: str | None = None) -> ToolCallProgress:
    content = []
    if name == "bash":
        content.append(ContentToolCallContent(type="content", content=text(fenced(str(args.get("command") or ""),
                                                                                    "sh"))))
    if output.strip():
        content.append(ContentToolCallContent(type="content", content=text(fenced(clip(output)))))
    return ToolCallProgress(tool_call_id=tool_call_id, status=status or tool_status(output), content=content,
                            raw_output={"output": clip(output)})


def context_edit_text(data: dict[str, Any]) -> str:
    """One line on what the model did to its context: items and, when known, tokens before and after."""
    before = data.get("before", data.get("items_before"))
    after = data.get("after", data.get("items_after"))
    tokens_before, tokens_after = data.get("tokens_before"), data.get("tokens_after_est")
    parts = []
    if isinstance(tokens_before, (int, float)) and isinstance(tokens_after, (int, float)):
        parts.append(f"~{_k(tokens_before)} → ~{_k(tokens_after)} tokens")
    if isinstance(before, int) and isinstance(after, int):
        parts.append(f"{before} → {after} items")
    viewed = data.get("viewed")
    if viewed:
        parts.append(f"viewing {len(viewed)} image{'s' * (len(viewed) != 1)}")
    return "The model edited its own context" + (f" ({', '.join(parts)})" if parts else "")


def _k(n: float) -> str:
    return f"{n / 1000:.1f}K" if n >= 1000 else f"{int(n)}"


class Translator:
    """Turns the events of one run into updates. *compaction*: the client takes `compaction_update`."""

    def __init__(self, run_id: str, *, compaction: bool) -> None:
        self.run_id = run_id
        self.compaction = compaction
        self.count = itertools.count(1)
        self.open: deque[tuple[str, str, dict[str, Any]]] = deque()   # (id, name, args) of running tools
        self.session: dict[str, Any] | None = None
        self.result: dict[str, Any] | None = None
        self.notes: list[str] = []

    def next_id(self, prefix: str) -> str:
        return f"{self.run_id}-{prefix}{next(self.count)}"

    def translate(self, event: dict[str, Any]) -> list[Any]:
        kind = event.get("type")
        if kind == "session":
            self.session = event
            schema = event.get("schema")
            if isinstance(schema, int) and schema > SUPPORTED_SCHEMA:
                self.notes.append(f"Freehand prints JSON events of schema {schema}; this adapter knows schema "
                                  f"{SUPPORTED_SCHEMA}. Update freehand-acp if anything looks wrong.")
            return []
        if kind == "text":
            delta = str(event.get("delta") or "")
            return [AgentMessageChunk(content=text(delta))] if delta else []
        if kind == "reasoning":
            delta = str(event.get("delta") or "")
            return [AgentThoughtChunk(content=text(delta))] if delta else []
        if kind == "tool_start":
            name, args = str(event.get("name") or "tool"), event.get("args") or {}
            if not isinstance(args, dict):
                args = {"input": args}
            tool_id = self.next_id("tool")
            self.open.append((tool_id, name, args))
            return [tool_start_update(tool_id, name, args)]
        if kind == "tool_end":
            output = str(event.get("result") or "")
            if self.open:
                tool_id, name, args = self.open.popleft()
            else:                                           # an end without a start: show it on its own
                tool_id, name, args = self.next_id("tool"), str(event.get("name") or "tool"), {}
                return [tool_start_update(tool_id, name, args), tool_end_update(tool_id, name, args, output)]
            return [tool_end_update(tool_id, name, args, output)]
        if kind == "context_edit":
            return self.context_note(context_edit_text(event))
        if kind == "compaction_start":
            return self.compaction_update("in_progress", None) if self.compaction else []
        if kind in ("compaction", "compaction_failed"):
            status = "completed" if kind == "compaction" else "failed"
            if self.compaction:
                return self.compaction_update(status, "Freehand compacted the context" if status == "completed"
                                              else "Freehand could not compact the context")
            return [AgentThoughtChunk(content=text(f"\n[Freehand {'compacted' if status == 'completed' else 'could not compact'} the context]\n"))]
        if kind in ("retry", "transport_fallback"):
            reason = event.get("reason") or event.get("message") or ""
            what = "retrying the request" if kind == "retry" else "switching transport"
            return [AgentThoughtChunk(content=text(f"\n[Freehand is {what}{': ' + str(reason) if reason else ''}]\n"))]
        if kind == "result":
            self.result = event
            return self.close_open("failed")
        return []

    def context_note(self, line: str) -> list[Any]:
        if self.compaction:
            return [SessionUpdateCompactionUpdate(compaction_id=self.next_id("context"), status="completed",
                                                  summary=[text(line)])]
        tool_id = self.next_id("context")
        return [ToolCallStart(tool_call_id=tool_id, title=line, kind="think", status="completed")]

    def compaction_update(self, status: str, summary: str | None) -> list[Any]:
        if status == "in_progress" or not hasattr(self, "_compaction_id"):
            self._compaction_id = self.next_id("compaction")
        return [SessionUpdateCompactionUpdate(compaction_id=self._compaction_id, status=status,
                                              summary=[text(summary)] if summary else None)]

    def close_open(self, status: str) -> list[Any]:
        """Tools that never got their end (the run stopped): marked so the client does not show them running."""
        out = []
        while self.open:
            tool_id, _, _ = self.open.popleft()
            out.append(ToolCallProgress(tool_call_id=tool_id, status=status))
        return out


def user_text(value: str) -> UserMessageChunk:
    return UserMessageChunk(content=text(value))
