"""Command-line entry point: devices, capture, analyze, export. replay and run are planned."""

from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
from pathlib import Path

from . import __version__


def _log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def cmd_devices(args) -> int:
    from .transport import CP2110_PID, CP2110_VID, UDEV_HINT, TransportError, find_cp2110

    try:
        devices = find_cp2110()
    except TransportError as exc:
        _log(str(exc))
        return 1
    if not devices:
        _log(f"no device {CP2110_VID:04X}:{CP2110_PID:04X} found. Is the EZL02 plugged in? (lsusb | grep 10c4)")
        return 1
    for d in devices:
        path = d["path"].decode() if isinstance(d["path"], bytes) else d["path"]
        print(f"{path}  {d.get('manufacturer_string')} / {d.get('product_string')}  serial={d.get('serial_number')}")
    import os

    first = devices[0]["path"]
    first = first.decode() if isinstance(first, bytes) else first
    if first.startswith("/dev/") and not os.access(first, os.R_OK | os.W_OK):
        _log(f"cannot read/write {first}. {UDEV_HINT}")
        return 1
    return 0


def cmd_capture(args) -> int:
    from .capture import run_capture
    from .transport import SerialTransport, SimTransport

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    factory = (lambda: SimTransport()) if args.simulate else (lambda: SerialTransport(args.port, args.baud))
    return run_capture(
        factory, Path(args.outdir), start_mode=args.start, baud=args.baud, rotate_bytes=args.rotate_mb << 20,
        min_free_bytes=args.min_free_mb << 20, stop=stop, log=_log, verbose=not args.quiet,
        status_every=args.status_every,
    )


def cmd_analyze(args) -> int:
    from .analyze import analyze, render

    report = analyze(args.paths)
    print(json.dumps(report, indent=2) if args.json else render(report))
    return 0


def cmd_export(args) -> int:
    from .export import export_passings

    stats: dict = {}
    out = open(args.output, "w", encoding="utf-8") if args.output else sys.stdout
    try:
        for rec in export_passings(args.paths, decoder=args.decoder, stats=stats):
            out.write(json.dumps(rec, separators=(",", ":")) + "\n")
    finally:
        if args.output:
            out.close()
    _log(f"exported {stats['passings']} passing(s); skipped {stats['bad_crc']} with a bad checksum")
    return 0


def cmd_todo(args) -> int:
    _log(f"goone-easylap {args.cmd}: not implemented yet")
    return 2


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="goone-easylap", description="EasyLap EZL02 bridge")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("devices", help="list EZL02 USB bridges and check access").set_defaults(fn=cmd_devices)

    c = sub.add_parser("capture", help="record raw bytes from the device to .cap files (long-running)")
    c.add_argument("outdir", help="directory for .cap files (created if missing)")
    c.add_argument("--port", help="serial port or cp2110:// URL; default: auto-detect the USB EZL02")
    c.add_argument("--baud", type=int, default=38400)
    c.add_argument("--start", choices=["auto", "never", "always"], default="auto",
                   help="send the start command: auto = only if no frames arrive within 6 s (default)")
    c.add_argument("--rotate-mb", type=int, default=64, help="start a new file at this size")
    c.add_argument("--min-free-mb", type=int, default=200, help="stop cleanly if free disk drops below this")
    c.add_argument("--status-every", type=float, default=60.0, help="seconds between status lines")
    c.add_argument("--quiet", action="store_true", help="do not print each passing")
    c.add_argument("--simulate", action="store_true", help="no hardware: generate fake frames (dry run)")
    c.set_defaults(fn=cmd_capture)

    a = sub.add_parser("analyze", help="summarize .cap files and check the parser's assumptions")
    a.add_argument("paths", nargs="+", help=".cap files or directories")
    a.add_argument("--json", action="store_true")
    a.set_defaults(fn=cmd_analyze)

    e = sub.add_parser("export", help="write the passings in .cap files as JSON lines (schemas/passing.schema.json)")
    e.add_argument("paths", nargs="+", help=".cap files or directories")
    e.add_argument("-o", "--output", help="output file (default: stdout)")
    e.add_argument("--decoder", default="easylap-1", help="decoder name to put in each record")
    e.set_defaults(fn=cmd_export)

    for name in ("replay", "run"):
        sub.add_parser(name, help="planned").set_defaults(fn=cmd_todo)

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
