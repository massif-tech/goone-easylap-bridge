"""Turn `.cap` captures into passing records shaped like schemas/passing.schema.json.

Every passing with a valid checksum is exported, unfiltered and in arrival order; the race
server decides which passings count as laps. Frames that fail the checksum are skipped and
counted. `boot` changes whenever the decoder clock goes backwards by more than
BOOT_RESET_MS (the decoder was power-cycled); a USB reconnect alone does not reset it.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import datetime, timezone
from pathlib import Path

from .analyze import iter_records
from .frames import Ack, FrameReader, Noise, Passing, decode_frame

BOOT_RESET_MS = 60_000


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def export_passings(paths: Iterable[str | Path], decoder: str = "easylap-1", stats: dict | None = None) -> Iterator[dict]:
    stats = stats if stats is not None else {}
    stats.update(passings=0, bad_crc=0)
    epochs: dict[str, float] = {}
    run = None
    reader = FrameReader()
    boots = 0
    max_ms = 0
    for rec in iter_records(paths):
        k = rec.get("k")
        if k == "hdr":
            run = rec["run"]
            epochs[run] = rec["epoch0"]
        elif run is None:
            continue
        elif k == "ev" and rec.get("msg") in ("open", "error"):
            reader = FrameReader()  # a half-received frame never continues across a reconnect
        elif k == "rx":
            for item in reader.push(bytes.fromhex(rec["hex"])):
                if isinstance(item, Noise):
                    continue
                d = decode_frame(item.raw)
                if isinstance(d, Ack):
                    continue
                if d.decoder_ms + BOOT_RESET_MS < max_ms:
                    boots += 1
                    max_ms = 0
                max_ms = max(max_ms, d.decoder_ms)
                if not isinstance(d, Passing):
                    continue
                if not item.crc_ok:
                    stats["bad_crc"] += 1
                    continue
                stats["passings"] += 1
                yield {
                    "v": 1,
                    "type": "passing",
                    "decoder": decoder,
                    "boot": f"{run}-{boots}",
                    "transponder": d.transponder,
                    "decoder_ms": d.decoder_ms,
                    "host_ts": _iso(epochs[run] + rec["t"]),
                    "signal": {"hits": d.hits, "strength": d.strength},
                }
