"""Analyze `.cap` captures: confirm or correct what the parser assumes about the EZL02.

Reports frame counts, whether our CRC guess holds (and, if not, which checksum fits the
captured frames), transponder id width, the decoder clock rate against host time,
heartbeat spacing, and per-transponder passing statistics.
"""

from __future__ import annotations

import json
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from pathlib import Path

from .frames import ID_BYTES, Ack, FrameReader, Noise, decode_frame, Passing

MAX_SAMPLES_PER_TYPE = 200
# The EZL02 repeats a passing every 1.2-3 s while a transponder lingers in its field and never
# reported two closer than 1.2 s, so a parked car shows up as many intervals under a few seconds.
REPEAT_WINDOW_MS = 5000
# Host timestamps jitter by ~50 ms, so a clock-rate estimate needs minutes of data (it read 1.00016
# over 2 min and 0.99997 over 10 h on a real unit).
MIN_CLOCK_SPAN_S = 300
MIN_FRAMES_FOR_CHECKSUM = 8


def iter_records(paths: Iterable[str | Path]) -> Iterator[dict]:
    files: list[Path] = []
    for p in map(Path, paths):
        files += sorted(p.glob("*.cap")) if p.is_dir() else [p]
    for f in files:
        with open(f, encoding="utf-8") as fh:
            for line in fh:
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue  # a truncated last line after a power cut


# ---------------------------------------------------------------- checksum search

def _table(poly: int, reflect: bool) -> list[int]:
    if reflect:
        rpoly = int(f"{poly:08b}"[::-1], 2)
        tbl = []
        for b in range(256):
            c = b
            for _ in range(8):
                c = (c >> 1) ^ rpoly if c & 1 else c >> 1
            tbl.append(c)
        return tbl
    tbl = []
    for b in range(256):
        c = b
        for _ in range(8):
            c = ((c << 1) ^ poly) & 0xFF if c & 0x80 else (c << 1) & 0xFF
        tbl.append(c)
    return tbl


def _zeroed(f: bytes) -> bytes:
    """The frame with its checksum byte read as 0: the form crc8() in frames.py works on.

    Variants such as "checksum byte left out" or "payload only" differ from this only by
    constant leading bytes, which init/final-xor absorb, so one form covers them all.
    """
    return f[:1] + b"\x00" + f[2:]


def search_checksums(frames: list[bytes]) -> list[str]:
    """Find simple 8-bit checksums (CRC-8 of any polynomial, sum, xor) that fit every given frame.

    For a fixed frame length, a CRC's init and final xor only add one constant, so we look
    for polynomials where (CRC with init 0) xor (checksum byte) is the same for all frames.
    Each hit is reported as ready-to-use parameters for crc8() in frames.py.
    """
    found: list[str] = []
    by_len: dict[int, list[bytes]] = defaultdict(list)
    for f in frames:
        by_len[len(f)].append(f)
    for length, group in sorted(by_len.items()):
        group = group[:MAX_SAMPLES_PER_TYPE]
        msgs = [_zeroed(f) for f in group]
        if len(group) < MIN_FRAMES_FOR_CHECKSUM or len(set(msgs)) < MIN_FRAMES_FOR_CHECKSUM:
            continue
        cks = [f[1] for f in group]
        for poly in range(1, 256):
            for reflect in (False, True):
                tbl = _table(poly, reflect)
                consts = set()
                for m, ck in zip(msgs, cks):
                    c = 0
                    if reflect:
                        for b in m:
                            c = tbl[(c ^ b) & 0xFF] ^ (c >> 8)
                    else:
                        for b in m:
                            c = tbl[c ^ b]
                    consts.add(c ^ ck)
                    if len(consts) > 1:
                        break
                if len(consts) == 1:
                    k = consts.pop()
                    # init i with xorout 0: need F(i) = k, where F runs `length` zero bytes through the CRC
                    init = next((i for i in range(256) if _run_zeros(tbl, i, length) == k), None)
                    forms = f"init 0x00 xorout 0x{k:02X}" + (f", or init 0x{init:02X} xorout 0x00" if init is not None else "")
                    found.append(f"{length}-byte frames: CRC-8 poly 0x{poly:02X}{' reflected' if reflect else ''}, "
                                 f"over the whole frame with the checksum byte as 0: {forms}")
        sums = {(sum(m) - ck) & 0xFF for m, ck in zip(msgs, cks)}
        if len(sums) == 1:
            found.append(f"{length}-byte frames: sum mod 256 of the whole frame (checksum byte as 0), offset 0x{sums.pop():02X}")
    return found


def _run_zeros(tbl: list[int], init: int, n: int) -> int:
    c = init
    for _ in range(n):
        c = tbl[c]
    return c


# ---------------------------------------------------------------------- analysis

def analyze(paths: Iterable[str | Path]) -> dict:
    reader = FrameReader()
    runs: dict[str, float] = {}
    run = None
    host_first = host_last = None
    rx_bytes = tx_bytes = noise_bytes = 0
    events: list[dict] = []
    reconnects = 0
    kinds: Counter = Counter()
    crc_ok: Counter = Counter()
    samples: dict[int, list[bytes]] = defaultdict(list)
    noise_samples: list[str] = []
    payload_vals: dict[int, set] = defaultdict(set)
    tail_vals: dict[int, set] = defaultdict(set)
    tx_log: list[str] = []
    hb_times: list[float] = []
    ack_status: Counter = Counter()
    # clock segments: (host_first, ms_first, host_last, ms_last, count)
    seg: list | None = None
    segments: list[list] = []
    tp: dict[str, dict] = {}
    resets = 0

    def close_seg():
        nonlocal seg
        if seg:
            segments.append(seg)
        seg = None

    for rec in iter_records(paths):
        k = rec.get("k")
        if k == "hdr":
            run = rec["run"]
            runs[run] = rec["epoch0"]
            continue
        if run is None:
            continue
        host = runs[run] + rec.get("t", 0.0)
        host_first = host if host_first is None else host_first
        host_last = host
        if k == "ev":
            if len(events) < 50:
                events.append({k2: v for k2, v in rec.items() if k2 != "k"})
            if rec.get("msg") in ("open", "error"):
                reader = FrameReader()
                close_seg()
            reconnects += rec.get("msg") == "error"
        elif k == "tx":
            tx_bytes += len(rec["hex"]) // 2
            if len(tx_log) < 20:
                tx_log.append(f"t={rec['t']:.3f}s {rec['hex']}")
        elif k == "rx":
            data = bytes.fromhex(rec["hex"])
            rx_bytes += len(data)
            for item in reader.push(data):
                if isinstance(item, Noise):
                    noise_bytes += len(item.data)
                    if len(noise_samples) < 10:
                        noise_samples.append(item.data[:32].hex())
                    continue
                raw = item.raw
                kinds[item.kind] += 1
                crc_ok[(item.kind, item.crc_ok)] += 1
                if len(samples[raw[2]]) < MAX_SAMPLES_PER_TYPE:
                    samples[raw[2]].append(raw)
                d = decode_frame(raw)
                if isinstance(d, Ack):
                    ack_status[d.status] += 1
                    continue
                ms = d.decoder_ms
                if seg and ms < seg[3]:
                    resets += 1
                    close_seg()
                seg = [host, ms, host, ms, 1] if seg is None else [seg[0], seg[1], host, ms, seg[4] + 1]
                if item.kind == "heartbeat":
                    if len(hb_times) < 200_000:
                        hb_times.append(host)
                    for i in range(7, 11):
                        tail_vals[i].add(raw[i])
                else:
                    for i in range(3, 13):
                        if len(payload_vals[i]) < 300:
                            payload_vals[i].add(raw[i])
                    assert isinstance(d, Passing)
                    s = tp.setdefault(d.transponder, {"count": 0, "last_ms": None, "intervals": [], "bursts": 0,
                                                      "hits": None, "strength": None})
                    s["count"] += 1
                    if s["last_ms"] is not None and d.decoder_ms >= s["last_ms"]:
                        iv = d.decoder_ms - s["last_ms"]
                        if len(s["intervals"]) < 50_000:
                            s["intervals"].append(iv)
                        s["bursts"] += iv < REPEAT_WINDOW_MS
                    s["last_ms"] = d.decoder_ms
                    for key, v in (("hits", d.hits), ("strength", d.strength)):
                        lo, hi = s[key] or (v, v)
                        s[key] = (min(lo, v), max(hi, v))
    close_seg()

    # id width: do the two high bytes of the id field ever vary?
    if not payload_vals:
        id_width = "unknown: no passings in capture"
    elif len(payload_vals[5] | payload_vals[6]) <= 1 and 0 in (payload_vals[5] | payload_vals[6]):
        id_width = ("inconclusive: the frame has a 4-byte id field and bytes 5-6 were 0 for all %d transponder(s) seen; "
                    "keep ID_BYTES = %d; more distinct transponders are needed to tell whether the upper bytes are ever used"
                    % (len(tp), ID_BYTES))
    else:
        id_width = "4 bytes consistent with the data (ID_BYTES = %d currently)" % ID_BYTES

    best = max(segments, key=lambda s: s[2] - s[0], default=None)
    clock = None
    if best and best[2] - best[0] >= MIN_CLOCK_SPAN_S and best[3] > best[1]:
        ratio = (best[3] - best[1]) / 1000 / (best[2] - best[0])
        clock = {"ratio": round(ratio, 5), "span_s": round(best[2] - best[0], 1),
                 "note": "decoder ms per host ms; 1.000 confirms the clock is in milliseconds"}
    hb_int = [b - a for a, b in zip(hb_times, hb_times[1:]) if b - a < 60]

    transponders = {}
    for ident, s in sorted(tp.items(), key=lambda kv: -kv[1]["count"])[:30]:
        iv = s["intervals"]
        transponders[ident] = {
            "passings": s["count"],
            "min_interval_ms": min(iv) if iv else None,
            "median_interval_ms": int(statistics.median(iv)) if iv else None,
            "intervals_under_5s": s["bursts"],
            "hits_min_max": list(s["hits"]),
            "strength_min_max": list(s["strength"]),
        }

    bad = {kind: crc_ok[(kind, False)] for kind in kinds}
    return {
        "capture_span_s": round(host_last - host_first, 1) if host_first is not None else 0,
        "rx_bytes": rx_bytes,
        "tx_bytes": tx_bytes,
        "tx_samples": tx_log,
        "reconnects": reconnects,
        "events": events,
        "frames": dict(kinds),
        "ack_status_counts": dict(ack_status),
        "crc_mismatches_with_current_guess": bad,
        "noise_bytes": noise_bytes,
        "noise_samples_hex": noise_samples,
        "checksum_candidates": search_checksums([f for fs in samples.values() for f in fs]),
        "id_width": id_width,
        "passing_byte_variation_distinct_values": {i: len(v) for i, v in sorted(payload_vals.items())},
        "heartbeat_tail_distinct_values": {i: sorted(v)[:8] for i, v in sorted(tail_vals.items())},
        "clock": clock,
        "decoder_clock_resets": resets,
        "heartbeat_interval_s": {"min": round(min(hb_int), 3), "median": round(statistics.median(hb_int), 3),
                                 "max": round(max(hb_int), 3)} if hb_int else None,
        "transponders": transponders,
    }


def render(r: dict) -> str:
    out = [f"capture span {r['capture_span_s']} s, rx {r['rx_bytes']} B, tx {r['tx_bytes']} B, "
           f"{r['reconnects']} reconnect(s)"]
    out.append(f"frames: {r['frames'] or 'none'}   noise bytes: {r['noise_bytes']}")
    if r["ack_status_counts"]:
        out.append(f"start-command acks (status: count): {r['ack_status_counts']}")
    if r["tx_samples"]:
        out.append("we sent: " + "; ".join(r["tx_samples"][:5]))
    bad = r["crc_mismatches_with_current_guess"]
    total = sum(r["frames"].values())
    out.append(f"current CRC guess: {sum(bad.values())} mismatch(es) in {total} frame(s) {bad}")
    out.append("checksum candidates that fit ALL sampled frames:")
    out += [f"  - {c}" for c in r["checksum_candidates"]] or ["  (none found; need more frames or a different scheme)"]
    out.append(f"id width: {r['id_width']}")
    c = r["clock"]
    out.append(f"decoder clock vs host: {c['ratio']} over {c['span_s']} s ({c['note']})" if c
               else f"decoder clock vs host: not enough data (need >= {MIN_CLOCK_SPAN_S} s of frames)")
    out.append(f"decoder clock resets: {r['decoder_clock_resets']}; heartbeat interval: {r['heartbeat_interval_s']}")
    out.append(f"heartbeat tail bytes (index: values): {r['heartbeat_tail_distinct_values']}")
    out.append("transponders (top by passings):")
    for ident, s in r["transponders"].items():
        out.append(f"  {ident}: {s['passings']} passings, min/median interval {s['min_interval_ms']}/"
                   f"{s['median_interval_ms']} ms, {s['intervals_under_5s']} under 5 s, hits {s['hits_min_max']}, "
                   f"strength {s['strength_min_max']}")
    if not r["transponders"]:
        out.append("  none")
    if r["events"]:
        out.append("first events: " + "; ".join(f"{e.get('msg')}" + (f"({e.get('error')})" if e.get('error') else "")
                                                for e in r["events"][:8]))
    return "\n".join(out)
