# goone-easylap-bridge

Reads an **EasyLap EZL02** (USB) lap counter and publishes each transponder
passing to MQTT. Part of the Go One RC lap timing system; the race server lives
in a separate private repository and talks to this program only through MQTT.

Licensed under GPL-3.0 (see `LICENSE`).

## Status

Design stage. The **capture tool and analyzer** are ready; publishing to MQTT is not
implemented yet. First milestone is a long capture from a real EZL02 so the frame format
can be confirmed.

## Commands

- `goone-easylap devices`: list EZL02 USB bridges and check the account may open them.
- `goone-easylap capture OUTDIR`: long-running raw capture to `.cap` files (below).
- `goone-easylap analyze PATH...`: summarize captures and check the parser's assumptions.
- `goone-easylap export PATH... [-o FILE]`: write every checksum-valid passing as JSON lines in the
  shape of `schemas/passing.schema.json`, unfiltered, so the race server's processor can be
  tried on real data.
- `goone-easylap capture OUTDIR --simulate`: dry run with fake frames, no hardware needed.
- `replay` (play a capture back into MQTT) and `run` (read the device and publish): planned.

## Capturing from a real EZL02

On a Linux machine (Raspberry Pi, mini PC) with the EZL02 plugged in:

```sh
sudo apt install python3-venv libusb-1.0-0-dev libudev-dev   # hidapi may need these on a Pi
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[usb]'
sudo cp deploy/99-easylap.rules /etc/udev/rules.d/
sudo udevadm control --reload && sudo udevadm trigger        # then replug the unit
sudo usermod -aG plugdev $USER                               # log out and in again

goone-easylap devices                    # should list 10C4:86B9 and not complain about access
goone-easylap capture ~/captures --simulate   # optional dry run of the whole pipeline
goone-easylap capture ~/captures         # the real thing; Ctrl-C to stop
```

For an unattended run use the systemd unit in `deploy/goone-easylap-capture.service`
(restarts after crashes, writes to `/var/lib/goone-captures`).

What the capture tool does:

- Records every raw byte with a timestamp as JSON lines in `capture-<start>-<n>.cap`,
  flushed continuously and fsynced every 5 s, so a power cut loses seconds at most.
- Starts a new file at 64 MB (`--rotate-mb`). How fast files grow depends on how chatty
  the device is (unknown until the first capture, and cars parked under the receiver may
  be much chattier than an idle unit), so check the folder size after the first hour.
- Reconnects by itself if the USB cable is unplugged (backoff 1 s up to 10 s) and logs it.
- Stops cleanly with exit code 3 if free disk space drops below 200 MB (`--min-free-mb`).
- Prints a status line a minute and each passing as it arrives (`--quiet` to silence).
- Sends the start command (`03 B9 01`) only if no frame arrives within 6 s
  (`--start never` for a purely passive capture, `--start always` to send it on every open).
  Whatever it sends is recorded in the capture. The unit answers with a 4-byte acknowledgment
  (`04 F2 81 00`), which the capture and analyzer count as an `ack` frame. The unit also streams
  without the command, and sending it to one that is already streaming changes nothing.

Suggested capture session for the client: leave it running through a quiet period (cars
away), then several cars **parked under the receivers** for a few minutes, then each
transponder passing alone, then a normal practice with several cars. Write down roughly
when each phase started. Then send the whole captures folder.

## Analyzing

```sh
goone-easylap analyze ~/captures          # human-readable
goone-easylap analyze ~/captures --json
```

It reports frame counts, whether the current CRC guess holds (and if not, which checksum
and init/xor-out fit every captured frame), the transponder id width, decoder clock rate
against host time (1.000 means milliseconds), heartbeat spacing, per-transponder passing
statistics (including how many passings arrive less than 1 s apart, which is what parked
cars will look like), and any bytes that did not parse.

## What is known about the device

Confirmed on a real EZL02 (idle capture plus hand-held passings, about 10 h, 36,923 frames,
0 checksum errors):

- Silicon Labs CP2110 USB-HID-to-UART bridge, USB ID `10C4:86B9`; pyserial 3.5+
  opens it with a `cp2110://` URL. Each frame reaches the host split across about three HID
  reports a couple of milliseconds apart; the frame reader copes with that.
- Robitronic binary frames at 38400 baud 8N1: `[length, checksum, type, payload...]`,
  little-endian. `0x84` passing (13 bytes: id u32, time ms u32, hits u8, strength u8),
  `0x83` heartbeat (11 bytes: time ms u32, then 4 constant bytes `14 D0 01 03`, meaning unknown),
  about once a second.
- Checksum is CRC-8, polynomial 0x07, init 0xDE, computed with the checksum byte read as 0.
- The decoder time is in milliseconds (ratio 1.00016 to host time) and did not reset.
- The id field is 4 bytes, but the upper two were 0 for both transponders seen, so the
  id width is not settled. The receiver reports a hand-held transponder repeatedly, 1.2 to 2 s apart.
- `strength` tops out near 250 and clusters tightly (probably a saturating peak level);
  `hits` was 18 to 89. Their exact meaning is unconfirmed.

Not yet tested: the start command (the unit streams without it), real cars at speed, and a
car parked under the receiver.

The bridge forwards every passing and does no debouncing: which repeats count as laps depends
on the course and is decided by the race server.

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
