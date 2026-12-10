"""Byte transports: the real EZL02 (CP2110 over USB HID, or a plain serial port), a
simulator for dry runs, and a scripted one for tests.

Only SerialTransport needs the optional `usb` extra (pyserial, hidapi); everything else
works with the standard library.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable

from .frames import encode_heartbeat, encode_passing

CP2110_VID, CP2110_PID = 0x10C4, 0x86B9

UDEV_HINT = (
    "Permission problem? Install deploy/99-easylap.rules in /etc/udev/rules.d/, run "
    "'sudo udevadm control --reload && sudo udevadm trigger', and replug the unit."
)


class TransportError(Exception):
    """The device could not be opened, or it went away."""


class Transport:
    name = "transport"

    def open(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def read(self, timeout: float) -> bytes:  # pragma: no cover - interface
        raise NotImplementedError

    def write(self, data: bytes) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def close(self) -> None:
        pass


def find_cp2110() -> list[dict]:
    """HID devices with the CP2110 USB id (the EZL02's USB bridge)."""
    try:
        import hid  # type: ignore[import-not-found]
    except ImportError as exc:
        raise TransportError("hidapi is not installed: pip install 'goone-easylap-bridge[usb]'") from exc
    return list(hid.enumerate(CP2110_VID, CP2110_PID))


def cp2110_url(path: bytes | str) -> str:
    text = path.decode() if isinstance(path, bytes) else path
    return "cp2110://" + text  # '/dev/hidraw3' -> cp2110:///dev/hidraw3


class SerialTransport(Transport):
    """A serial port or CP2110 URL opened with pyserial, 38400 8N1 by default."""

    def __init__(self, port: str | None = None, baud: int = 38400) -> None:
        self.port = port
        self.baud = baud
        self.name = port or "auto"
        self._serial = None

    def open(self) -> None:
        try:
            import serial  # type: ignore[import-not-found]
        except ImportError as exc:
            raise TransportError("pyserial is not installed: pip install 'goone-easylap-bridge[usb]'") from exc
        url = self.port
        if url is None:
            devices = find_cp2110()
            if not devices:
                raise TransportError(f"no CP2110 device {CP2110_VID:04X}:{CP2110_PID:04X} found")
            url = cp2110_url(devices[0]["path"])
        self.name = url
        try:
            self._serial = serial.serial_for_url(
                url, baudrate=self.baud, bytesize=8, parity="N", stopbits=1, timeout=0.05
            )
        except (serial.SerialException, OSError, ValueError) as exc:
            raise TransportError(f"cannot open {url}: {exc}. {UDEV_HINT}") from exc

    def read(self, timeout: float) -> bytes:
        try:
            # pyserial reconfigures the port on every timeout assignment; on a CP2110 that
            # re-sends the UART config and drops bytes in flight, so only assign on change.
            if self._serial.timeout != timeout:
                self._serial.timeout = timeout
            return bytes(self._serial.read(256))
        except Exception as exc:  # pyserial raises SerialException, OSError, AttributeError on unplug
            raise TransportError(f"read failed: {exc}") from exc

    def write(self, data: bytes) -> None:
        try:
            self._serial.write(data)
        except Exception as exc:
            raise TransportError(f"write failed: {exc}") from exc

    def close(self) -> None:
        try:
            if self._serial is not None:
                self._serial.close()
        except Exception:
            pass
        self._serial = None


class SimTransport(Transport):
    """Generates frames shaped like the real unit's (1 Hz heartbeat, three cars crossing every ~lap_s).

    Like the real receiver, one crossing yields a burst of 2 to 4 passings 1.2 to 2 s apart, with
    fuller `hits` and a saturated `strength` in the middle of the burst and weaker values at its
    ends. Seeded, so runs are repeatable. For dry runs and for developing against `run`.
    """

    name = "simulator"

    def __init__(self, lap_s: float = 11.0, clock: Callable[[], float] = time.monotonic, seed: int = 1) -> None:
        self.lap_s = lap_s
        self._clock = clock
        self._rng = random.Random(seed)
        self._ids = (0x1A2B3C, 0x1A2B3D, 0x1A2B3E)

    def open(self) -> None:
        self._t0 = self._clock()
        self._next_hb = 0.0
        self._next_lap = {i: self.lap_s * (1 + n * 0.3) for n, i in enumerate(self._ids)}
        self._pending: list[tuple[float, int, int, int]] = []  # (due s, id, hits, strength)

    def _schedule_burst(self, ident: int, start: float) -> None:
        n = self._rng.randint(2, 4)
        t = start
        for k in range(n):
            edge = k in (0, n - 1)
            hits = self._rng.randint(30, 60) if edge else self._rng.randint(80, 89)
            strength = self._rng.randint(150, 230) if edge else self._rng.randint(244, 250)
            self._pending.append((t, ident, hits, strength))
            t += self._rng.uniform(1.2, 2.0)

    def read(self, timeout: float) -> bytes:
        now = self._clock() - self._t0
        out = bytearray()
        if now >= self._next_hb:
            out += encode_heartbeat(int(now * 1000))
            self._next_hb += 1.0
        for ident, due in self._next_lap.items():
            if now >= due:
                self._schedule_burst(ident, due)
                self._next_lap[ident] = due + self.lap_s
        due_now = sorted(p for p in self._pending if p[0] <= now)
        self._pending = [p for p in self._pending if p[0] > now]
        for due, ident, hits, strength in due_now:
            out += encode_passing(ident, int(due * 1000), hits=hits, strength=strength)
        if not out:
            time.sleep(min(timeout, 0.05))
        return bytes(out)

    def write(self, data: bytes) -> None:
        pass


class ScriptedTransport(Transport):
    """For tests: yields scripted chunks. An Exception item is raised once; the script ends by calling `on_end`.

    A `bytes` item is returned by one read(); `float` items advance the fake clock via `tick`.
    """

    name = "scripted"

    def __init__(self, script: list, on_end: Callable[[], None] | None = None, tick: Callable[[float], None] | None = None):
        self.script = list(script)
        self.on_end = on_end
        self.tick = tick
        self.written: list[bytes] = []
        self.closed = False

    def open(self) -> None:
        pass

    def read(self, timeout: float) -> bytes:
        if not self.script:
            if self.on_end:
                self.on_end()
            return b""
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, float):
            if self.tick:
                self.tick(item)
            return b""
        return item

    def write(self, data: bytes) -> None:
        self.written.append(data)

    def close(self) -> None:
        self.closed = True
