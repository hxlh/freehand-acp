"""Local commands are advertised at session activation and bypass normal turns."""
from __future__ import annotations

import asyncio
import stat

import pytest
from acp import RequestError

from freehand_acp import commands, hooks
from test_agent import calls, make, prompts, run, text


def test_advertise_on_new_load_and_resume(env, conn):
    agent = make(env, conn)
    cwd = str(env["work"])

    async def go():
        session = await agent.new_session(cwd=cwd)
        sid = session.session_id
        await agent.load_session(cwd=cwd, session_id=sid)
        await agent.resume_session(cwd=cwd, session_id=sid)
        return sid

    sid = run(go())
    menus = [(session, [item.name for item in u.available_commands]) for session, u in conn.updates
             if u.session_update == "available_commands_update"]
    assert menus == [(sid, list(commands.COMMANDS))] * 3


def test_help_and_export_without_model_or_hooks(env, conn, monkeypatch):
    agent = make(env, conn)

    async def unexpected_hook(*_args):
        pytest.fail("a built-in command invoked a turn hook")

    async def go():
        s = await agent.new_session(cwd=str(env["work"]))
        sid = s.session_id
        await agent.prompt(sid, text("First message"))
        monkeypatch.setattr(hooks, "before_prompt", unexpected_hook)
        monkeypatch.setattr(hooks, "after_turn", unexpected_hook)
        for command in ("/help", "/export", "/export md", "/export md", "/export ../../escaped.md"):
            assert (await agent.prompt(sid, text(command))).stop_reason == "end_turn"
        return agent.store.get(sid).freehand_id

    freehand_id = run(go())
    assert len(prompts(env)) == 1
    assert [c["argv"] for c in calls(env) if c["argv"][:2] == ["sessions", "export"]] == [
        ["sessions", "export", freehand_id, "--html"], ["sessions", "export", freehand_id],
        ["sessions", "export", freehand_id],
    ]
    saved = sorted((env["acp_home"] / "exports").iterdir())
    assert sorted(p.suffix for p in saved) == [".html", ".md", ".md"]
    output = conn.message_text()
    assert "Freehand ACP commands" in output and "custom paths are not supported" in output
    assert "may include context injected by hooks" in output
    assert all(str(p) in output and stat.S_IMODE(p.stat().st_mode) == 0o600 for p in saved)


def test_export_requires_existing_freehand_session(env, conn):
    agent = make(env, conn)

    async def go():
        s = await agent.new_session(cwd=str(env["work"]))
        return await agent.prompt(s.session_id, text("/export"))

    assert run(go()).stop_reason == "end_turn"
    assert "no Freehand session to export" in conn.message_text()
    assert not (env["acp_home"] / "exports").exists()
    assert not prompts(env)


@pytest.mark.parametrize("blocks", [
    text("/help\nplease explain this"), text("/helper"), text("Tell me about /export"), text("/unknown"),
    text("/help") + [{"type": "resource_link", "uri": "file:///example.py"}],
    text("/export") + [{"type": "image", "data": "cG5n", "mimeType": "image/png"}],
])
def test_non_command_prompt_keeps_normal_route(env, conn, blocks):
    agent = make(env, conn)

    async def go():
        s = await agent.new_session(cwd=str(env["work"]))
        return await agent.prompt(s.session_id, blocks)

    assert run(go()).stop_reason == "end_turn"
    assert prompts(env)[0]["task"].startswith(blocks[0]["text"])


@pytest.mark.parametrize("mode", ["fail", "timeout", "cancel", "close"])
def test_export_removes_partial_output_on_failure(env, conn, monkeypatch, mode):
    monkeypatch.setenv("FAKE_FH_EXPORT", "fail" if mode == "fail" else "slow")
    if mode == "timeout":
        monkeypatch.setattr(commands, "EXPORT_TIMEOUT_S", 0.2)
    agent = make(env, conn)

    async def go():
        s = await agent.new_session(cwd=str(env["work"]))
        sid = s.session_id
        await agent.prompt(sid, text("Start a session"))
        turn = asyncio.create_task(agent.prompt(sid, text("/export")))
        if mode in ("cancel", "close"):
            for _ in range(150):
                if any(c["argv"][:2] == ["sessions", "export"] for c in calls(env)):
                    break
                await asyncio.sleep(0.01)
            else:
                pytest.fail("export did not start")
            with pytest.raises(RequestError):
                await agent.prompt(sid, text("Concurrent prompt"))
            action = agent.cancel if mode == "cancel" else agent.close_session
            await action(sid)
        return await asyncio.wait_for(turn, 2)

    assert run(go()).stop_reason == ("cancelled" if mode in ("cancel", "close") else "end_turn")
    assert not list((env["acp_home"] / "exports").iterdir())
    assert "Saved the Freehand session" not in conn.message_text()
    if mode == "timeout":
        assert "timed out" in conn.message_text()


def test_configuration_rename_and_thinking_do_not_add_model_turns(env, conn):
    agent = make(env, conn)

    async def go():
        s = await agent.new_session(cwd=str(env["work"]))
        for command in ("/rename My title", "/model fake-custom", "/effort high", "/thinking off"):
            assert (await agent.prompt(s.session_id, text(command))).stop_reason == "end_turn"
        await agent.prompt(s.session_id, text("Normal message"))
        await agent.prompt(s.session_id, text("/status"))
        await agent.prompt(s.session_id, text("/copy"))
        return agent.store.get(s.session_id)

    record = run(go())
    assert record.title == "My title" and record.thinking == "off"
    assert len(prompts(env)) == 1 and "fake-custom" in prompts(env)[0]["argv"]
    assert not conn.of("agent_thought_chunk")
    assert any(update.title == "My title" for update in conn.of("session_info_update"))
    assert "Model: fake-custom" in conn.message_text() and "Context: 120 / 1,000" in conn.message_text()
    assert "Use Codeg's Copy button" in conn.message_text()


def test_native_fork_is_separate_and_undo_needs_fresh_confirmation(env, conn, monkeypatch):
    from freehand_acp.store import SessionRecord

    agent = make(env, conn)
    called = []
    token = "0123456789"
    files = [{"path": "test.txt", "status": "M"}]

    async def native(record, op, **args):
        called.append((op, args))
        if op == "fork":
            target = env["fh_home"] / "sessions" / "branch-id"
            target.mkdir()
            (target / "session.json").write_text('{"title": "Branch"}')
            return {"id": "branch-id"}
        return {"files": files, "commit": token}

    monkeypatch.setattr(commands, "native_call", native)

    async def go():
        cwd = str(env["work"])
        s = await agent.new_session(cwd=cwd)
        sid = s.session_id
        await agent.prompt(sid, text("/undo confirm " + token))
        await agent.prompt(sid, text("/undo"))
        await agent.prompt(sid, text("A new turn invalidates the preview"))
        await agent.prompt(sid, text("/undo confirm " + token))
        await agent.prompt(sid, text("/undo"))
        await agent.prompt(sid, text("/undo confirm " + token))
        await agent.prompt(sid, text("/undo confirm " + token))
        branch = await agent.fork_session(sid, cwd)
        return agent.store.get(sid), agent.store.get(branch.session_id)

    old, new = run(go())
    assert isinstance(old, SessionRecord) and isinstance(new, SessionRecord)
    assert old.freehand_id != new.freehand_id == "branch-id" and old.id != new.id
    assert called == [("undo_preview", {}), ("undo_preview", {}), ("undo", {"commit": token}), ("fork", {})]
    assert len(prompts(env)) == 1
    assert "Files to restore" in conn.message_text() and "Restored files" in conn.message_text()


@pytest.mark.parametrize("command", ["/new", "/resume", "/quit", "/theme dark", "/vim", "/mouse", "/logout", "/login", "/exit", "/clear"])
def test_client_commands_are_guidance_not_model_prompts(env, conn, command):
    agent = make(env, conn)

    async def go():
        s = await agent.new_session(cwd=str(env["work"]))
        return await agent.prompt(s.session_id, text(command))

    assert run(go()).stop_reason == "end_turn"
    assert conn.message_text() and not prompts(env)
