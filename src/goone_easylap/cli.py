"""Command-line entry point. Subcommands arrive with the capture tool."""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    print("goone-easylap: not implemented yet (capture, replay and run are planned)", file=sys.stderr)
    return 2
