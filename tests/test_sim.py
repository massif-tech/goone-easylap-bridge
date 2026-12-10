import pytest

from goone_easylap.frames import FrameReader, Heartbeat, Noise, Passing, decode_frame
from goone_easylap.transport import SimTransport


@pytest.fixture(autouse=True)
def no_real_sleep(monkeypatch):
    monkeypatch.setattr("goone_easylap.transport.time.sleep", lambda s: None)


def frames_from(seconds: int, seed: int = 1):
    now = [0.0]
    sim = SimTransport(clock=lambda: now[0], seed=seed)
    sim.open()
    reader, out = FrameReader(), []
    for _ in range(seconds * 20):
        out += [decode_frame(i.raw) for i in reader.push(sim.read(0.05)) if not isinstance(i, Noise)]
        now[0] += 0.05
    return out


def test_simulator_repeats_like_the_real_receiver():
    frames = frames_from(120)
    passings = [f for f in frames if isinstance(f, Passing)]
    by_id: dict[str, list[Passing]] = {}
    for p in passings:
        by_id.setdefault(p.transponder, []).append(p)
    assert len(by_id) == 3
    for ps in by_id.values():
        gaps = [(b.decoder_ms - a.decoder_ms) / 1000 for a, b in zip(ps, ps[1:])]
        assert min(gaps) >= 1.2 - 0.001, gaps  # the real unit never reported two passings closer than that
        assert any(g < 2.5 for g in gaps) and any(g > 4 for g in gaps)  # bursts, then a quiet stretch
    assert len({p.hits for p in passings}) > 5 and max(p.strength for p in passings) <= 250


def test_simulator_heartbeat_matches_the_real_unit_and_is_repeatable():
    hb = [f for f in frames_from(5) if isinstance(f, Heartbeat)]
    assert hb and all(h.tail == bytes([0x14, 0xD0, 0x01, 0x03]) for h in hb)
    assert frames_from(60, seed=7) == frames_from(60, seed=7)
