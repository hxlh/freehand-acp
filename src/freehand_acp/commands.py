"""Local ACP slash commands; these never start a Freehand model turn."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import signal
import tempfile
from pathlib import Path
from typing import Any

from acp.schema import AvailableCommand, AvailableCommandInput, AvailableCommandsUpdate, UnstructuredCommandInput

from freehand_acp import freehand, native
from freehand_acp.prompt import standalone_text
from freehand_acp.store import SessionRecord, home

log = logging.getLogger("freehand_acp.commands")
COMMANDS = {
    "help": ("List Freehand ACP commands and client or terminal equivalents.", ""),
    "model": ("Show or set this session's model.", "[NAME|default]"),
    "effort": ("Show or set reasoning effort.", "[low|medium|high|xhigh|max|default]"),
    "thinking": ("Show or hide streamed reasoning summaries.", "[full|titles|off]"),
    "rename": ("Set this session's title.", "TITLE"),
    "status": ("Show model, provider, reasoning, context and recorded usage.", ""),
    "usage": ("Show this session's recorded tokens and cost.", ""),
    "skills": ("List Freehand skills available in this folder.", ""),
    "mcp": ("List Freehand MCP servers or the tools of one server.", "[SERVER]"),
    "copy": ("Return a reply or code block to copy in Codeg.", "[N|code [N [BLOCK]]]"),
    "context": ("Locate the current editable Freehand transcript on the host.", ""),
    "fork": ("Copy the current transcript into a separate session.", ""),
    "diff": ("Show file changes since a Freehand checkpoint.", "[all] [PATH]"),
    "undo": ("Review file rollback, then confirm with the displayed token.", "[confirm TOKEN]"),
    "login": ("Show how to sign in securely via ACP or the host terminal.", ""),
    "export": ("Save the current Freehand session on the host as HTML (default) or Markdown.", "[html|md]"),
}
CLIENT_COMMANDS = {
    "new": "Use **New conversation** in Codeg and select Freehand. This conversation is unchanged.",
    "resume": "Open the previous conversation in Codeg's conversation list. Use `freehand sessions` in the host terminal to find native Freehand sessions.",
    "quit": "Close this conversation or leave its page in Codeg. The ACP agent cannot close a browser tab.",
    "theme": "Change the theme in Codeg's appearance settings; the Freehand terminal theme does not affect Codeg.",
    "vim": "Vim input is a feature of the Freehand terminal. Use `freehand` in the host terminal for `/vim`.",
    "mouse": "Mouse capture is a Freehand terminal feature. It has no equivalent in Codeg's browser input.",
    "logout": "Run `freehand logout` in the host terminal. It changes shared Freehand credentials, not just this conversation.",
}
ALIASES = {"branch": "fork", "clear": "new", "exit": "quit"}
FORMATS = {"html": ".html", "md": ".md"}
EXPORT_TIMEOUT_S = 30


def available_commands() -> AvailableCommandsUpdate:
    return AvailableCommandsUpdate(available_commands=[
        AvailableCommand(name=name, description=description,
                         input=AvailableCommandInput(root=UnstructuredCommandInput(hint=hint)) if hint else None)
        for name, (description, hint) in COMMANDS.items()
    ])


def match(blocks: list[Any]) -> tuple[str, str] | None:
    parts = standalone_text(blocks).split(maxsplit=1)
    if parts and parts[0].startswith("/"):
        name = parts[0][1:]
        name = ALIASES.get(name, name)
        if name in COMMANDS or name in CLIENT_COMMANDS:
            return name, parts[1] if len(parts) == 2 else ""
    return None


async def execute(record: SessionRecord, name: str, argument: str) -> str:
    if name == "help":
        if argument:
            return "Usage: `/help`."
        return "Freehand ACP commands:\n\n" + "\n".join(
            f"- `/{item}{' ' + hint if hint else ''}` — {description}"
            for item, (description, hint) in COMMANDS.items()) + (
                "\n\nClient or terminal operations (guidance only): " + ", ".join(f"`/{n}`" for n in CLIENT_COMMANDS)
                + ".\n\nAliases: `/branch`, `/clear`, `/exit`.")
    if name in CLIENT_COMMANDS:
        return CLIENT_COMMANDS[name]
    if name == "login":
        return ("Use **Freehand sign-in** if your ACP client offers a terminal sign-in, or run `freehand login` "
                "in the host terminal. Do not paste credentials into the chat.")
    if name in ("status", "usage"):
        return describe_session(record, name == "status")
    if name == "skills":
        raw = await _capture([*freehand.command(), "skills"], record.cwd)
        return fenced(raw.decode("utf-8", errors="replace").strip()) if raw else "Could not list Freehand skills."
    if name == "mcp":
        data = await native_call(record, "mcp", argument=argument)
        label = "MCP tools" if argument else "Freehand MCP servers"
        return f"{label}:\n\n" + fenced("\n".join(data.get("tools" if argument else "servers", [])) or "(none)")
    if name == "copy":
        return copy_reply(record, argument)
    if name == "context":
        d = session_dir(record)
        path = d / "transcript.json" if d is not None else None
        if path is None or not path.is_file():
            return "No editable Freehand transcript yet. Send a normal message first."
        return (f"Freehand's editable transcript on the host:\n\n    {path.absolute()}\n\n"
                "Open it in a host editor while the session is idle. Freehand reads and validates changes on the "
                "next normal message. Do not share the transcript; it can contain private context and tool output.")
    if name == "diff":
        every = argument == "all" or argument.startswith("all ")
        path = argument[3:].strip() if every else argument
        if path and (Path(path).is_absolute() or ".." in Path(path).parts or path.startswith(":") or "\0" in path):
            raise CommandError("Use a path relative to the project folder.")
        data = await native_call(record, "diff", all=every, path=path)
        if not data["files"]:
            return "No file changes since " + ("the first checkpoint." if every else "the last checkpoint.")
        heading = "File changes since " + ("the first checkpoint:" if every else "the last checkpoint:")
        return (heading + "\n\n" + files_text(data["files"]) + "\n\n" + fenced(data["patch"], "diff")
                + ("\n\nDiff truncated; pass a path to narrow it." if data["cut"] else ""))
    if name != "export":
        raise CommandError(f"Unsupported command: /{name}")
    fmt = argument.lower() or "html"
    if fmt not in FORMATS:
        return "Usage: `/export [html|md]`. Exports are saved on the host; custom paths are not supported."
    if not record.freehand_id or freehand.session_dir(record.freehand_id) is None:
        return "There is no Freehand session to export yet. Send a regular message first."
    return await _export(record.cwd, record.freehand_id, fmt)


class CommandError(ValueError):
    pass


def session_dir(record: SessionRecord) -> Path | None:
    return freehand.session_dir(record.freehand_id) if record.freehand_id else None


async def _capture(argv: list[str], cwd: str, payload: bytes | None = None, *, timeout: float | None = 30) -> bytes | None:
    # Spool output off the ACP pipe, and keep diagnostic output private.
    proc: asyncio.subprocess.Process | None = None
    try:
        with tempfile.TemporaryFile() as out:
            launch = asyncio.create_task(asyncio.create_subprocess_exec(
                *argv, cwd=cwd, stdin=asyncio.subprocess.PIPE if payload is not None else asyncio.subprocess.DEVNULL,
                stdout=out, stderr=asyncio.subprocess.DEVNULL, start_new_session=True))
            try:
                proc = await asyncio.shield(launch)
                await asyncio.wait_for(proc.communicate(payload), timeout)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                if proc is None:
                    proc = await launch
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()
                raise
            out.seek(0)
            raw = out.read(2 * 1024 * 1024 + 1)
            return raw if proc.returncode == 0 and len(raw) <= 2 * 1024 * 1024 else None
    except (OSError, ValueError, asyncio.TimeoutError):
        return None


async def native_call(record: SessionRecord, operation: str, **kwargs: Any) -> dict[str, Any]:
    if operation != "mcp" and session_dir(record) is None:
        raise CommandError("No Freehand session yet. Send a normal message first.")
    argv = native.argv_for(freehand.command(), operation)
    if not argv:
        raise CommandError("This operation needs Freehand's Python runtime (see `FREEHAND_ACP_NATIVE_PYTHON`).")
    raw = await _capture(argv, record.cwd, json.dumps({"id": record.freehand_id, **kwargs}).encode(),
                         timeout=None if operation == "undo" else 30)
    if not raw:
        raise CommandError("Freehand could not complete this operation (runtime unavailable, failed, or timed out).")
    try:
        result = json.loads(raw)
        if "error" in result:
            raise CommandError(str(result["error"]))
        return result["result"]
    except (json.JSONDecodeError, KeyError) as exc:
        raise CommandError("Freehand returned an invalid response.") from exc


def fenced(value: str, language: str = "text") -> str:
    ticks = "`" * max(3, max((len(s) for s in re.findall(r"`+", value)), default=0) + 1)
    return f"{ticks}{language}\n{value}\n{ticks}"


def files_text(files: list[dict[str, Any]]) -> str:
    rows = [f"{f['status']} {f['path']!r}" for f in files[:150]]
    if len(files) > 150:
        rows.append(f"… {len(files) - 150} more files")
    return fenced("\n".join(rows))


def describe_session(record: SessionRecord, status: bool) -> str:
    d = session_dir(record)
    cfg = (freehand.read_json(d / "config.json") or {}) if d else freehand.defaults()
    meta = (freehand.read_json(d / ".state" / "meta.json") or {}) if d else {}
    fields: list[str] = []
    if status:
        fields.extend((f"Model: {record.model or cfg.get('model') or 'Freehand default'}",
                       f"Effort: {record.effort or cfg.get('reasoning_effort') or 'Freehand default'}",
                       f"Provider: {cfg.get('provider') or 'Freehand default'}",
                       f"Authentication: {meta.get('auth') or 'not recorded'}",
                       f"Reasoning summaries: {record.thinking}"))
    if d and (usage := freehand.usage(d)):
        used, size, cost = usage
        fields.append(f"Context: {used:,} / {size:,} tokens")
        if cost is not None:
            fields.append(f"Cost: ${cost:.4f}")
    for key, label in (("model_calls", "Model calls"), ("input_tokens", "Input tokens"),
                       ("cached_tokens", "Cached tokens"), ("output_tokens", "Output tokens")):
        if isinstance(meta.get(key), int):
            fields.append(f"{label}: {meta[key]:,}")
    return "\n".join(f"- {row}" for row in fields) or "No Freehand usage has been recorded yet."


def copy_reply(record: SessionRecord, argument: str) -> str:
    found = re.fullmatch(r"(?:([0-9]{1,6})|code(?: ([0-9]{1,6})(?: ([0-9]{1,6}))?)?)?", argument)
    if not found:
        return "Usage: `/copy [N]` or `/copy code [N [BLOCK]]`."
    plain, code_n, block = found.groups()
    d = session_dir(record)
    replies = freehand.replies(d) if d else []
    n = int(plain or code_n or 1)
    if not 1 <= n <= len(replies):
        return f"There are {len(replies)} saved replies to copy."
    reply = replies[-n]
    if argument.startswith("code"):
        blocks = re.findall(r"^ {0,3}(`{3,}|~{3,})[^\n]*\n(.*?)^ {0,3}\1[ \t]*$", reply, re.M | re.S)
        pick = int(block or 1)
        if len(blocks) > 1 and block is None:
            return f"There are {len(blocks)} code blocks. Use `/copy code {n} BLOCK` to choose one."
        if not 1 <= pick <= len(blocks):
            return "No such code block in the selected reply."
        reply = blocks[pick - 1][1].rstrip("\n")
    return "Use Codeg's Copy button on this block:\n\n" + fenced(reply)


async def _export(cwd: str, freehand_id: str, fmt: str) -> str:
    target: Path | None = None
    saved = False
    try:
        argv = [*freehand.command(), "sessions", "export", freehand_id]
        if fmt == "html":
            argv.append("--html")
        directory = home().absolute() / "exports"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, path = tempfile.mkstemp(dir=directory, prefix=f"freehand-{freehand_id}-", suffix=FORMATS[fmt])
        target = Path(path)
        with os.fdopen(fd, "wb") as out:
            proc = await asyncio.create_subprocess_exec(
                *argv, cwd=cwd, stdin=asyncio.subprocess.DEVNULL, stdout=out,
                stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
            try:
                rc = await asyncio.wait_for(proc.wait(), EXPORT_TIMEOUT_S)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()
                raise
        if rc != 0:
            log.warning("Freehand export exited with code %d", rc)
            return "Freehand could not export this session. No file was saved."
        saved = True
        return (f"Saved the Freehand session on the host:\n\n    {target}\n\n"
                "This is Freehand's native export and may include context injected by hooks.")
    except asyncio.TimeoutError:
        return "Freehand export timed out. No file was saved."
    except (OSError, ValueError) as exc:
        log.warning("Could not run Freehand export (%s)", type(exc).__name__)
        return "Could not run Freehand export or write the export file on the host."
    finally:
        if target is not None and not saved:
            with contextlib.suppress(OSError):
                target.unlink()
