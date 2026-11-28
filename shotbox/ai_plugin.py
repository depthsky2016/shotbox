"""Pair, inspect, and revoke local AI clients for Shotbox Personal Input.

Examples:
  python -m shotbox.ai_plugin pair --name "Claude Desktop" --scope context.inbox.read --scope context.search --scope context.detail.read
  python -m shotbox.ai_plugin clients
  python -m shotbox.ai_plugin revoke 3
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from . import ai_context


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Manage Shotbox Personal Input clients")
    sub = parser.add_subparsers(dest="command", required=True)

    pair = sub.add_parser("pair", help="Create a client and print its token once")
    pair.add_argument("--name", required=True, help="Human-readable AI client name")
    pair.add_argument("--scope", action="append", default=[], choices=sorted(ai_context.SCOPES))

    sub.add_parser("clients", help="List paired clients without secrets")
    revoke = sub.add_parser("revoke", help="Revoke one client immediately")
    revoke.add_argument("client_id", type=int)
    return parser


def _mcp_launch_config(token: str) -> dict:
    """Prefer the installed bundle's launcher; retain source/venv fallback."""
    executable = Path(sys.executable).resolve()
    bundled_launcher = executable.parent.parent / "Resources" / "shotbox-mcp"
    if bundled_launcher.exists():
        return {"command": str(bundled_launcher), "args": [], "env": {"SHOTBOX_CONTEXT_TOKEN": token}}
    return {
        "command": sys.executable,
        "args": ["-m", "shotbox.ai_mcp"],
        "env": {"SHOTBOX_CONTEXT_TOKEN": token},
    }


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "pair":
        client = ai_context.create_client(args.name, args.scope)
        result = {
            "client": {k: client[k] for k in ("id", "name", "scopes", "created_at")},
            "token": client["token"],
            "http": {
                "base_url": "http://127.0.0.1:5176/context/v1",
                "authorization": "Bearer " + client["token"],
            },
            "mcp": _mcp_launch_config(client["token"]),
            "warning": "The token is shown once. Store it only in the selected AI client's local configuration.",
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "clients":
        print(json.dumps(ai_context.list_clients(), ensure_ascii=False, indent=2))
        return 0
    if args.command == "revoke":
        if not ai_context.revoke_client(args.client_id):
            print("Client was not found or already revoked.", file=sys.stderr)
            return 1
        print(f"Client {args.client_id} revoked.")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
