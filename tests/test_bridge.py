import json
from pathlib import Path

from goone_easylap.bridge import MqttSink
from goone_easylap.capture import run_capture
from goone_easylap.frames import (FrameReader, decode_frame, encode_ack, encode_heartbeat, encode_passing)
from goone_easylap.mqtt import FakeClient
from goone_easylap.transport import ScriptedTransport

SCHEMAS = Path(__file__).parent.parent / "schemas"


def feed(sink, data, host=1_765_360_000.0):
    for item in FrameReader().push(data):
        sink.frame(item, decode_frame(item.raw), host)


def make(**kw):
    client = FakeClient()
    return client, MqttSink(client, "easylap-1", clock=lambda: 100.0, wall=lambda: 1_765_360_000.0, log=lambda m: None, **kw)


def test_every_passing_is_published_unfiltered_qos1_not_retained():
    client, sink = make()
    feed(sink, encode_passing(0x962E, 1000, hits=44, strength=250) + encode_passing(0x962E, 1500, hits=89, strength=247))
    sent = [(t, q, r) for t, _, q, r in client.messages if t.endswith("/passings")]
    assert sent == [("goone/v1/decoders/easylap-1/passings", 1, False)] * 2
    recs = client.on("/passings")
    assert [r["decoder_ms"] for r in recs] == [1000, 1500]  # a repeat 0.5 s later is not dropped
    assert recs[0]["transponder"] == "962E" and recs[0]["signal"] == {"hits": 44, "strength": 250}
    assert recs[0]["boot"] == sink.boot


def test_published_records_match_the_schemas():
    client, sink = make()
    sink.device(True)
    feed(sink, encode_heartbeat(900) + encode_passing(0xAB, 1000))
    sink.close()
    for suffix, schema_file in (("/passings", "passing.schema.json"), ("/status", "status.schema.json")):
        schema = json.loads((SCHEMAS / schema_file).read_text())
        for rec in client.on(suffix):
            assert set(schema["required"]) <= set(rec), rec
            assert set(rec) <= set(schema["properties"]), rec


def test_bad_crc_and_acks_are_not_published_and_do_not_move_the_clock():
    client, sink = make()
    bad = bytearray(encode_passing(0xAB, 5_000_000))
    bad[1] ^= 0xFF
    feed(sink, encode_passing(0x1, 1000) + bytes(bad) + encode_ack(0) + encode_passing(0x2, 2000))
    assert [r["transponder"] for r in client.on("/passings")] == ["1", "2"]
    assert sink.bad_crc == 1 and sink.passings == 2
    assert len({r["boot"] for r in client.on("/passings")}) == 1


def test_clock_going_backwards_starts_a_new_boot_and_publishes_status():
    client, sink = make()
    feed(sink, encode_heartbeat(500_000) + encode_passing(0x1, 500_500))
    first = sink.boot
    n = len(client.on("/status"))
    feed(sink, encode_heartbeat(2_000) + encode_passing(0x1, 2_500))
    assert sink.boot != first
    assert [r["boot"] for r in client.on("/passings")] == [first, sink.boot]
    assert len(client.on("/status")) == n + 1 and client.on("/status")[-1]["boot"] == sink.boot


def test_status_is_retained_tracks_device_and_heartbeat_and_goes_offline_on_close():
    client, sink = make()
    sink.device(True)
    feed(sink, encode_heartbeat(1234))
    sink.device(False)
    sink.device(True)
    sink.close()
    msgs = [m for m in client.messages if m[0].endswith("/status")]
    assert all(q == 1 and retain for _, _, q, retain in msgs)
    states = [json.loads(p) for _, p, _, _ in msgs]
    assert [s["device"] for s in states] == ["connected", "disconnected", "connected", "disconnected"]
    assert states[2]["device_reconnects"] == 1 and states[2]["last_heartbeat_ms"] == 1234
    assert states[-1]["state"] == "offline" and client.closed


def test_status_is_republished_on_a_timer_and_after_a_broker_reconnect():
    t = [0.0]
    client = FakeClient()
    sink = MqttSink(client, "d", status_every=10.0, clock=lambda: t[0], wall=lambda: 1.0, log=lambda m: None)
    sink.tick(0.0)
    t[0] = 5.0
    sink.tick(5.0)
    t[0] = 10.0
    sink.tick(10.0)
    assert len(client.on("/status")) == 2
    sink.broker_connected()
    assert len(client.on("/status")) == 3


def run_with_sink(tmp_path, script, sink):
    import threading

    stop = threading.Event()
    t = ScriptedTransport(script, on_end=stop.set, tick=lambda dt: None)
    return run_capture(lambda: t, tmp_path, stop=stop, wall=lambda: 1_765_360_000.0, wait=lambda s: None,
                       log=lambda m: None, sink=sink)


def test_capture_loop_feeds_the_sink_even_when_frames_are_split(tmp_path):
    client, sink = make()
    frame = encode_passing(0x962E, 3000, hits=7, strength=200)
    assert run_with_sink(tmp_path, [encode_heartbeat(1000), frame[:5], frame[5:]], sink) == 0
    assert [r["decoder_ms"] for r in client.on("/passings")] == [3000]
    assert sink.device_connected and sink.last_heartbeat_ms == 1000


def test_a_failing_sink_never_costs_raw_data(tmp_path):
    class Broken:
        def frame(self, *a):
            raise RuntimeError("broker on fire")

        device = tick = lambda self, *a: None

    logs = []
    import threading

    stop = threading.Event()
    t = ScriptedTransport([encode_passing(0x1, 1000), encode_passing(0x2, 2000)], on_end=stop.set, tick=lambda dt: None)
    run_capture(lambda: t, tmp_path, stop=stop, wall=lambda: 1.0, wait=lambda s: None, log=logs.append, sink=Broken())
    raw = [json.loads(l) for f in tmp_path.glob("*.cap") for l in open(f)]
    assert len([r for r in raw if r["k"] == "rx"]) == 2
    assert sum("sink.frame failed" in m for m in logs) == 1  # logged once, not per frame


def test_status_reports_dropped_messages_from_the_client():
    client, sink = make()
    client.dropped = 7
    sink.publish_status()
    assert client.on("/status")[-1]["dropped"] == 7
