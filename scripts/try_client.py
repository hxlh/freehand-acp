"""Drive freehand-acp the way an editor would, and print what the editor would show.

    python scripts/try_client.py <workdir> "first prompt" ["next prompt" ...]

Each prompt runs to its end. A prompt starting with `cancel:<seconds>:` is cancelled after that many seconds. A final
`load` argument reconnects and loads the session, as after restarting the editor. This uses the real `freehand` and
its model: it costs what those runs cost.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from typing import Any

from acp import PROTOCOL_VERSION, spawn_agent_process
from acp.schema import ClientCapabilities, TextContentBlock

T0 = time.monotonic()


def say(line: str) -> None:
    print(f"[{time.monotonic() - T0:6.1f}s] {line}", flush=True)


class Client:
    def __init__(self, label: str) -> None:
        self.label = label
        self.streaming = ""

    def flush(self) -> None:
        if self.streaming:
            say(f"{self.label} message: {self.streaming.strip()[:400]!r}")
            self.streaming = ""

    async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
        kind = update.session_update
        if kind == "agent_message_chunk":
            self.streaming += update.content.text
            return
        self.flush()
        if kind == "agent_thought_chunk":
            say(f"{self.label} thought: {update.content.text.strip()[:160]!r}")
        elif kind == "tool_call":
            say(f"{self.label} tool_call [{update.status}] {update.kind}: {update.title}")
        elif kind == "tool_call_update":
            body = ""
            if update.content:
                body = update.content[-1].content.text.replace("\n", " ⏎ ")[-160:]
            say(f"{self.label} tool_update [{update.status}] {body}")
        elif kind == "usage_update":
            cost = f", ${update.cost.amount}" if update.cost else ""
            say(f"{self.label} usage: {update.used:,}/{update.size:,} tokens{cost}")
        elif kind == "user_message_chunk":
            say(f"{self.label} (replay) user: {update.content.text[:120]!r}")
        else:
            say(f"{self.label} {kind}: {update.model_dump(exclude_none=True, by_alias=True)}")

    async def request_permission(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("freehand-acp never asks for permission")


async def main(workdir: str, prompts: list[str]) -> None:
    load = prompts and prompts[-1] == "load"
    if load:
        prompts = prompts[:-1]
    client = Client("A")
    caps = ClientCapabilities()
    async with spawn_agent_process(client, sys.executable, "-m", "freehand_acp", env=dict(os.environ)) as (conn, _):
        init = await conn.initialize(protocol_version=PROTOCOL_VERSION, client_capabilities=caps)
        say(f"initialize: {init.agent_info.title} {init.agent_info.version}, auth={[m.id for m in init.auth_methods]}")
        session = await conn.new_session(cwd=workdir, mcp_servers=[])
        options = {o.id: o.current_value for o in session.config_options}
        say(f"new_session: {session.session_id} options={options}")
        for text in prompts:
            delay = None
            if text.startswith("cancel:"):
                _, seconds, text = text.split(":", 2)
                delay = float(seconds)
            say(f"prompt: {text!r}" + (f" (cancel after {delay}s)" if delay else ""))
            task = asyncio.create_task(conn.prompt(session_id=session.session_id,
                                                   prompt=[TextContentBlock(type="text", text=text)]))
            if delay:
                await asyncio.sleep(delay)
                say("cancel")
                await conn.cancel(session_id=session.session_id)
            resp = await task
            client.flush()
            say(f"stop_reason: {resp.stop_reason}")
        listed = await conn.list_sessions(cwd=workdir)
        say(f"list_sessions: {[(s.session_id, s.title) for s in listed.sessions][:5]}")
    if load:
        replay = Client("B")
        async with spawn_agent_process(replay, sys.executable, "-m", "freehand_acp", env=dict(os.environ)) as (conn, _):
            await conn.initialize(protocol_version=PROTOCOL_VERSION, client_capabilities=caps)
            await conn.load_session(cwd=workdir, session_id=session.session_id, mcp_servers=[])
            replay.flush()
            say("load_session: done")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2:]))
