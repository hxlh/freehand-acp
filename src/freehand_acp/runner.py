"""One run of `freehand -p - --json`: start it, read its events, stop it.

Stopping sends SIGINT first, which Freehand treats as the person interrupting: it closes the open tool calls in its
transcript, records the interruption and exits with 130, so the next prompt resumes a consistent session. SIGTERM and
SIGKILL follow only if it does not exit in time.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
from collections import deque
from typing import Any, AsyncIterator

LINE_LIMIT = 64 * 1024 * 1024        # a tool_end line carries a whole command output
INTERRUPT_GRACE_S = 15.0
TERMINATE_GRACE_S = 5.0


class FreehandRun:
    def __init__(self, argv: list[str], cwd: str, message: str, env: dict[str, str] | None = None) -> None:
        self.argv, self.cwd, self.message, self.env = argv, cwd, message, env
        self.proc: asyncio.subprocess.Process | None = None
        self.stderr_tail: deque[str] = deque(maxlen=40)
        self.other_output: list[str] = []          # stdout lines that are not JSON events
        self.cancelled = False
        self._stderr_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self.proc = await asyncio.create_subprocess_exec(
            *self.argv, cwd=self.cwd, env=self.env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=LINE_LIMIT,
            start_new_session=True)
        assert self.proc.stdin is not None
        self.proc.stdin.write(self.message.encode("utf-8"))
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            await self.proc.stdin.drain()
        self.proc.stdin.close()
        self._stderr_task = asyncio.create_task(self._read_stderr())

    async def _read_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        while True:
            line = await self.proc.stderr.readline()
            if not line:
                return
            self.stderr_tail.append(line.decode("utf-8", errors="replace").rstrip())

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        assert self.proc is not None and self.proc.stdout is not None
        while True:
            line = await self.proc.stdout.readline()
            if not line:
                break
            raw = line.decode("utf-8", errors="replace").strip()
            if not raw:
                continue
            try:
                event = json.loads(raw)
            except ValueError:
                self.other_output.append(raw)
                continue
            if isinstance(event, dict):
                yield event

    async def wait(self) -> int:
        assert self.proc is not None
        rc = await self.proc.wait()
        if self._stderr_task is not None:
            with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(self._stderr_task, 2)
        return rc

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def cancel(self) -> None:
        """Interrupt the run, escalating if it does not stop."""
        self.cancelled = True
        if not self.running:
            return
        assert self.proc is not None
        for sig, grace in ((signal.SIGINT, INTERRUPT_GRACE_S), (signal.SIGTERM, TERMINATE_GRACE_S)):
            with contextlib.suppress(ProcessLookupError):
                self.proc.send_signal(sig)
            try:
                await asyncio.wait_for(asyncio.shield(self.proc.wait()), grace)
                return
            except asyncio.TimeoutError:
                continue
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.proc.pid, signal.SIGKILL)

    def stderr_text(self, lines: int = 12) -> str:
        return "\n".join(list(self.stderr_tail)[-lines:])
