"""Local entry points for Home Manager, the terminal and the operator."""

import argparse
import asyncio
import contextlib
import json
import logging
import re
import signal
import sys

from .backends import Unavailable
from .common import connect
from .relay import relay


def session_name(value):
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]*", value):
        raise argparse.ArgumentTypeError("Use a simple tmux session name")
    return value


async def daemon(args):
    # Only the watcher needs the controller, planner and sizing monitor.
    from .controller import Controller

    current = asyncio.current_task()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, current.cancel)
    with contextlib.suppress(asyncio.CancelledError):
        await Controller(args).run()


def main():
    parser = argparse.ArgumentParser(
        description="Mirror one tmux session into native Rex terminals."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    watch = commands.add_parser("watch", help="run the bridge in the foreground")
    watch.add_argument("--session", type=session_name, help="tmux session (default: auto-detect)")
    watch.add_argument("--label", default="tmux", help="name for a new Rex session")
    watch.add_argument(
        "--no-create", dest="create", action="store_false", help="wait for an existing tmux session"
    )
    watch.add_argument(
        "--scope", action="store_true", help="start new tmux servers in a systemd scope"
    )
    commands.add_parser("status", help="show live state as JSON")
    commands.add_parser("restore", help="reconcile missing views, including the last closed block")
    commands.add_parser("recover", help="recover an archived window").add_argument("window")
    commands.add_parser("relay", help="run a managed Rex terminal").add_argument("key")
    shell = commands.add_parser("shell", help="join if this shell belongs to the managed session")
    shell.add_argument("--prepare", type=int, metavar="PID", help=argparse.SUPPRESS)
    args = parser.parse_args()
    logging.basicConfig(format="%(levelname)s %(message)s", level=logging.INFO)
    try:
        if args.command == "watch":
            if not args.label.strip() or len(args.label.encode()) > 100:
                parser.error("Use a nonempty label of at most 100 bytes")
            asyncio.run(daemon(args))
            return 0
        if args.command in ("relay", "shell"):
            return relay(getattr(args, "key", None), getattr(args, "prepare", None))
        request = {"action": args.command, "window": getattr(args, "window", None)}
        with connect(request) as sock, sock.makefile("rb") as stream:
            result = json.loads(stream.readline())
        print(json.dumps(result, indent=2))
        return 0 if result.get("ready", True) and result.get("action") != "retry" else 1
    except (Unavailable, ValueError, OSError, RuntimeError) as exc:
        print(f"tmux-rex-bridge: {exc}", file=sys.stderr)
        return 1
