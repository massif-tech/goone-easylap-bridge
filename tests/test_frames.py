from goone_easylap.frames import Heartbeat, Passing, encode_passing, parse_frame


def test_passing_round_trip():
    frame = encode_passing(0x1F3A2B, 1_834_120, hits=7, strength=112)
    assert parse_frame(frame) == Passing("1F3A2B", 1_834_120, 7, 112)


def test_bad_crc_rejected():
    frame = bytearray(encode_passing(0x1F, 1000))
    frame[5] ^= 0xFF
    assert parse_frame(bytes(frame)) is None


def test_unknown_type_rejected():
    assert parse_frame(bytes([13, 0, 0x99] + [0] * 10)) is None
