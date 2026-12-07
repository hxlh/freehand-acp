"""Optional companion run with Freehand's own Python, not imported into the ACP process."""
from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any


def interpreter(argv: list[str]) -> list[str]:
    """Find the Python behind a pip/uv/pipx Freehand entry point, or use an explicit override."""
    override = os.environ.get("FREEHAND_ACP_NATIVE_PYTHON")
    if override:
        return [str(Path(override).expanduser())]
    if len(argv) != 1:
        return []
    from shutil import which

    path = which(argv[0])
    if not path:
        return []
    try:
        with open(path, "rb") as script:
            first = script.readline(512).decode()
            body = script.read(2048)
        if not first.startswith("#!") or b"from freehand.cli import main" not in body:
            return []
        parts = shlex.split(first[2:])
        if parts and re.fullmatch(r"python(?:\d+(?:\.\d+)?)?", Path(parts[-1]).name):
            return parts
    except (OSError, ValueError):
        pass
    return []


def argv_for(executable: list[str], *args: str) -> list[str]:
    python = interpreter(executable)
    # Do not put this script's directory on sys.path: the adapter's freehand.py
    # would shadow the installed Freehand package.
    return [*python, "-I", str(Path(__file__).absolute()), *args] if python else []


def _with_snapshots(args: list[str]) -> int:
    from freehand import cli
    from freehand.runtime.agent import Agent
    from freehand.snapshots import SnapshotError, Snapshots, store_for

    if not all(hasattr(Snapshots, name) for name in ("finish", "preview_restore_to", "_locked")):
        return cli.main(args)
    run = Agent.run_turn

    def wrapped(agent: Any, *args: Any, **kwargs: Any) -> Any:
        cwd, d = Path.cwd(), agent.h
        if Path(agent.cfg.get("workdir") or cwd).resolve() != cwd.resolve():
            return run(agent, *args, **kwargs)
        snaps = Snapshots(d, cwd)
        acp_home = Path(os.environ.get("FREEHAND_ACP_HOME") or Path.home() / ".freehand-acp")
        if snaps.disabled or any(path.resolve().is_relative_to(cwd.resolve()) for path in (snaps.git_dir, d, acp_home)):
            return run(agent, *args, **kwargs)
        with _workspace_lock(store_for(cwd), exclusive=False):
            return snapshotted(agent, snaps, *args, **kwargs)

    def snapshotted(agent: Any, snaps: Any, *args: Any, **kwargs: Any) -> Any:
        # Agent.run()/submit() hold the native session lock around run_turn().
        commit = None
        try:
            with snaps._locked():
                commit = snaps.checkpoint("ACP turn")
        except (SnapshotError, OSError):
            print("freehand-acp: could not take the pre-turn snapshot", file=sys.stderr)
        result = run(agent, *args, **kwargs)
        if commit and result[0] in ("done", "replied"):
            try:
                with snaps._locked():
                    snaps.finish(commit, snaps._commit("after ACP turn"))
            except (SnapshotError, OSError):
                print("freehand-acp: could not take the post-turn snapshot", file=sys.stderr)
        return result

    Agent.run_turn = wrapped
    return cli.main(args)


@contextlib.contextmanager
def _workspace_lock(git_dir: Path, *, exclusive: bool):
    """Keep a confirmed restore from racing another ACP turn in the same workspace."""
    import fcntl

    git_dir.mkdir(parents=True, exist_ok=True)
    with (git_dir / "freehand-acp-turn.lock").open("a+") as lock:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(lock, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("An ACP turn or restore is active in this folder. Wait for it to finish.") from None
        yield


@contextlib.contextmanager
def _session_lock(d: Path):
    """Coordinate mutations with the native runtime, without loading credentials or an Agent."""
    import fcntl

    state = d / ".state"
    state.mkdir(exist_ok=True)
    with (state / "session.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("The Freehand session is active elsewhere; wait for its turn to finish.") from None
        yield


def _operate(operation: str, data: dict[str, Any]) -> Any:
    from freehand import session
    from freehand.runtime.auth import home
    from freehand.snapshots import Snapshots, store_for

    if operation == "mcp":
        from freehand import mcp

        servers = mcp.servers(session.load_settings())
        name = data["argument"]
        if not name:
            return {"servers": sorted(servers)}
        if name not in servers:
            raise ValueError("Unknown MCP server. Run `/mcp` to list servers.")
        with mcp.open_client(name, servers[name], timeout=20) as client:
            return {"tools": [str(tool["name"]) for tool in client.tools()]}
    sid = data["id"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", sid):
        raise ValueError("Invalid Freehand session ID.")
    d = home() / "sessions" / sid
    cwd = Path.cwd()
    recorded = session.info(d).get("cwd")
    if not recorded or Path(recorded).resolve() != cwd.resolve():
        raise ValueError("This Freehand session is missing or belongs to a different folder.")
    with _session_lock(d):
        if operation == "rename":
            session.set_title(d, data["argument"])
            return {}
        if operation == "fork":
            recorded_transcript = d / "transcript.json"
            if not recorded_transcript.is_file() or not json.loads(recorded_transcript.read_text()).get("items"):
                raise ValueError("There is no model transcript to fork yet.")
            return {"id": session.fork(d).name}
        snaps = Snapshots(d, cwd)
        if not all(hasattr(snaps, name) for name in ("diff", "preview_restore_to", "_locked")):
            raise ValueError("File checkpoints require a compatible Freehand runtime (tested with 0.1.2).")
        if snaps.disabled or not snaps.entries():
            raise ValueError("No file checkpoints for this session. Send a new normal message first.")
        gate = (_workspace_lock(store_for(cwd), exclusive=True)
                if operation in ("undo", "undo_preview") else contextlib.nullcontext())
        with gate, snaps._locked():
            entries = snaps.entries()
            if not entries:
                raise ValueError("No file checkpoints for this session.")
            if operation == "diff":
                entry = entries[0] if data["all"] else entries[-1]
                return snaps.diff(entry["commit"], max_chars=32_000, path=data["path"])
            selected = entries[-1]
            # Never undo an inherited branch checkpoint or a legacy checkpoint lacking an end boundary.
            if selected.get("owner") != sid or not selected.get("end"):
                raise ValueError("This checkpoint does not have a safe turn boundary owned by this session.")
            token = selected["commit"]
            files = snaps.preview_restore_to(token)
            if len(files) > 150:
                raise ValueError("Too many affected files for a safe chat preview. Inspect `/diff` and restore with Git.")
            for row in files:
                path = Path(row["path"])
                target = cwd / path
                if (path.is_absolute() or ".." in path.parts or target.is_dir()
                        or any((cwd / parent).is_symlink() for parent in path.parents)):
                    raise ValueError("Undo refuses directory replacements and paths beneath symlinks. Review `/diff`.")
            if operation == "undo_preview":
                return {"files": files, "commit": token}
            if operation == "undo" and data["commit"] == token:
                # The native undo re-checks changes made after the turn and conflicting snapshots.
                undone = snaps.undo(require_end=True)
                return {"files": [{"path": path, "status": status} for status, path in undone[1]] if undone else []}
            raise ValueError("The checkpoint changed. Run `/undo` again to review it.")


def main(args: list[str]) -> int:
    if args[0] == "run":
        return _with_snapshots(args[1:])
    from freehand.snapshots import SnapshotError

    # Downstream diagnostic messages may contain configuration values. Leave stdout for the envelope only.
    output = sys.stdout
    try:
        with contextlib.redirect_stdout(sys.stderr):
            result = _operate(args[0], json.load(sys.stdin))
        output.write(json.dumps({"result": result}))
    except (SnapshotError, ValueError) as exc:
        output.write(json.dumps({"error": str(exc)[:800]}))
    except Exception:
        output.write(json.dumps({"error": "Freehand could not complete this operation."}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
