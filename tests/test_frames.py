from goone_easylap.frames import (FrameReader, Heartbeat, Noise, Passing, RawFrame, encode_heartbeat,
                                  encode_passing, parse_frame)


def test_passing_round_trip():
    frame = encode_passing(0x1F3A2B, 1_834_120, hits=7, strength=112)
    assert parse_frame(frame) == Passing("1F3A2B", 1_834_120, 7, 112)


def test_heartbeat_round_trip():
    assert parse_frame(encode_heartbeat(5000)) == Heartbeat(5000, bytes([0x14, 0xD0, 0x01, 0x02]))


def test_bad_crc_rejected():
    frame = bytearray(encode_passing(0x1F, 1000))
    frame[5] ^= 0xFF
    assert parse_frame(bytes(frame)) is None


def test_unknown_type_rejected():
    assert parse_frame(bytes([13, 0, 0x99] + [0] * 10)) is None


def test_reader_handles_split_chunks_and_noise():
    a, b = encode_passing(0xAA, 1000), encode_heartbeat(2000)
    stream = b"\x00\x01" + a + b"\xff" + b
    r = FrameReader()
    out = []
    for i in range(0, len(stream), 5):  # awkward 5-byte chunks
        out += r.push(stream[i : i + 5])
    frames = [x for x in out if isinstance(x, RawFrame)]
    assert [f.raw for f in frames] == [a, b]
    assert all(f.crc_ok for f in frames)
    assert b"".join(x.data for x in out if isinstance(x, Noise)) == b"\x00\x01\xff"


def test_reader_flags_bad_crc_but_keeps_frame_unless_required():
    bad = bytearray(encode_passing(0xAA, 1000))
    bad[1] ^= 0xFF
    assert [f.crc_ok for f in FrameReader().push(bytes(bad))] == [False]
    strict = FrameReader(require_crc=True).push(bytes(bad))
    assert all(isinstance(x, Noise) for x in strict)


def test_ack_round_trip_and_wire_bytes():
    from goone_easylap.frames import Ack, encode_ack

    assert encode_ack(0) == bytes.fromhex("04f28100")  # as seen from a real EZL02
    assert parse_frame(encode_ack(0)) == Ack(0)


def test_ack_is_a_frame_not_noise_and_not_a_passing():
    stream = encode_heartbeat(1000) + bytes.fromhex("04f28100") + encode_passing(0xAA, 2000)
    out = FrameReader().push(stream)
    assert [getattr(i, "kind", "noise") for i in out] == ["heartbeat", "ack", "passing"]
    assert all(getattr(i, "crc_ok", True) for i in out)
