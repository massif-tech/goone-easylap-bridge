"""Long-running raw capture of an EZL02.

Writes JSON-lines `.cap` files (one record per line, flushed as it happens):

    {"k":"hdr","v":1,"run":"ab12cd34","epoch0":1765360000.123,"ts":"...","device":"...","baud":38400,"file":1,...}
    {"k":"rx","t":12.345678,"hex":"0d..."}        bytes received, t = seconds since capture start
    {"k":"tx","t":6.0,"hex":"03b901"}             bytes we sent to the device
    {"k":"ev","t":6.0,"msg":"open","device":"..."} lifecycle events: open, error, silence, stop, ...

Raw bytes are the ground truth: any parsing hypothesis can be re-tested later against them
with `goone-easylap analyze`.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .frames import START_COMMAND, Ack, FrameReader, Noise, Passing, decode_frame
from .transport import Transport, TransportError

EXIT_OK = 0
EXIT_DISK_LOW = 3

START_AFTER_SILENCE_S = 6.0  # auto mode: send the start command if no frame arrives this soon
START_RETRY_S = 0.5
SILENCE_EVENT_S = 60.0


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class CaptureWriter:
    def __init__(self, outdir: Path, *, rotate_bytes: int, device: str, baud: int,
                 clock: Callable[[], float], wall: Callable[[], float]) -> None:
        self.outdir = outdir
        self.rotate_bytes = rotate_bytes
        self.device = device
        self.baud = baud
        self._clock = clock
        self._t0 = clock()
        self._epoch0 = wall() - 0.0
        self._wall = wall
        self.run = secrets.token_hex(4)
        self.index = 0
        self._fh = None
        self._size = 0
        self._last_sync = clock()
        self.path: Path | None = None
        outdir.mkdir(parents=True, exist_ok=True)
        self._start = datetime.fromtimestamp(self._epoch0, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self._open_new()

    def _open_new(self) -> None:
        if self._fh:
            self._fh.close()
        self.index += 1
        self.path = self.outdir / f"capture-{self._start}-{self.index:04d}.cap"
        self._fh = open(self.path, "a", encoding="utf-8")
        self._size = 0
        self._emit({
            "k": "hdr", "v": 1, "run": self.run, "epoch0": round(self._epoch0, 6), "ts": _iso(self._epoch0),
            "device": self.device, "baud": self.baud, "file": self.index, "tool": __version__,
            "host": socket.gethostname(),
        }, rotate=False)

    def _emit(self, record: dict, rotate: bool = True) -> None:
        line = json.dumps(record, separators=(",", ":")) + "\n"
        self._fh.write(line)
        self._fh.flush()
        self._size += len(line)
        if rotate and self._size >= self.rotate_bytes:
            self._open_new()

    def _t(self) -> float:
        return round(self._clock() - self._t0, 6)

    def rx(self, data: bytes) -> None:
        self._emit({"k": "rx", "t": self._t(), "hex": data.hex()})

    def tx(self, data: bytes) -> None:
        self._emit({"k": "tx", "t": self._t(), "hex": data.hex()})

    def event(self, msg: str, **extra) -> None:
        self._emit({"k": "ev", "t": self._t(), "msg": msg, "ts": _iso(self._wall()), **extra})

    def set_device(self, device: str) -> None:
        self.device = device

    def maybe_sync(self, every: float = 5.0) -> None:
        if self._clock() - self._last_sync >= every:
            os.fsync(self._fh.fileno())
            self._last_sync = self._clock()

    def close(self) -> None:
        if self._fh:
            self._fh.flush()
            os.fsync(self._fh.fileno())
            self._fh.close()
            self._fh = None


@dataclass
class CaptureStats:
    rx_bytes: int = 0
    frames: int = 0
    bad_crc: int = 0
    noise_bytes: int = 0
    passings: int = 0
    heartbeats: int = 0
    acks: int = 0
    reconnects: int = 0
    last_passing: str = "-"


def run_capture(
    make_transport: Callable[[], Transport],
    outdir: Path,
    *,
    start_mode: str = "auto",  # auto | never | always
    baud: int = 38400,
    rotate_bytes: int = 64 << 20,
    min_free_bytes: int = 200 << 20,
    stop: threading.Event | None = None,
    clock: Callable[[], float] = time.monotonic,
    wall: Callable[[], float] = time.time,
    wait: Callable[[float], None] | None = None,
    log: Callable[[str], None] = print,
    status_every: float = 60.0,
    verbose: bool = True,
    retry_max: float = 10.0,
    sink=None,
) -> int:
    """Record the device to `outdir`. An optional `sink` (frame / device / tick methods) sees every
    decoded frame as it arrives; its failures are logged once and never stop the capture."""
    failed: set[str] = set()

    def call(name: str, *args) -> None:
        if sink is None:
            return
        try:
            getattr(sink, name)(*args)
        except Exception as exc:  # a broken sink must not cost us raw data
            if name not in failed:
                failed.add(name)
                log(f"sink.{name} failed: {exc!r} (further failures of this hook are not logged)")

    stop = stop or threading.Event()
    wait = wait or (lambda s: stop.wait(s))
    writer = CaptureWriter(outdir, rotate_bytes=rotate_bytes, device="", baud=baud, clock=clock, wall=wall)
    stats = CaptureStats()
    log(f"capturing to {outdir} (run {writer.run}); Ctrl-C to stop")
    delay = 1.0
    last_status = last_space = clock()
    code = EXIT_OK
    try:
        while not stop.is_set():
            transport: Transport | None = None
            try:
                transport = make_transport()
                transport.open()
                writer.set_device(transport.name)
                writer.event("open", device=transport.name)
                log(f"opened {transport.name}")
                call("device", True)
                delay = 1.0
                reader = FrameReader()
                opened = last_rx = last_silence_event = clock()
                starts_sent = 0
                got_frame = False
                max_starts = 1 if start_mode == "always" else 3
                first_delay = 0.0 if start_mode == "always" else START_AFTER_SILENCE_S
                while not stop.is_set():
                    data = transport.read(0.05)
                    now = clock()
                    call("tick", now)
                    if data:
                        last_rx = last_silence_event = now
                        stats.rx_bytes += len(data)
                        writer.rx(data)
                        for item in reader.push(data):
                            if isinstance(item, Noise):
                                stats.noise_bytes += len(item.data)
                            else:
                                stats.frames += 1
                                stats.bad_crc += 0 if item.crc_ok else 1
                                decoded = decode_frame(item.raw)
                                call("frame", item, decoded, wall())
                                got_frame = got_frame or not isinstance(decoded, Ack)
                                if isinstance(decoded, Passing):
                                    stats.passings += 1
                                    stats.last_passing = f"{decoded.transponder}@{decoded.decoder_ms}ms"
                                    if verbose:
                                        log(f"passing {decoded.transponder} decoder_ms={decoded.decoder_ms} "
                                            f"hits={decoded.hits} strength={decoded.strength}"
                                            + ("" if item.crc_ok else "  [CRC MISMATCH]"))
                                elif isinstance(decoded, Ack):
                                    stats.acks += 1
                                    if verbose:
                                        log(f"start command acknowledged (status {decoded.status})")
                                else:
                                    stats.heartbeats += 1
                    if (start_mode != "never" and starts_sent < max_starts and not (start_mode == "auto" and got_frame)
                            and now - opened >= first_delay + START_RETRY_S * starts_sent):
                        transport.write(START_COMMAND)
                        writer.tx(START_COMMAND)
                        starts_sent += 1
                        log("sent start command (no frames yet)" if start_mode == "auto" else "sent start command")
                    if now - max(last_rx, last_silence_event) >= SILENCE_EVENT_S:
                        writer.event("silence", seconds=round(now - last_rx, 1))
                        log(f"no data for {now - last_rx:.0f} s")
                        last_silence_event = now
                    writer.maybe_sync()
                    if now - last_status >= status_every:
                        last_status = now
                        log(f"rx={stats.rx_bytes}B frames={stats.frames} passings={stats.passings} "
                            f"heartbeats={stats.heartbeats} bad_crc={stats.bad_crc} noise={stats.noise_bytes}B "
                            f"reconnects={stats.reconnects} last={stats.last_passing}")
                    if now - last_space >= 30.0:
                        last_space = now
                        free = shutil.disk_usage(outdir).free
                        if free < min_free_bytes:
                            writer.event("disk-low", free_mb=free >> 20)
                            log(f"stopping: only {free >> 20} MB free")
                            code = EXIT_DISK_LOW
                            stop.set()
            except (TransportError, OSError) as exc:
                stats.reconnects += 1
                call("device", False)
                writer.event("error", error=str(exc))
                log(f"device error: {exc}; retrying in {delay:.0f} s")
                wait(delay)
                delay = min(delay * 2, retry_max)
            finally:
                if transport is not None:
                    transport.close()
        writer.event("stop")
    finally:
        writer.close()
    log(f"stopped. rx={stats.rx_bytes}B frames={stats.frames} passings={stats.passings} "
        f"bad_crc={stats.bad_crc} reconnects={stats.reconnects}")
    return code
