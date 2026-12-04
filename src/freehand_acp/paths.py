"""Paths from the client, as paths on the machine Freehand runs on.

Freehand runs on macOS and Linux. On Windows it runs in WSL, while the editor runs on Windows and sends Windows paths
(`D:\\work\\app`, `file:///D:/work/app`, `\\\\wsl.localhost\\Ubuntu\\home\\me\\app`). Those are translated here; any
other path is used as it is.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import unquote, urlsplit

_DRIVE = re.compile(r"^([A-Za-z]):(?:[\\/]|$)")
_WSL_UNC = re.compile(r"^(?:\\\\|//)(?:wsl\.localhost|wsl\$)[\\/][^\\/]+(?P<rest>[\\/].*)?$", re.IGNORECASE)


def is_wsl() -> bool:
    if os.name != "posix":
        return False
    try:
        return "microsoft" in Path("/proc/version").read_text(encoding="utf-8", errors="replace").lower()
    except OSError:
        return False


def to_local_path(value: str) -> str:
    """A path or `file:` URI sent by the client, as a local path. Other URIs are returned unchanged."""
    v = value.strip()
    if v[:5].lower() == "file:":
        parts = urlsplit(v)
        host, path = parts.netloc, unquote(parts.path)
        if host.lower() in ("wsl.localhost", "wsl$"):
            # file://wsl.localhost/Ubuntu/home/me/app: the first segment is the distribution
            segments = path.lstrip("/").split("/", 1)
            return "/" + (segments[1] if len(segments) > 1 else "")
        if host and host.lower() != "localhost":
            v = f"//{host}{path}"
        else:
            v = path[1:] if re.match(r"^/[A-Za-z]:(/|$)", path) else path   # file:///D:/x -> D:/x
    m = _WSL_UNC.match(v)
    if m:
        return (m.group("rest") or "/").replace("\\", "/")
    if _DRIVE.match(v) and os.name == "posix":
        return _drive_path(v)
    return v


def _drive_path(v: str) -> str:
    """`D:\\work\\app` as WSL sees it: `wslpath` knows the mount root; /mnt/<drive> is its default."""
    if shutil.which("wslpath"):
        try:
            out = subprocess.run(["wslpath", "-u", v], capture_output=True, text=True, timeout=5)
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    rest = v[2:].replace("\\", "/").strip("/")
    return f"/mnt/{v[0].lower()}" + (f"/{rest}" if rest else "")
