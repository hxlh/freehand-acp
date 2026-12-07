"""Exercise the installed Freehand runtime without credentials, network or real sessions."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from freehand_acp import native


@pytest.fixture
def runtime(env):
    found = shutil.which("freehand") or str(Path.home() / ".local" / "bin" / "freehand")
    python = native.interpreter([found])
    if not python or not shutil.which("git"):
        pytest.skip("needs the installed Freehand Python runtime and Git")
    cwd = env["work"]
    isolated = {key: value for key, value in os.environ.items()
                if key in ("PATH", "LANG", "LC_ALL", "FREEHAND_HOME", "FREEHAND_ACP_HOME")}
    private_home = env["work"].parent / "home"
    private_home.mkdir()
    isolated.update(HOME=str(private_home), GIT_CONFIG_NOSYSTEM="1", PYTHONDONTWRITEBYTECODE="1")

    def run(*args, payload=None):
        return subprocess.run([*python, *args], input=payload, cwd=cwd, env=isolated, check=True,
                              capture_output=True, text=True, timeout=20).stdout.strip()

    def call(op, sid, **args):
        return json.loads(run("-I", str(Path(native.__file__).resolve()), op, payload=json.dumps({"id": sid, **args})))

    return run, call


def test_real_checkpoints_diff_and_undo_preserve_later_edits(env, runtime):
    run, call = runtime
    work = env["work"]
    (work / "tracked.txt").write_text("before\n")
    sid = run("-c", """
from pathlib import Path
from types import SimpleNamespace
import sys
from freehand import cli, session
from freehand.runtime.agent import Agent
sys.path.insert(0, sys.argv[1])
import native

def turn(agent, **kwargs):
    Path('tracked.txt').write_text('after\\n')
    Path('added.txt').write_text('new\\n')
    return 'done', 'ok'

Agent.run_turn = turn
def fake_cli(args):
    d = session.create(Path.cwd(), interactive=False)
    agent = SimpleNamespace(h=d, cfg={'workdir': str(Path.cwd())})
    Agent.run_turn(agent, interactive=False)
    print(d.name)
    return 0
cli.main = fake_cli
native.main(['run'])
""", str(Path(native.__file__).parent.resolve()))
    diff = call("diff", sid, all=False, path="tracked.txt")["result"]
    assert [f["path"] for f in diff["files"]] == ["tracked.txt"]
    assert "+after" in diff["patch"]
    preview = call("undo_preview", sid)["result"]
    assert {f["path"] for f in preview["files"]} == {"tracked.txt", "added.txt"}
    assert (work / "added.txt").is_file() and (work / "tracked.txt").read_text() == "after\n"
    (work / "tracked.txt").write_text("manual edit\n")
    refused = call("undo", sid, commit=preview["commit"])
    assert "changed after" in refused["error"]
    assert (work / "tracked.txt").read_text() == "manual edit\n"
    (work / "tracked.txt").write_text("after\n")
    (work / "unrelated.txt").write_text("keep this\n")
    assert "result" in call("undo", sid, commit=preview["commit"])
    assert (work / "tracked.txt").read_text() == "before\n"
    assert not (work / "added.txt").exists()
    assert (work / "unrelated.txt").read_text() == "keep this\n"


def test_real_fork_and_rename(env, runtime):
    run, call = runtime
    sid = run("-c", """
from pathlib import Path
from freehand import session
from freehand.runtime.agent import Agent
d = session.create(Path.cwd(), interactive=False)
a = Agent(d)
a.start()
a.items = [a.provider.user([{'type': 'input_text', 'text': 'Test prompt'}])]
a.save_transcript()
print(d.name)
""")
    assert call("rename", sid, argument="Example")["result"] == {}
    fork = call("fork", sid)["result"]["id"]
    root = env["fh_home"] / "sessions"
    assert fork != sid
    assert json.loads((root / sid / "session.json").read_text())["title"] == "Example"
    assert json.loads((root / fork / "session.json").read_text())["title"] == "Example (branch)"
    assert "Test prompt" in (root / fork / "transcript.json").read_text()


def test_fork_over_acp_stdio(env, runtime):
    import asyncio
    import sys

    from acp import PROTOCOL_VERSION, spawn_agent_process

    from test_stdio import Client

    run, _ = runtime
    sid = run("-c", """
from pathlib import Path
from freehand import session
from freehand.runtime.agent import Agent
d = session.create(Path.cwd(), interactive=False)
a = Agent(d)
a.start()
a.items = [a.provider.user([{'type': 'input_text', 'text': 'Test prompt'}])]
a.save_transcript()
print(d.name)
""")
    executable = shutil.which("freehand") or str(Path.home() / ".local" / "bin" / "freehand")
    python = native.interpreter([executable])[-1]
    child_env = {**os.environ, "PYTHONPATH": str(Path(native.__file__).resolve().parents[1]),
                 "HOME": str(env["work"].parent / "home"), "FREEHAND_ACP_NATIVE_PYTHON": python}

    async def verify():
        client = Client()
        async with spawn_agent_process(client, sys.executable, "-B", "-m", "freehand_acp", env=child_env,
                                       use_unstable_protocol=True) as (conn, _proc):
            init = await conn.initialize(protocol_version=PROTOCOL_VERSION)
            assert init.agent_capabilities.session_capabilities.fork is not None
            branch = await conn.fork_session(session_id=sid, cwd=str(env["work"]))
            assert branch.session_id != sid
            await conn.load_session(session_id=branch.session_id, cwd=str(env["work"]), mcp_servers=[])
        return client.updates

    assert any(update.session_update == "available_commands_update" for update in asyncio.run(verify()))
