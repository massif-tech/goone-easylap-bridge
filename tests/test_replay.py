import json
import threading

from goone_easylap.mqtt import FakeClient
from goone_easylap.replay import load_passings, replay


def rec(ms, tp="962E", boot="b0"):
    return {"v": 1, "type": "passing", "decoder": "easylap-1", "boot": boot, "transponder": tp, "decoder_ms": ms,
            "host_ts": "2020-01-01T00:00:00.000Z", "signal": {"hits": 5, "strength": 200}}


def do(records, **kw):
    client, naps = FakeClient(), []
    kw.setdefault("decoder", "easylap-replay")
    n = replay(records, client, sleep=naps.append, wall=lambda: 1_765_360_000.0, log=lambda m: None, **kw)
    return n, client, naps


def test_publishes_all_in_order_with_a_new_identity():
    n, client, _ = do([rec(1000), rec(1500), rec(9000, tp="99C9")])
    out = client.on("/passings")
    assert n == 3 and [r["decoder_ms"] for r in out] == [1000, 1500, 9000]
    assert {r["decoder"] for r in out} == {"easylap-replay"}
    assert out[0]["boot"].startswith("replay-") and len({r["boot"] for r in out}) == 1
    assert out[0]["host_ts"] == "2025-12-10T09:46:40.000Z"  # now, not the recorded time
    assert out[0]["signal"] == {"hits": 5, "strength": 200}
    assert all(t == "goone/v1/decoders/easylap-replay/passings" and q == 1 and not r
               for t, _, q, r in client.messages if t.endswith("/passings"))


def test_status_online_then_offline_and_marked_as_replay():
    _, client, _ = do([rec(1000)])
    s = [(json.loads(p), r) for t, p, _, r in client.messages if t.endswith("/status")]
    assert [x["state"] for x, _ in s] == ["online", "offline"] and all(r for _, r in s)
    assert all(x["source"] == "replay" for x, _ in s)


def test_pacing_follows_the_decoder_clock_with_speed_and_gap_cap():
    _, _, naps = do([rec(1000), rec(3000), rec(63_000)], speed=2.0, max_gap=5.0)
    assert naps == [1.0, 5.0]  # 2 s / 2, then 60 s / 2 = 30 s capped to 5 s
    _, _, naps = do([rec(1000), rec(3000)], speed=0)
    assert naps == []
    _, _, naps = do([rec(0), rec(60_000)], max_gap=0)
    assert naps == [60.0]


def test_each_original_boot_gets_its_own_id_and_no_wait_across_a_boot_change():
    _, client, naps = do([rec(500_000, boot="a"), rec(500_100, boot="a"), rec(1_000, boot="b")])
    boots = [r["boot"] for r in client.on("/passings")]
    assert boots[0] == boots[1] != boots[2]
    assert naps == [0.1]


def test_stop_ends_the_replay_but_still_marks_offline():
    stop = threading.Event()
    client = FakeClient()

    def sleep(s):
        stop.set()

    n = replay([rec(1000), rec(2000), rec(3000)], client, decoder="d", sleep=sleep, wall=lambda: 1.0,
               stop=stop, log=lambda m: None)
    assert n == 1 and client.on("/status")[-1]["state"] == "offline"


def test_load_passings_reads_jsonl_exports_and_cap_files(tmp_path):
    jl = tmp_path / "p.jsonl"
    jl.write_text(json.dumps(rec(1000)) + "\n\n" + json.dumps(rec(2000)) + "\n")
    assert [r["decoder_ms"] for r in load_passings([jl])] == [1000, 2000]

    from goone_easylap.frames import encode_passing
    cap = tmp_path / "a.cap"
    cap.write_text(json.dumps({"k": "hdr", "v": 1, "run": "r1", "epoch0": 1_765_360_000.0}) + "\n"
                   + json.dumps({"k": "rx", "t": 1.0, "hex": encode_passing(0xAB, 7000).hex()}) + "\n")
    assert [(r["transponder"], r["decoder_ms"]) for r in load_passings([cap])] == [("AB", 7000)]
