import json
import threading

from goone_easylap.analyze import analyze, render
from goone_easylap.capture import run_capture
from goone_easylap.frames import START_COMMAND, encode_heartbeat, encode_passing
from goone_easylap.transport import ScriptedTransport, TransportError


class Fake:
    """A fake clock so tests never wait for real time."""

    def __init__(self):
        self.t = 1000.0
        self.stop = threading.Event()

    def now(self):
        return self.t

    def advance(self, dt):
        self.t += dt

    def wait(self, dt):
        self.t += dt


def run(tmp_path, scripts, **kw):
    fake = Fake()
    transports = [ScriptedTransport(s, tick=fake.advance) for s in scripts]
    transports[-1].on_end = fake.stop.set
    it = iter(transports)
    code = run_capture(lambda: next(it), tmp_path, stop=fake.stop, clock=fake.now, wall=lambda: 1_765_360_000.0,
                       wait=fake.wait, log=lambda m: None, **kw)
    return code, transports


def records(tmp_path):
    return [json.loads(line) for f in sorted(tmp_path.glob("*.cap")) for line in open(f)]


def test_capture_records_raw_bytes_and_events(tmp_path):
    hb, p = encode_heartbeat(1000), encode_passing(0x1F3A2B, 2000, 7, 112)
    code, _ = run(tmp_path, [[hb, 0.05, p]])
    assert code == 0
    recs = records(tmp_path)
    assert recs[0]["k"] == "hdr" and recs[0]["baud"] == 38400
    assert [r["hex"] for r in recs if r["k"] == "rx"] == [hb.hex(), p.hex()]
    assert [r["msg"] for r in recs if r["k"] == "ev"] == ["open", "stop"]


def test_auto_start_sent_only_when_silent(tmp_path):
    _, silent = run(tmp_path / "a", [[1.0, 6.0, 1.0, 1.0]])  # no frames for > 6 s
    assert silent[0].written and silent[0].written[0] == START_COMMAND
    _, chatty = run(tmp_path / "b", [[encode_heartbeat(1), 7.0]])
    assert chatty[0].written == []


def test_start_never(tmp_path):
    _, t = run(tmp_path, [[10.0, 10.0]], start_mode="never")
    assert t[0].written == []


def test_reconnects_after_device_error(tmp_path):
    hb = encode_heartbeat(1000)
    code, _ = run(tmp_path, [[hb, TransportError("unplugged")], [hb]])
    msgs = [r["msg"] for r in records(tmp_path) if r["k"] == "ev"]
    assert msgs == ["open", "error", "open", "stop"]


def test_rotation_starts_new_files(tmp_path):
    frames = [encode_heartbeat(i) for i in range(30)]
    run(tmp_path, [frames], rotate_bytes=1000)
    files = sorted(tmp_path.glob("*.cap"))
    assert len(files) > 1
    assert all(json.loads(open(f).readline())["k"] == "hdr" for f in files)


def test_disk_low_stops_cleanly(tmp_path):
    code, _ = run(tmp_path, [[31.0, 1.0, 1.0]], min_free_bytes=1 << 62)
    assert code == 3


def test_analyze_round_trip(tmp_path, monkeypatch):
    script = []
    ms = 0
    for second in range(30):
        ms = second * 1000
        script.append(encode_heartbeat(ms))
        if second % 11 == 3:
            script.append(encode_passing(0x1F3A2B, ms + 5, 8, 110))
            script.append(encode_passing(0x1F3A2C, ms + 9, 6, 90))
        script.append(1.0)  # advance the fake clock one second
    run(tmp_path, [script])
    monkeypatch.setattr("goone_easylap.analyze.MIN_CLOCK_SPAN_S", 10)
    r = analyze([tmp_path])
    assert r["frames"] == {"heartbeat": 30, "passing": 6}
    assert r["crc_mismatches_with_current_guess"] == {"heartbeat": 0, "passing": 0}
    assert r["clock"]["ratio"] == 1.0
    assert set(r["transponders"]) == {"1F3A2B", "1F3A2C"}
    assert "4 bytes" in r["id_width"]
    assert any("poly 0x07," in c and "init 0xDE xorout 0x00" in c for c in r["checksum_candidates"])
    assert "transponders" in render(r)


def test_analyze_finds_a_different_checksum(tmp_path):
    """If the real checksum is not our guess, the analyzer should still find it."""

    def other(frame):  # payload-only xor with a constant
        x = 0x5A
        for b in frame[3:]:
            x ^= b
        return x

    cap = tmp_path / "x.cap"
    lines = [{"k": "hdr", "run": "r1", "epoch0": 1.0, "v": 1}]
    for i in range(20):
        body = bytearray([13, 0, 0x84]) + (0x1000 + i).to_bytes(4, "little") + (i * 1000).to_bytes(4, "little") + bytes([i % 5 + 1, 100])
        body[1] = other(bytes(body))
        lines.append({"k": "rx", "t": float(i), "hex": bytes(body).hex()})
    cap.write_text("\n".join(json.dumps(x) for x in lines))
    r = analyze([cap])
    assert r["crc_mismatches_with_current_guess"]["passing"] == 20
    assert any("poly 0x01," in c for c in r["checksum_candidates"])  # CRC-8 poly 1 is a plain xor


def test_ack_is_counted_and_does_not_stop_the_start_retry_logic(tmp_path):
    from goone_easylap.frames import encode_ack

    # an ack alone is not "frames are flowing", so auto mode still sends the start command
    code, transports = run(tmp_path, [[encode_ack(0), 7.0, 1.0]], start_mode="auto")
    assert code == 0
    assert transports[0].written and transports[0].written[0] == START_COMMAND
    report = analyze([tmp_path])
    assert report["ack_status_counts"] == {0: 1}
    assert report["noise_bytes"] == 0


def test_clock_ratio_needs_minutes_of_data_not_seconds(tmp_path, monkeypatch):
    import goone_easylap.analyze as an

    script = []
    for second in range(30):
        script += [encode_heartbeat(second * 1000), 1.0]
    run(tmp_path, [script])
    assert analyze([tmp_path])["clock"] is None  # 30 s is too short to trust the ratio
    assert "need >= 300 s" in render(analyze([tmp_path]))
    monkeypatch.setattr(an, "MIN_CLOCK_SPAN_S", 10)
    assert analyze([tmp_path])["clock"]["ratio"] == 1.0


def test_analyzer_counts_repeats_seconds_apart_as_parked_car_chatter(tmp_path):
    script = []
    for second in range(40):
        script.append(encode_heartbeat(second * 1000))
        if second < 30 and second % 2 == 0:  # a transponder lingering: a passing every 2 s
            script.append(encode_passing(0xAB, second * 1000 + 5, 80, 248))
        if second == 35:
            script.append(encode_passing(0xCD, second * 1000 + 5, 80, 248))
        script.append(1.0)
    run(tmp_path, [script])
    tp = analyze([tmp_path])["transponders"]
    assert tp["AB"]["intervals_under_5s"] == 14 and tp["AB"]["min_interval_ms"] == 2000
    assert tp["CD"]["intervals_under_5s"] == 0
