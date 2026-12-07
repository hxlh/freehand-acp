"""`freehand-acp`: the ACP agent on standard input and output. `freehand-acp --login` signs in to Freehand."""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys

from freehand_acp import __version__, freehand


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="freehand-acp",
        description="Use Freehand from Agent Client Protocol clients (unofficial adapter). An ACP client starts this "
                    "program and talks to it over standard input and output.")
    parser.add_argument("--version", action="version", version=f"freehand-acp {__version__}")
    parser.add_argument("--login", action="store_true",
                        help="run `freehand login` (the terminal sign-in an ACP client may offer), then exit")
    args, rest = parser.parse_known_args(argv)
    if args.login:
        cmd = [*freehand.command(), "login", *rest]
        try:
            os.execvp(cmd[0], cmd)
        except OSError as exc:
            print(f"Could not run {cmd[0]}: {exc}", file=sys.stderr)
            return 1
    if rest:
        parser.error(f"unrecognized arguments: {' '.join(rest)}")
    logging.basicConfig(stream=sys.stderr, level=os.environ.get("FREEHAND_ACP_LOG", "WARNING").upper(),
                        format="freehand-acp %(levelname)s %(message)s")
    from acp import run_agent

    from freehand_acp.agent import FreehandAgent
    try:
        asyncio.run(run_agent(FreehandAgent(), use_unstable_protocol=True))
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
