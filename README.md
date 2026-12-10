# goone-easylap-bridge

Reads an **EasyLap EZL02** (USB) lap counter and publishes each transponder
passing to MQTT. Part of the Go One RC lap timing system; the race server lives
in a separate private repository and talks to this program only through MQTT.

Licensed under GPL-3.0 (see `LICENSE`).

## Status

Design stage. Nothing here reads hardware yet. First milestone is the capture
tool, so a real EZL02 can be recorded and the frame format confirmed.

## Planned commands

- `goone-easylap capture out.cap`: record raw USB bytes with host timestamps and
  print each parsed frame, flagging CRC failures.
- `goone-easylap replay out.cap --speed 4`: play a capture back into MQTT, for
  developing the race server without hardware.
- `goone-easylap run`: read the device and publish passings and status.

## What is known about the device (unconfirmed on real hardware)

- Silicon Labs CP2110 USB-HID-to-UART bridge, USB ID `10C4:86B9`; pyserial 3.5+
  opens it with a `cp2110://` URL.
- Robitronic binary frames at 38400 baud 8N1: `[length, checksum, type, payload...]`,
  little-endian. `0x84` passing (13 bytes: id u32, time ms u32, hits, strength),
  `0x83` heartbeat (11 bytes).
- Checksum is believed to be CRC-8, polynomial 0x07, init 0xDE, computed with the
  checksum byte read as 0. This and the transponder id width (2 or 4 bytes) must
  be confirmed from a capture.

Prior public work consulted for these facts: the TinyLap project
(`docs/timing.md`, `packages/timing/robitronic.js`) and the ZRound wiki. No code
is copied from them; this implementation is written from the documented facts.

## MQTT output

Topic prefix `goone/v1/`. QoS 1.

- `decoders/<id>/passings` (not retained): see `schemas/passing.schema.json`.
- `decoders/<id>/status` (retained, last will `offline`): connected, last
  heartbeat, passings seen, CRC errors.

The decoder clock (`decoder_ms`, within one `boot` id) is the source of truth for
lap times; host time is for logs only.

## Development

```sh
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
pytest
```
