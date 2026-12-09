# Changelog

## 0.8.0
- Every flap event is also appended to `share/sureflap/events.csv` (time, kind, flap
  clock, session, check-in and raw messages, plus an empty `direction` column to fill in).

## 0.7.1
- Last flap activity now also keeps the raw (scrambled) messages and the announcing
  check-in as attributes, so Home Assistant's history holds them for later decoding.

## 0.7.0
- New **Last flap activity** sensor (timestamp) with the event kind (pet passage /
  status report), message sizes and flap clock as attributes, plus an `ACTIVITY` log line
  per event. Works without the session key; direction and pet are not decoded yet.

## 0.6.0
- Battery and flap-clock sensors now update from the flap's 5 s check-ins, so they work
  straight after pairing (some flaps never send the hourly report the bridge waited for).

## 0.5.0
- New `esp32_commands` option: sends control commands (e.g. `kb 8 20`) to the ESP32 every
  60 s, for pairing experiments without a command line.

## 0.4.0
- Scan mode also enables promiscuous listening when the ESP32 runs the SNIFF test firmware
  (`kb 8 1`); harmless on the official firmware.

## 0.3.0
- New `scan` option: puts the ESP32 into listen-only mode and hops channels 11-26 to find
  which channel a Sure hub is using.

## 0.2.0
- New `capture` option: saves radio traffic to `/share/sureflap/*.pcap` and logs every
  new 802.15.4 source address (for finding a Sure hub's address when pairing fails).

## 0.1.0
- First version. Wraps simondo/sureflap-esp32-hub image `sha256:bead8b4a…` (main, 2 Dec 2026).
