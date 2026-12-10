"""Builders for the records the bridge publishes (see schemas/)."""

from __future__ import annotations

from datetime import datetime, timezone

from .frames import Passing


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def passing_record(decoder: str, boot: str, p: Passing, host_epoch: float) -> dict:
    """One passing as published to goone/v1/decoders/<id>/passings. Nothing is filtered or merged."""
    return {
        "v": 1,
        "type": "passing",
        "decoder": decoder,
        "boot": boot,
        "transponder": p.transponder,
        "decoder_ms": p.decoder_ms,
        "host_ts": iso(host_epoch),
        "signal": {"hits": p.hits, "strength": p.strength},
    }
