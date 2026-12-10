"""Robitronic frame parsing for the EasyLap EZL02.

Frame layout (little-endian, no delimiter): [length, checksum, type, payload...].
Everything marked UNCONFIRMED below needs a real-device capture.
"""

from __future__ import annotations

from dataclasses import dataclass

# frame type -> total frame length
FRAME_LENGTHS = {0x83: 11, 0x84: 13}
# UNCONFIRMED: whether the transponder id is 4 bytes (assumed) or 2.
ID_BYTES = 4


def crc8(frame: bytes) -> int:
    """CRC-8, poly 0x07, init 0xDE, no reflection, byte 1 read as 0. UNCONFIRMED."""
    crc = 0xDE
    for i, b in enumerate(frame):
        crc ^= 0 if i == 1 else b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


@dataclass(frozen=True)
class Passing:
    transponder: str  # upper-case hex
    decoder_ms: int
    hits: int
    strength: int


@dataclass(frozen=True)
class Heartbeat:
    decoder_ms: int
    tail: bytes  # UNCONFIRMED meaning


def parse_frame(frame: bytes) -> Passing | Heartbeat | None:
    """Parse one complete frame. Returns None for an unknown type/length or bad CRC."""
    if len(frame) < 3 or FRAME_LENGTHS.get(frame[2]) != frame[0] or len(frame) < frame[0]:
        return None
    frame = frame[: frame[0]]
    if crc8(frame) != frame[1]:
        return None
    if frame[2] == 0x83:
        return Heartbeat(int.from_bytes(frame[3:7], "little"), bytes(frame[7:11]))
    ident = int.from_bytes(frame[3 : 3 + ID_BYTES], "little")
    return Passing(
        transponder=f"{ident:X}",
        decoder_ms=int.from_bytes(frame[7:11], "little"),
        hits=frame[11],
        strength=frame[12],
    )


def seal(frame: bytearray) -> bytes:
    """Fill in the checksum byte of a frame (used for tests and simulation)."""
    frame[1] = crc8(bytes(frame))
    return bytes(frame)


def encode_passing(ident: int, decoder_ms: int, hits: int = 1, strength: int = 100) -> bytes:
    body = bytearray([13, 0, 0x84])
    body += ident.to_bytes(4, "little") + decoder_ms.to_bytes(4, "little")
    body += bytes([hits, strength])
    return seal(body)
