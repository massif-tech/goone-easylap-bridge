import json

from goone_easylap.export import export_passings
from goone_easylap.frames import encode_heartbeat, encode_passing


def write_cap(path, rx, run="r1", epoch0=1_765_360_000.0):
    lines = [{"k": "hdr", "v": 1, "run": run, "epoch0": epoch0}, {"k": "ev", "t": 0.0, "msg": "open"}]
    lines += [{"k": "rx", "t": t, "hex": data.hex()} for t, data in rx]
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n")


def test_export_keeps_every_passing_in_order(tmp_path):
    cap = tmp_path / "a.cap"
    write_cap(cap, [(1.0, encode_heartbeat(1000)),
                    (1.5, encode_passing(0x962E, 1500, hits=44, strength=250)),
                    (3.5, encode_passing(0x962E, 3500, hits=89, strength=247)),  # a repeat: still exported
                    (4.0, encode_passing(0x99C9, 4000, hits=84, strength=248))])
    out = list(export_passings([cap]))
    assert [(r["transponder"], r["decoder_ms"]) for r in out] == [("962E", 1500), ("962E", 3500), ("99C9", 4000)]
    first = out[0]
    assert first == {"v": 1, "type": "passing", "decoder": "easylap-1", "boot": "r1-0", "transponder": "962E",
                     "decoder_ms": 1500, "host_ts": "2025-12-10T09:46:41.500Z",
                     "signal": {"hits": 44, "strength": 250}}


def test_export_handles_frames_split_across_chunks(tmp_path):
    frame = encode_passing(0xAB, 2000, hits=5, strength=9)
    cap = tmp_path / "a.cap"
    write_cap(cap, [(1.0, frame[:4]), (1.002, frame[4:9]), (1.004, frame[9:])])
    assert [r["transponder"] for r in export_passings([cap])] == ["AB"]


def test_export_skips_bad_crc_and_counts_it(tmp_path):
    bad = bytearray(encode_passing(0xAB, 2000))
    bad[1] ^= 0xFF
    cap = tmp_path / "a.cap"
    write_cap(cap, [(1.0, bytes(bad)), (2.0, encode_passing(0xCD, 3000))])
    stats = {}
    assert [r["transponder"] for r in export_passings([cap], stats=stats)] == ["CD"]
    assert stats == {"passings": 1, "bad_crc": 1}


def test_boot_changes_when_the_decoder_clock_resets(tmp_path):
    cap = tmp_path / "a.cap"
    write_cap(cap, [(1.0, encode_heartbeat(500_000)), (2.0, encode_passing(0x1, 500_500)),
                    (3.0, encode_heartbeat(2_000)), (4.0, encode_passing(0x1, 2_500))])
    assert [r["boot"] for r in export_passings([cap])] == ["r1-0", "r1-1"]
