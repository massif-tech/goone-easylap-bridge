"""MQTT topics, payload helpers and the paho-backed client.

The rest of the bridge only needs the tiny `Client` interface (publish + close), so tests and
`replay --dry-run` can swap in a fake. paho is imported lazily: it is an optional dependency
(`pip install '.[mqtt]'`).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Protocol

from .records import iso

TOPIC_PREFIX = "goone/v1"


def passings_topic(decoder: str) -> str:
    return f"{TOPIC_PREFIX}/decoders/{decoder}/passings"


def status_topic(decoder: str) -> str:
    return f"{TOPIC_PREFIX}/decoders/{decoder}/status"


def status_payload(decoder: str, state: str, now: float, **fields) -> str:
    """Retained status record. `state` is online or offline (the broker's last will uses offline)."""
    body = {"v": 1, "type": "status", "decoder": decoder, "state": state, "ts": iso(now), **fields}
    return json.dumps(body, separators=(",", ":"))


class Client(Protocol):
    def publish(self, topic: str, payload: str, qos: int = 1, retain: bool = False) -> None: ...

    def close(self) -> None: ...


class PahoClient:
    """paho-mqtt (>= 2.0) client with a retained last will and automatic reconnects.

    Publishing never blocks the capture loop. While the broker is unreachable QoS 1 passings wait
    in paho's in-memory queue and go out once it is back. Each queued message costs about 2 KB of
    RAM (measured on a Pi: 180 B of payload plus paho's bookkeeping), so the queue is capped
    (`max_queued`, default 5000, about 10 MB); beyond that new messages are dropped and counted in
    `dropped`. Nothing is lost for good: the raw .cap files hold every frame and `replay` can
    resend them. Retained status messages are not queued while offline: they would only be stale
    copies, and the sink republishes the current status as soon as the broker is back.
    """

    DEFAULT_MAX_QUEUED = 5000

    def __init__(self, host: str, port: int = 1883, *, decoder: str, username: str | None = None,
                 password: str | None = None, tls: bool = False, keepalive: int = 30,
                 log: Callable[[str], None] = print, clock: Callable[[], float] | None = None,
                 max_queued: int = DEFAULT_MAX_QUEUED) -> None:
        try:
            import paho.mqtt.client as mqtt  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError("paho-mqtt is not installed: pip install 'goone-easylap-bridge[mqtt]'") from exc
        import time

        self._mqtt = mqtt
        self._log = log
        self._time = clock or time.time
        self._warned_full = False
        self.dropped = 0  # messages refused because the offline queue was full
        self.on_connected: Callable[[], None] | None = None  # called after every (re)connect
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"goone-easylap-{decoder}")
        if username:
            c.username_pw_set(username, password)
        if tls:
            c.tls_set()
        c.will_set(status_topic(decoder), status_payload(decoder, "offline", self._time()), qos=1, retain=True)
        c.reconnect_delay_set(min_delay=1, max_delay=30)
        c.max_queued_messages_set(max_queued)
        c.on_connect = self._on_connect
        c.on_disconnect = self._on_disconnect
        self._c = c
        self.target = f"{host}:{port}"
        self.max_queued = max_queued
        c.connect_async(host, port, keepalive)
        c.loop_start()

    def _on_connect(self, client, userdata, flags, reason_code, properties=None) -> None:
        if reason_code == 0:
            self._log(f"mqtt: connected to {self.target}")
            self._warned_full = False
            if self.on_connected:
                self.on_connected()
        else:
            self._log(f"mqtt: connection to {self.target} refused: {reason_code}")

    def _on_disconnect(self, client, userdata, flags, reason_code, properties=None) -> None:
        if reason_code != 0:  # 0 is our own clean disconnect at shutdown
            self._log(f"mqtt: lost connection to {self.target} ({reason_code}); reconnecting")

    def publish(self, topic: str, payload: str, qos: int = 1, retain: bool = False) -> None:
        if retain and not self._c.is_connected():
            return  # stale by the time it could be sent; republished on reconnect
        info = self._c.publish(topic, payload, qos=qos, retain=retain)
        if info.rc == self._mqtt.MQTT_ERR_QUEUE_SIZE:
            self.dropped += 1
            if not self._warned_full:
                self._warned_full = True
                self._log(f"mqtt: offline queue full ({self.max_queued} messages); dropping new ones "
                          f"(the raw capture still has them)")

    def close(self, timeout: float = 5.0) -> None:
        """Flush what is queued (up to `timeout` s), then disconnect cleanly."""
        import time

        end = time.monotonic() + timeout
        while time.monotonic() < end and self._c.is_connected() and self._pending():
            time.sleep(0.05)
        self._c.disconnect()
        self._c.loop_stop()

    def _pending(self) -> bool:
        return bool(getattr(self._c, "_out_messages", None)) or bool(getattr(self._c, "_out_packet", None))


class FakeClient:
    """Records publishes in memory. For tests and dry runs."""

    def __init__(self) -> None:
        self.messages: list[tuple[str, str, int, bool]] = []
        self.closed = False
        self.dropped = 0

    def publish(self, topic: str, payload: str, qos: int = 1, retain: bool = False) -> None:
        self.messages.append((topic, payload, qos, retain))

    def close(self) -> None:
        self.closed = True

    def on(self, topic_suffix: str) -> list[dict]:
        return [json.loads(p) for t, p, _, _ in self.messages if t.endswith(topic_suffix)]
