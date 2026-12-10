"""Robitronic frame parsing for the EasyLap EZL02.

Frame layout (little-endian, no delimiter): [length, checksum, type, payload...].
Layout, checksum (CRC-8) and the millisecond decoder clock are confirmed on a real EZL02. Still
unconfirmed (marked below): what the heartbeat tail bytes mean, what `hits` and `strength`
measure, and whether transponder ids ever use the upper two bytes of the id field.
"""

from __future__ import annotations

from dataclasses import dataclass

# frame type -> total frame length. 0x81 is the device's reply to the start command (0x01).
FRAME_LENGTHS = {0x81: 4, 0x83: 11, 0x84: 13}
KINDS = {0x81: "ack", 0x83: "heartbeat", 0x84: "passing"}
# The id field is 4 bytes in the frame; the upper two were always 0 on the transponders seen so far.
ID_BYTES = 4
# Host command that starts reporting (from public TinyLap notes). A framed message like any other:
# [length 3, checksum, type 0x01]. The EZL02 answers with an Ack (`04 F2 81 00`); it also streams without it.
START_COMMAND = bytes([0x03, 0xB9, 0x01])


def crc8(frame: bytes) -> int:
    """CRC-8, poly 0x07, init 0xDE, no reflection, byte 1 read as 0. Confirmed on a real EZL02 (goone-pi)."""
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
class Ack:
    """Reply to the start command. `status` 0 is presumed to mean OK (one reply seen so far)."""

    status: int


@dataclass(frozen=True)
class Heartbeat:
    decoder_ms: int
    tail: bytes  # UNCONFIRMED meaning


@dataclass(frozen=True)
class RawFrame:
    """A structurally valid frame: known (length, type) pair. `crc_ok` is our current CRC guess."""

    raw: bytes
    crc_ok: bool

    @property
    def kind(self) -> str:
        return KINDS[self.raw[2]]


@dataclass(frozen=True)
class Noise:
    """Bytes that did not belong to any recognised frame."""

    data: bytes


def decode_frame(raw: bytes) -> Passing | Heartbeat | Ack:
    """Decode a structurally valid frame without checking the checksum."""
    if raw[2] == 0x81:
        return Ack(raw[3])
    if raw[2] == 0x83:
        return Heartbeat(int.from_bytes(raw[3:7], "little"), bytes(raw[7:11]))
    ident = int.from_bytes(raw[3 : 3 + ID_BYTES], "little")
    return Passing(
        transponder=f"{ident:X}",
        decoder_ms=int.from_bytes(raw[7:11], "little"),
        hits=raw[11],
        strength=raw[12],
    )


def parse_frame(frame: bytes) -> Passing | Heartbeat | Ack | None:
    """Parse one complete frame. Returns None for an unknown type/length or bad CRC."""
    if len(frame) < 3 or FRAME_LENGTHS.get(frame[2]) != frame[0] or len(frame) < frame[0]:
        return None
    frame = frame[: frame[0]]
    if crc8(frame) != frame[1]:
        return None
    return decode_frame(frame)


class FrameReader:
    """Splits a byte stream into frames, resyncing on noise.

    A frame starts only at a known (length, type) pair. With `require_crc` a frame whose
    checksum fails is treated as noise (resync one byte on); without it the frame is
    returned with `crc_ok=False`, which is what capture and analysis want: a corrupt frame
    stays visible in the raw record instead of silently vanishing.
    """

    def __init__(self, require_crc: bool = False) -> None:
        self.require_crc = require_crc
        self._buf = bytearray()

    def push(self, chunk: bytes) -> list[RawFrame | Noise]:
        self._buf += chunk
        buf = self._buf
        out: list[RawFrame | Noise] = []
        noise = bytearray()
        i = 0
        while len(buf) - i >= 3:
            length = FRAME_LENGTHS.get(buf[i + 2])
            if length is None or buf[i] != length:
                noise.append(buf[i])
                i += 1
                continue
            if len(buf) - i < length:
                break  # incomplete frame: wait for more bytes
            frame = bytes(buf[i : i + length])
            ok = crc8(frame) == frame[1]
            if self.require_crc and not ok:
                noise.append(buf[i])
                i += 1
                continue
            if noise:
                out.append(Noise(bytes(noise)))
                noise.clear()
            out.append(RawFrame(frame, ok))
            i += length
        if noise:
            out.append(Noise(bytes(noise)))
        del buf[:i]
        return out


def seal(frame: bytearray) -> bytes:
    """Fill in the checksum byte of a frame (used for tests and simulation)."""
    frame[1] = crc8(bytes(frame))
    return bytes(frame)


def encode_passing(ident: int, decoder_ms: int, hits: int = 1, strength: int = 100) -> bytes:
    body = bytearray([13, 0, 0x84])
    body += ident.to_bytes(4, "little") + decoder_ms.to_bytes(4, "little")
    body += bytes([hits, strength])
    return seal(body)


def encode_heartbeat(decoder_ms: int, tail: bytes = bytes([0x14, 0xD0, 0x01, 0x03])) -> bytes:
    body = bytearray([11, 0, 0x83]) + decoder_ms.to_bytes(4, "little") + tail
    return seal(body)


def encode_ack(status: int = 0) -> bytes:
    return seal(bytearray([4, 0, 0x81, status]))
