"""The live side: turns decoded frames into MQTT messages.

`MqttSink` plugs into the capture loop (see `run_capture(sink=...)`), so the reconnect logic,
start command and raw recording are the same code that was validated on the real unit.

What it publishes (topic prefix goone/v1/, QoS 1):

- decoders/<id>/passings: every passing with a valid checksum, in arrival order. No debouncing,
  merging or lap logic: the race server decides what counts as a lap.
- decoders/<id>/status (retained): online/offline, device connected or not, current boot id,
  counters and the last heartbeat. Republished every `status_every` s and on every change.
"""

from __future__ import annotations

import json
import secrets
import time
from collections.abc import Callable

from .export import BOOT_RESET_MS
from .frames import Ack, Heartbeat, Passing, RawFrame
from .mqtt import Client, passings_topic, status_payload, status_topic
from .records import iso, passing_record


class MqttSink:
    def __init__(self, client: Client, decoder: str, *, status_every: float = 10.0,
                 clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time,
                 log: Callable[[str], None] = print) -> None:
        self.client = client
        self.decoder = decoder
        self.status_every = status_every
        self._clock = clock
        self._wall = wall
        self._log = log
        self.boot = secrets.token_hex(4)
        self.device_connected = False
        self.passings = 0
        self.bad_crc = 0
        self.device_reconnects = 0
        self._opened_before = False
        self.last_heartbeat_ms: int | None = None
        self.last_heartbeat_ts: str | None = None
        self._max_ms = 0
        self._last_status = float("-inf")

    # -- hooks called by run_capture ------------------------------------------------------
    def frame(self, item: RawFrame, decoded, host_epoch: float) -> None:
        if isinstance(decoded, Ack):
            return
        if not item.crc_ok:  # never published, and a corrupt time must not move the clock check
            self.bad_crc += 1
            return
        boot_changed = self._note_clock(decoded.decoder_ms)
        if isinstance(decoded, Heartbeat):
            self.last_heartbeat_ms = decoded.decoder_ms
            self.last_heartbeat_ts = iso(host_epoch)
        elif isinstance(decoded, Passing):
            rec = passing_record(self.decoder, self.boot, decoded, host_epoch)
            self.client.publish(passings_topic(self.decoder), json.dumps(rec, separators=(",", ":")), 1, False)
            self.passings += 1
        if boot_changed:
            self.publish_status()

    def device(self, connected: bool) -> None:
        if connected == self.device_connected and self._opened_before:
            return
        if connected and self._opened_before:
            self.device_reconnects += 1
        self._opened_before = self._opened_before or connected
        self.device_connected = connected
        self.publish_status()

    def tick(self, now: float) -> None:
        if now - self._last_status >= self.status_every:
            self.publish_status()

    # -- status ---------------------------------------------------------------------------
    def publish_status(self, state: str = "online") -> None:
        self._last_status = self._clock()
        self.client.publish(status_topic(self.decoder), status_payload(
            self.decoder, state, self._wall(), device="connected" if self.device_connected else "disconnected",
            boot=self.boot, passings=self.passings, bad_crc=self.bad_crc, device_reconnects=self.device_reconnects,
            dropped=getattr(self.client, "dropped", 0),
            last_heartbeat_ms=self.last_heartbeat_ms, last_heartbeat_ts=self.last_heartbeat_ts), 1, True)

    def broker_connected(self) -> None:
        """The MQTT connection came (back) up: the broker may have published our last will."""
        self.publish_status()

    def close(self) -> None:
        self.device_connected = False
        self.publish_status("offline")
        self.client.close()

    # -- internals ------------------------------------------------------------------------
    def _note_clock(self, ms: int) -> bool:
        """New boot id when the decoder clock jumps back by more than BOOT_RESET_MS (power cycle)."""
        changed = ms + BOOT_RESET_MS < self._max_ms
        if changed:
            self.boot = secrets.token_hex(4)
            self._max_ms = 0
            self._log(f"decoder clock went backwards ({ms} ms): new boot id {self.boot}")
        self._max_ms = max(self._max_ms, ms)
        return changed
