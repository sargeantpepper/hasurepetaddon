# Changelog

## 0.13.0
- New **Web page** option (`web_server`, on by default) to turn off the web page on port
  8000. With it off, the ESP32 also can't fetch firmware updates from the add-on.
- Removed the Supervisor watchdog on port 8000 (it would restart the add-on whenever the
  web page is off). The add-on still restarts the bridge itself if it stops.

## 0.12.2
- Follows the ESP32-C5 to a new IP address automatically (the upstream bridge kept the
  first address it ever saw). Setting the `esp32_ip` option still pins it.

## 0.12.1
- Waits up to 2 minutes for the MQTT login from the Supervisor instead of connecting with
  none (Mosquitto: "received null username or password"), and says what to do if it never
  arrives.

## 0.12.0
- **Direction no longer needs calibrating.** Comparing a passage's movement record with its
  follow-up record cancels the session key, so in/out is decoded in every session,
  including straight after a power cut or battery change. Checked against every passage
  in sessions 8768 and c08c.
- Fixes a bug in 0.10.0/0.11.x: a new session could be calibrated from the follow-up
  record, after which every passage decoded as the same direction.
- The buttons now correct the last passage (and flip the rule if a decoded passage was
  wrong). Corrected passages are marked "(corrected)" in events.csv.
- Location-based auto-calibration removed (no longer needed).

## 0.11.5
- The start-up log line now shows which battery type is in use.

## 0.11.4
- Icon redrawn from a photo of Barry: black cap with a white blaze, amber eyes.

## 0.11.3
- Icon cat now looks like Barry: white with a black spot on his head.

## 0.11.2
- Add-on icon and logo.

## 0.11.1
- New battery type `nimh_5` for 5 NiMH cells in series (0% at 5.5 V, 100% at 6.75 V).

## 0.11.0
- New **Battery level** sensor (%, battery device class), so the flap shows up in battery
  cards and low-battery automations.
- New `battery_type` option (alkaline / nimh). The percentage now follows the chosen
  cells' discharge curve instead of a straight 4.4-6.0 V line; NiMH cells no longer read
  about half-empty when full. The `battery_pct` attribute uses the same curve.

## 0.10.0
- **Automatic direction calibration.** The first passage of a new session (e.g. after a
  battery change) is calibrated from where the cat was last seen: it must be going the
  other way. If the new session's scrambling matches an earlier session, that calibration
  is reused. The buttons still work and now also correct a wrong guess, including the
  cat's inside/outside state.
- New attribute `direction_auto_calibrated` on Last flap activity.

## 0.9.0
- **Pet direction.** Passages are decoded as in/out and fed into the bridge's pet
  inside/outside sensor, Last event sensor and `catflap_event`. Each new session (after a
  power cut) needs one calibration: press **Last passage was in** or **Last passage was out**
  after a passage you know the direction of.
- A passage's follow-up message can arrive up to ~21 s later; events now group over 45 s.
- events.csv fills the `direction` column automatically once decoded.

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
