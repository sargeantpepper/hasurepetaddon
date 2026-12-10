# SureFlap Local Bridge

Controls a **SureFlap Microchip Cat Flap Connect** from Home Assistant with no Sure Petcare
cloud and no Sure hub. An ESP32-C5 board pairs with the flap directly, and this add-on runs
the bridge that turns the flap's radio messages into Home Assistant entities via MQTT.

It wraps the community project
[simondo/sureflap-esp32-hub](https://github.com/simondo/sureflap-esp32-hub) (MIT licence),
which is independent and reverse-engineered. It is not affiliated with Sure Petcare. Only the
Cat Flap Connect has been tested.

> **Safety:** a bug, radio interference or power loss could leave a cat locked in or out.
> Keep the onboard curfew as a fallback and test lock behaviour while you are at home.

## What you need

- An **ESP32-C5** board with 4 MB+ flash. The author used a DFRobot FireBeetle 2 ESP32-C5.
- The **Mosquitto broker** add-on, with the **MQTT** integration set up.
- The flap's physical rotary dial set to **Position 1 (Unlocked)**. Other positions override
  wireless lock commands.

## Setup

### 1. Configure and start the add-on

On the **Configuration** tab:

- **Pets:** add one entry per cat. `slot` is the cat's position on the flap, in the order the
  cats were registered (first cat = 1).
- Set your **curfew** times. These are stored on the flap itself, so they keep working if
  Home Assistant or Wi-Fi is down.

Start the add-on and check the **Log** tab for `MQTT connected`.

### 2. Flash the ESP32-C5

**Option A: from this add-on (easiest)**

1. Plug the ESP32-C5 into a USB port on your Home Assistant machine. If it isn't detected,
   hold the board's **BOOT** button while plugging it in.
2. On the Configuration tab, turn on **Flash ESP32 on start**, pick the board under
   **ESP32 serial port**, save, and restart the add-on.
3. Watch the log for `Flash complete`, then turn **Flash ESP32 on start** off again.

**Option B: from a computer**

1. Open the add-on's web page (**Open Web UI**, port 8000) and download
   `/firmware/sureflap_hub_merged.bin`.
2. Flash it at offset `0x0` with `esptool.py --chip esp32c5 write_flash 0x0 sureflap_hub_merged.bin`
   or with Espressif's browser tool at <https://espressif.github.io/esptool-js/>.

The flasher button on the add-on's own web page needs HTTPS or localhost to reach USB, so it
won't work from a normal `http://homeassistant.local:8000` address. Use one of the options above.

### 3. Connect the ESP32 to Wi-Fi

1. Power the ESP32 somewhere near the cat flap (any USB charger).
2. On your phone, join the Wi-Fi network **`SureFlap-Hub-Setup`** and open `http://192.168.4.1/`.
3. Enter your Wi-Fi details. 5 GHz is recommended. For **bridge server IP**, enter your Home
   Assistant machine's LAN IP address. Save and reboot.

### 4. Pair the flap

1. **Unplug the Sure Petcare hub** so the flap can't rejoin it.
2. Press the cog/pairing button on the flap. If the flap isn't paired to anything, take the
   batteries out and put them back instead.
3. The add-on log should show `beaconreq` → `assoc` → `start` → `online`.

Entities then appear under **Settings → Devices & services → MQTT**: a lock mode select
(Unlocked / Keep In / Keep Out / Locked / Curfew), an inside/outside sensor per pet, battery,
flap clock and curfew state, plus buttons to flip a pet's location by hand.

Lock changes stay blocked until the bridge has verified the flap's clock across an even and an
odd hour, which can take up to about an hour after pairing. This is expected.

## Pet direction (in/out)

The add-on decodes whether each passage was **in** or **out** and updates the cat's
inside/outside sensor. The flap scrambles its messages with a key that changes every
**session**, and a new session only starts after a power cut to the flap or the ESP32
(for example a battery change).

The first passage of a new session is calibrated **automatically**: with one cat, the
add-on knows where it was last seen, so that passage must go the other way. The log shows
`DIRECTION: new session xxxx auto-calibrated …`. If the new session turns out to use the
same scrambling as an earlier one, its old calibration is reused instead.

If the guess is wrong (for example the cat went through while the flap had no power), or
the cat's location was never known, correct it once:

1. Wait for a passage whose direction you know (camera, or you saw it), or use the one
   that was guessed wrong.
2. On the SureFlap Cat Flap device, press **Last passage was in** or **Last passage was out**.

That fixes the passage, the cat's inside/outside state and every later passage in the
session. The log shows `ACTIVITY … direction unknown - session xxxx not calibrated yet`
when a calibration is still needed. Calibrations are saved, so restarting the add-on
doesn't lose them.

## Day-to-day notes

- **Last flap activity** shows when the flap last reported something. On the newer flap
  firmware the pet events can't be decoded yet, so it tells you *that* the flap was used,
  not which way or by whom. Each event is also logged as `ACTIVITY …` and added as one
  line to `share/sureflap/events.csv` (open it with the File editor or Samba add-on).

- **Battery and flap clock** come from the flap's regular check-ins (every ~5 s), so they
  appear within a minute of pairing. Some flaps never send the hourly report the upstream
  bridge relies on; this add-on reads the same values from the check-ins instead.

- **Battery level** (%) follows the discharge curve of the cells set in **Battery type**
  (alkaline, nimh for 4 NiMH cells, or nimh_5 for 5 NiMH cells in series). NiMH cells sit
  around 1.2 V for most of their life and then drop quickly, so pick the matching type or
  the percentage will be wrong. For NiMH, 0% means 1.1 V per cell: recharge then, as
  running them lower shortens their life.

- **Batteries:** removing them resets the flap's clock and curfew. With **Keep flap clock
  synced** and **Enforce curfew** on, the bridge tries to put both back automatically. On
  flaps that send the newer, longer messages (38/57/69 bytes) the bridge can't learn the
  key it needs to write settings yet, so set the clock by running the Sure hub for a few
  minutes instead.
  Below about 4.9 V the lock motor can stall.
- **Wrong inside/outside state:** some flaps miss exits. Keep **Toggle on entry** on and use
  the flip buttons to correct it.
- **Going back to Sure Petcare:** plug the Sure hub back in and re-pair the flap the same way
  (cog button or batteries).

## Updating

The add-on uses a fixed version of the upstream bridge, so nothing changes under you. To move
to a newer upstream version, change the `sha256:` digest in the `Dockerfile` to the latest
`ghcr.io/simondo/unsure-hub` image, bump `version` in `config.yaml`, and rebuild the add-on.
