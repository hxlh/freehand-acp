"""The whole program over a real ACP connection: the SDK's client starts `python -m freehand_acp`."""
from __future__ import annotations

import asyncio
import os
import sys
from typing import Any

from acp import PROTOCOL_VERSION, spawn_agent_process
from acp.schema import ClientCapabilities, TextContentBlock


class Client:
    def __init__(self) -> None:
        self.updates: list[Any] = []

    async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
        self.updates.append(update)

    async def request_permission(self, *args: Any, **kwargs: Any) -> Any:      # never called by this agent
        raise AssertionError("the adapter must not ask for permission")


def test_over_stdio(env) -> None:
    async def go():
        client = Client()
        src = os.path.join(os.path.dirname(__file__), "..", "src")
        environ = {**os.environ, "PYTHONPATH": os.path.abspath(src)}
        async with spawn_agent_process(client, sys.executable, "-m", "freehand_acp", env=environ) as (conn, proc):
            init = await conn.initialize(protocol_version=PROTOCOL_VERSION,
                                         client_capabilities=ClientCapabilities())
            session = await conn.new_session(cwd=str(env["work"]), mcp_servers=[])
            resp = await conn.prompt(session_id=session.session_id,
                                     prompt=[TextContentBlock(type="text", text="Say hello")])
            exported = await conn.prompt(session_id=session.session_id,
                                         prompt=[TextContentBlock(type="text", text="/export md")])
            assert exported.stop_reason == "end_turn"
            listed = await conn.list_sessions(cwd=str(env["work"]))
            await asyncio.sleep(0.2)
        return init, session, resp, listed, client

    init, session, resp, listed, client = asyncio.run(go())
    assert init.agent_info.name == "freehand-acp"
    assert resp.stop_reason == "end_turn"
    kinds = [u.session_update for u in client.updates]
    menu = next(u for u in client.updates if u.session_update == "available_commands_update")
    advertised = {cmd.name: cmd for cmd in menu.available_commands}
    assert {"help", "export", "diff", "undo", "fork", "copy"} <= advertised.keys()
    assert advertised["export"].input.root.hint == "[html|md]"
    exports = list((env["acp_home"] / "exports").glob("*.md"))
    assert len(exports) == 1 and exports[0].read_text().strip() == "# Fake export"
    assert any(str(exports[0]) in u.content.text for u in client.updates if u.session_update == "agent_message_chunk")
    assert "agent_message_chunk" in kinds and "tool_call" in kinds and "tool_call_update" in kinds
    assert [s.session_id for s in listed.sessions] == [session.session_id]
