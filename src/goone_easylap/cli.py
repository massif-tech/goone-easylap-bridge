"""Command-line entry point: devices, capture, analyze, export, run, replay."""

from __future__ import annotations

import argparse
import json
import os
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


def _stop_on_signals() -> threading.Event:
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    return stop


def cmd_capture(args, sink=None, stop=None) -> int:
    from .capture import run_capture
    from .transport import SerialTransport, SimTransport

    stop = stop or _stop_on_signals()
    factory = (lambda: SimTransport()) if args.simulate else (lambda: SerialTransport(args.port, args.baud))
    return run_capture(
        factory, Path(args.outdir), start_mode=args.start, baud=args.baud, rotate_bytes=args.rotate_mb << 20,
        min_free_bytes=args.min_free_mb << 20, stop=stop, log=_log, verbose=not args.quiet,
        status_every=args.status_every, sink=sink,
    )


def _mqtt_client(args):
    from .mqtt import PahoClient

    password = os.environ.get("GOONE_MQTT_PASSWORD")  # not a flag: command lines show up in `ps`
    return PahoClient(args.mqtt_host, args.mqtt_port, decoder=args.decoder, username=args.mqtt_user,
                      password=password, tls=args.mqtt_tls, log=_log, max_queued=args.mqtt_queue)


def cmd_run(args) -> int:
    """The capture loop (raw bytes still recorded to OUTDIR) plus publishing to MQTT."""
    from .bridge import MqttSink

    stop = _stop_on_signals()
    client = _mqtt_client(args)
    sink = MqttSink(client, args.decoder, status_every=args.mqtt_status_every, log=_log)
    client.on_connected = sink.broker_connected
    try:
        return cmd_capture(args, sink=sink, stop=stop)
    finally:
        sink.close()


def cmd_replay(args) -> int:
    from .mqtt import FakeClient
    from .replay import load_passings, replay

    stop = _stop_on_signals()
    client = FakeClient() if args.dry_run else _mqtt_client(args)
    try:
        sent = replay(load_passings(args.paths), client, decoder=args.decoder, speed=args.speed,
                      max_gap=args.max_gap, stop=stop, log=_log if not args.quiet else (lambda m: None))
    finally:
        client.close()
    _log(f"replayed {sent} passing(s) as decoder '{args.decoder}'" + (" (dry run, nothing sent)" if args.dry_run else ""))
    return 0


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


def _add_capture_args(c) -> None:
    c.add_argument("outdir", help="directory for .cap files (created if missing)")
    c.add_argument("--port", help="serial port or cp2110:// URL; default: auto-detect the USB EZL02")
    c.add_argument("--baud", type=int, default=38400)
    c.add_argument("--start", choices=["auto", "never", "always"], default="auto",
                   help="send the start command: auto = only if no frames arrive within 6 s (default)")
    c.add_argument("--rotate-mb", type=int, default=64, help="start a new file at this size")
    c.add_argument("--min-free-mb", type=int, default=200, help="stop cleanly if free disk drops below this")
    c.add_argument("--status-every", type=float, default=60.0, help="seconds between status log lines")
    c.add_argument("--quiet", action="store_true", help="do not print each passing")
    c.add_argument("--simulate", action="store_true", help="no hardware: generate fake frames (dry run)")


def _add_mqtt_args(c, default_decoder: str) -> None:
    c.add_argument("--decoder", default=default_decoder, help="decoder id in topics and records (default: %(default)s)")
    c.add_argument("--mqtt-host", default="localhost")
    c.add_argument("--mqtt-port", type=int, default=1883)
    c.add_argument("--mqtt-user")
    c.add_argument("--mqtt-tls", action="store_true", help="TLS with the system CA certificates")
    c.add_argument("--mqtt-queue", type=int, default=5000,
                   help="passings to hold in RAM while the broker is down, ~2 KB each (default: %(default)s)")
    c.epilog = "The MQTT password is read from the GOONE_MQTT_PASSWORD environment variable."


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="goone-easylap", description="EasyLap EZL02 bridge")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("devices", help="list EZL02 USB bridges and check access").set_defaults(fn=cmd_devices)

    c = sub.add_parser("capture", help="record raw bytes from the device to .cap files (long-running)")
    _add_capture_args(c)
    c.set_defaults(fn=cmd_capture)

    r = sub.add_parser("run", help="record raw bytes to OUTDIR and publish passings and status to MQTT")
    _add_capture_args(r)
    _add_mqtt_args(r, "easylap-1")
    r.add_argument("--mqtt-status-every", type=float, default=10.0, help="seconds between retained status updates")
    r.set_defaults(fn=cmd_run)

    a = sub.add_parser("analyze", help="summarize .cap files and check the parser's assumptions")
    a.add_argument("paths", nargs="+", help=".cap files or directories")
    a.add_argument("--json", action="store_true")
    a.set_defaults(fn=cmd_analyze)

    e = sub.add_parser("export", help="write the passings in .cap files as JSON lines (schemas/passing.schema.json)")
    e.add_argument("paths", nargs="+", help=".cap files or directories")
    e.add_argument("-o", "--output", help="output file (default: stdout)")
    e.add_argument("--decoder", default="easylap-1", help="decoder name to put in each record")
    e.set_defaults(fn=cmd_export)

    rp = sub.add_parser("replay", help="publish recorded passings (.cap or exported .jsonl) to MQTT")
    rp.add_argument("paths", nargs="+", help=".cap files, directories of them, or .jsonl files from `export`")
    _add_mqtt_args(rp, "easylap-replay")
    rp.add_argument("--speed", type=float, default=1.0, help="1 = original pace, 10 = ten times faster, 0 = no waiting")
    rp.add_argument("--max-gap", type=float, default=5.0,
                    help="cap any wait between passings at this many seconds (0 = no cap)")
    rp.add_argument("--dry-run", action="store_true", help="parse and pace, but do not connect to a broker")
    rp.add_argument("--quiet", action="store_true", help="do not log each passing")
    rp.set_defaults(fn=cmd_replay)

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
