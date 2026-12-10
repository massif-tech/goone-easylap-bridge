"""Play recorded passings back into MQTT, as if a decoder were producing them live.

Input is `.cap` captures (parsed with the same code as `export`) or `.jsonl` files written by
`goone-easylap export`. Records are published in order with their original `decoder_ms`;
only `decoder`, `boot` and `host_ts` are replaced so the stream looks like a fresh live decoder
(a new `boot` id per original boot, host time = now). Wall-clock pacing follows the gaps in
the decoder clock, divided by `speed`; `max_gap` caps long idle gaps so a 10 h capture with
one busy minute does not take 10 h.
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

from .export import export_passings
from .mqtt import Client, passings_topic, status_payload, status_topic
from .records import iso


def load_passings(paths: Iterable[str | Path]) -> Iterator[dict]:
    for p in map(Path, paths):
        if p.is_dir() or p.suffix == ".cap":
            yield from export_passings([p])
        else:
            with open(p, encoding="utf-8") as fh:
                for line in fh:
                    if line.strip():
                        yield json.loads(line)


def replay(records: Iterable[dict], client: Client, *, decoder: str, speed: float = 1.0, max_gap: float = 5.0,
           sleep: Callable[[float], None] | None = None, wall: Callable[[], float] = time.time,
           stop: threading.Event | None = None, log: Callable[[str], None] = print) -> int:
    """Publish `records`; returns how many were sent. speed <= 0 means as fast as possible."""
    stop = stop or threading.Event()
    sleep = sleep or (lambda s: stop.wait(s))
    boots: dict[str, str] = {}
    prev: tuple[str, int] | None = None
    sent = 0
    client.publish(status_topic(decoder), status_payload(decoder, "online", wall(), device="connected",
                                                        source="replay"), 1, True)
    try:
        for rec in records:
            if stop.is_set():
                break
            orig_boot = rec["boot"]
            boot = boots.setdefault(orig_boot, "replay-" + secrets.token_hex(4))
            if speed > 0 and prev is not None and prev[0] == orig_boot and rec["decoder_ms"] > prev[1]:
                gap = (rec["decoder_ms"] - prev[1]) / 1000 / speed
                sleep(min(gap, max_gap) if max_gap > 0 else gap)
                if stop.is_set():
                    break
            prev = (orig_boot, rec["decoder_ms"])
            out = {**rec, "decoder": decoder, "boot": boot, "host_ts": iso(wall())}
            client.publish(passings_topic(decoder), json.dumps(out, separators=(",", ":")), 1, False)
            sent += 1
            log(f"replayed {rec['transponder']} decoder_ms={rec['decoder_ms']}")
    finally:
        client.publish(status_topic(decoder), status_payload(decoder, "offline", wall(), device="disconnected",
                                                            source="replay", passings=sent), 1, True)
    return sent
