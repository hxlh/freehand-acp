"""Turn hooks neither change ACP framing nor capture the injected context and tools."""
from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest
from acp import RequestError

from test_agent import make, prompts, run, text


@pytest.fixture
def hook_script(env, monkeypatch):
    script = env["work"] / "hook.py"
    script.write_text('''
import json, os, pathlib, sys, time
payload = json.load(sys.stdin)
if payload.get("transcript_path"):
    payload["rollout"] = [json.loads(line) for line in pathlib.Path(payload["transcript_path"]).read_text().splitlines()]
event = payload["hook_event_name"]
with open(os.environ["TEST_HOOK_LOG"], "a", encoding="utf-8") as out:
    print(json.dumps(payload), file=out)
if event == "UserPromptSubmit":
    if os.environ.get("TEST_HOOK_SLOW"):
        time.sleep(60)
    if os.environ.get("TEST_HOOK_BAD"):
        print("not JSON")
    else:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": "old memory"}}))
''', encoding="utf-8")
    log = env["work"] / "hook.jsonl"
    monkeypatch.setenv("TEST_HOOK_LOG", str(log))
    return script, log


def test_hooks_get_raw_prompt_and_final_reply_and_replay_hides_context(env, conn, monkeypatch, hook_script):
    script, log = hook_script
    argv = json.dumps([sys.executable, str(script)])
    monkeypatch.setenv("FREEHAND_ACP_PRE_PROMPT_HOOK", argv)
    monkeypatch.setenv("FREEHAND_ACP_POST_TURN_HOOK", argv)
    agent = make(env, conn)

    async def go():
        session = await agent.new_session(cwd=str(env["work"]))
        blocks = text("First request") + [{"type": "resource", "resource": {
            "uri": "file:///test.txt", "text": "attachment data"}}]
        await agent.prompt(session.session_id, blocks)
        await agent.prompt(session.session_id, text("Follow-up"))
        await agent.load_session(str(env["work"]), session.session_id)

    run(go())
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert [call["hook_event_name"] for call in calls] == ["UserPromptSubmit", "Stop"] * 2
    assert len({call["session_id"] for call in calls}) == 1
    assert calls[0]["turn_id"] == calls[1]["turn_id"] != calls[2]["turn_id"] == calls[3]["turn_id"]
    assert calls[0]["freehand_session_id"] is None
    assert calls[1]["freehand_session_id"] == calls[2]["freehand_session_id"]
    assert [call["prompt"] for call in calls] == ["First request"] * 2 + ["Follow-up"] * 2
    assert calls[1]["last_assistant_message"] == calls[3]["last_assistant_message"] == "Hello. Done."
    sent = [req["task"] for req in prompts(env)]
    assert all("old memory" in msg for msg in sent) and "attachment data" in sent[0]
    assert all("old memory" not in u.content.text for u in conn.of("user_message_chunk"))


@pytest.mark.parametrize("capture_enabled", [True, False])
def test_openviking_rollout_keeps_only_successful_raw_turns(env, conn, monkeypatch, hook_script, capture_enabled):
    script, log = hook_script
    root = env["work"] / "plugin"
    (root / "scripts").mkdir(parents=True)
    for name in ("auto-recall.mjs", "auto-capture.mjs", "session-end.mjs"):
        (root / "scripts" / name).symlink_to(script)
    monkeypatch.setenv("FREEHAND_ACP_OPENVIKING_PLUGIN", str(root))
    monkeypatch.setenv("FREEHAND_ACP_OPENVIKING_NODE", sys.executable)
    if not capture_enabled:
        monkeypatch.setenv("OPENVIKING_AUTO_CAPTURE", "0")
    agent = make(env, conn)

    async def go():
        s = await agent.new_session(cwd=str(env["work"]))
        await agent.prompt(s.session_id, text("First"))
        with pytest.raises(RequestError):
            await agent.prompt(s.session_id, text("FAIL now"))
        await agent.prompt(s.session_id, text("Second"))
        await agent.close_session(s.session_id)

    run(go())
    records = [json.loads(line) for line in log.read_text().splitlines()]
    assert "old memory" in prompts(env)[0]["task"]
    if not capture_enabled:
        assert all(record["hook_event_name"] == "UserPromptSubmit" for record in records)
        assert not (env["acp_home"] / "openviking" / "rollouts").exists()
        return
    capture = [record for record in records if record["hook_event_name"] == "Stop"]
    assert len(capture) == 2
    assert capture[0]["transcript_path"] == capture[1]["transcript_path"]
    assert os.stat(capture[0]["transcript_path"]).st_mode & 0o777 == 0o600
    assert [item["payload"]["content"][0]["text"] for item in capture[1]["rollout"]] == [
        "First", "Hello. Done.", "Second", "Hello. Done."]
    assert records[-1]["hook_event_name"] == "SessionEnd"
    assert records[-1]["transcript_path"] == capture[-1]["transcript_path"]


@pytest.mark.parametrize("mode", ["timeout", "child_sleeps", "malformed", "missing"])
def test_recall_failure_is_fail_open(env, conn, monkeypatch, hook_script, mode):
    script, _ = hook_script
    argv = [sys.executable, str(script)] if mode != "missing" else ["/does-not-exist/freehand-hook"]
    monkeypatch.setenv("FREEHAND_ACP_PRE_PROMPT_HOOK", json.dumps(argv))
    if mode == "timeout":
        monkeypatch.setenv("TEST_HOOK_SLOW", "1")
        monkeypatch.setenv("FREEHAND_ACP_PRE_HOOK_TIMEOUT_S", "0.15")
    elif mode == "child_sleeps":
        # A grandchild inherits the pipes: the killed hook's output must not stall the turn.
        script.write_text("import subprocess, sys, time\n"
                          "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                          "time.sleep(60)\n", encoding="utf-8")
        monkeypatch.setenv("FREEHAND_ACP_PRE_HOOK_TIMEOUT_S", "0.15")
    elif mode == "malformed":
        monkeypatch.setenv("TEST_HOOK_BAD", "1")
    agent = make(env, conn)

    async def go():
        s = await agent.new_session(cwd=str(env["work"]))
        return await agent.prompt(s.session_id, text("Keep going"))

    assert run(go()).stop_reason == "end_turn"
    assert prompts(env)[0]["task"] == "Keep going"


def test_cancel_and_concurrent_prompt_during_recall(env, conn, monkeypatch, hook_script):
    script, log = hook_script
    monkeypatch.setenv("FREEHAND_ACP_PRE_PROMPT_HOOK", json.dumps([sys.executable, str(script)]))
    monkeypatch.setenv("TEST_HOOK_SLOW", "1")
    agent = make(env, conn)

    async def go():
        s = await agent.new_session(cwd=str(env["work"]))
        turn = asyncio.create_task(agent.prompt(s.session_id, text("First")))
        for _ in range(150):
            if log.exists():
                break
            await asyncio.sleep(0.01)
        assert log.exists()
        with pytest.raises(RequestError):
            await agent.prompt(s.session_id, text("Concurrent"))
        await agent.cancel(s.session_id)
        return await asyncio.wait_for(turn, 2)

    assert run(go()).stop_reason == "cancelled"
    assert not prompts(env)


def test_installed_openviking_plugin_over_mock_http(env, monkeypatch):
    """Opt-in compatibility check; use the actual plugin but never the user's OpenViking server."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from pathlib import Path
    from threading import Thread

    from freehand_acp import hooks

    plugin = os.environ.get("TEST_OPENVIKING_PLUGIN")
    if not plugin:
        pytest.skip("set TEST_OPENVIKING_PLUGIN to a Codex OpenViking plugin root")
    calls = []

    class Server(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def serve_json(self):
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n)) if n else None
            calls.append((self.command, self.path, body))
            if self.path in ("/api/v1/search/search", "/api/v1/search/recall"):
                uri = "viking://user/test/memories/preferences/editor.md"
                result = {"entries": [{"uri": uri, "type": "preferences", "score": 0.95,
                                       "summary": "Always use the blue editor"}],
                          "rendered": f'<memory uri="{uri}">Always use the blue editor</memory>',
                          "stats": {"returned": 1}}
            elif self.command == "GET" and self.path.startswith("/api/v1/sessions/"):
                result = {"pending_tokens": 9999, "commit_count": 0, "total_message_count": 2}
            else:
                result = {"ok": True}
            raw = json.dumps({"status": "ok", "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = serve_json

    for key in list(os.environ):
        if key.startswith(("OPENVIKING_", "OV_HOOK_")):
            monkeypatch.delenv(key)
    with ThreadingHTTPServer(("127.0.0.1", 0), Server) as server:
        settings = {"HOME": str(env["work"]), "FREEHAND_ACP_OPENVIKING_PLUGIN": str(Path(plugin).resolve()),
                    "OPENVIKING_URL": f"http://127.0.0.1:{server.server_port}",
                    "OPENVIKING_CONFIG_FILE": str(env["work"] / "missing-ov.conf"),
                    "OPENVIKING_CLI_CONFIG_FILE": str(env["work"] / "missing-ovcli.conf"),
                    "OPENVIKING_CREDENTIAL_SOURCE": "env", "OPENVIKING_AUTH_MODE": "none",
                    "OPENVIKING_AUTO_RECALL": "1", "OPENVIKING_AUTO_CAPTURE": "1",
                    "OPENVIKING_RECALL_COMPRESS": "0", "OPENVIKING_WRITE_PATH_ASYNC": "0",
                    "OPENVIKING_COMMIT_TOKEN_THRESHOLD": "1000"}
        for key, value in settings.items():
            monkeypatch.setenv(key, value)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        payload = {"session_id": "freehand-acp-mock", "turn_id": "test-1", "cwd": str(env["work"]),
                   "prompt": "Please remember that I prefer compact commits"}
        try:
            context = run(hooks.before_prompt({**payload, "hook_event_name": "UserPromptSubmit"}))
            assert "Always use the blue editor" in context, calls
            run(hooks.after_turn({**payload, "hook_event_name": "Stop", "last_assistant_message": "Understood."}))
        finally:
            server.shutdown()
            thread.join()
    batch = next(body for method, path, body in calls if method == "POST" and path.endswith("/messages/batch"))
    assert payload["prompt"] in json.dumps(batch) and "Understood." in json.dumps(batch)
    assert "blue editor" not in json.dumps(batch)
    assert any(method == "POST" and path.endswith("/commit") for method, path, _ in calls)
