#!/usr/bin/env python3
"""Add-on extension for the upstream SureFlap bridge (/app/sureflap_bridge.py).

Adds, for a Cat Flap Connect on newer firmware (paired from a newer Sure hub):
  * battery + flap clock from the 5 s check-ins (no hourly report on this firmware),
  * a "Last flap activity" sensor and share/sureflap/events.csv,
  * pet direction (in/out) from the movement record, calibrated once per session.

Some flaps never send the hourly battery/clock register report the upstream bridge waits for. Their 5 s check-in
(the ESP32 logs it as "HUB ... online 08...") carries the same values in clear text:

    08 <ctr> <flags> <battery adc> <hour> <minute> ...

This module loads the unmodified upstream bridge, wraps handle_stat_line(), and feeds
the check-in battery and clock into the bridge's own battery sensor and clock check.
No session key is needed, so the sensors work straight after pairing.
"""
import csv
import datetime
import importlib.util
import os
import re
import sys
import threading
import time

UPSTREAM = "/app/sureflap_bridge.py"
ONLINE_RE = re.compile(r"\bHUB .* online (08[0-9a-f]{10,})\s*$")
DATA_RE = re.compile(r"\bHUB .* data (01[0-9a-f]{8,})\s*$")
EVENT_GAP_S = 45  # data messages closer together than this belong to one event
# (a passage's follow-up message has been seen up to 21 s after the movement record)
EVENTS_CSV = os.environ.get("SUREFLAP_EVENTS_CSV", "/share/sureflap/events.csv")

# Battery percentage from the pack voltage, per cell chemistry and count. Points are
# (pack volts, %) under the flap's light load; linear between points.
BATTERY_TYPE = os.environ.get("SUREFLAP_BATTERY_TYPE", "alkaline").lower()
BATTERY_CURVES = {
    # alkaline: falls steadily over its life (1.50 -> 1.10 V per cell)
    "alkaline": [(4.40, 0), (4.60, 10), (4.88, 25), (5.20, 50), (5.60, 75), (6.00, 100)],
    # NiMH (e.g. Eneloop): flat ~1.2 V plateau, then a sharp drop (1.35 -> 1.10 V per cell)
    "nimh": [(4.40, 0), (4.48, 10), (4.72, 25), (4.84, 45), (4.96, 65), (5.12, 85), (5.40, 100)],
    # 5 x NiMH in series: same per-cell curve x5. 0% = 1.10 V/cell, below which NiMH cells
    # get over-discharged (the flap itself would keep running lower).
    "nimh_5": [(5.50, 0), (5.60, 10), (5.90, 25), (6.05, 45), (6.20, 65), (6.40, 85), (6.75, 100)],
}


def battery_pct(volts: float) -> int:
    pts = BATTERY_CURVES.get(BATTERY_TYPE, BATTERY_CURVES["alkaline"])
    if volts <= pts[0][0]:
        return 0
    for (v0, p0), (v1, p1) in zip(pts, pts[1:]):
        if volts <= v1:
            return round(p0 + (p1 - p0) * (volts - v0) / (v1 - v0))
    return 100
CSV_HEADER = ["time", "kind", "flap_clock", "session", "message_sizes", "message_counters",
              "checkin", "messages", "direction"]
_csv_lock = threading.Lock()



def _load_upstream(path: str = UPSTREAM):
    spec = importlib.util.spec_from_file_location("sureflap_bridge", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sureflap_bridge"] = mod
    spec.loader.exec_module(mod)
    return mod


def parse_checkin(b: bytes):
    """Return (flags, adc, 'HH:MM') from a check-in payload, or None."""
    if len(b) < 6 or b[0] != 0x08:
        return None
    flags, adc, hr, mn = b[2], b[3], b[4], b[5]
    if hr > 23 or mn > 59:
        return None
    return flags, adc, f"{hr:02d}:{mn:02d}"


def _on_checkin(self, b: bytes) -> None:
    parsed = parse_checkin(b)
    if not parsed:
        return
    flags, adc, clock = parsed
    if flags & 0x01:
        self._ci_raw = b.hex()
    # One update per flap-clock minute (check-ins arrive every ~5 s).
    last = getattr(self, "_ci_last", None)
    if last and last[0] == clock and abs(adc - last[1]) < 3:
        return
    self._ci_last = (clock, adc)

    t = time.strftime("%H:%M:%S")
    volts = round(2.1075 + adc * 0.0225, 2)
    pct = battery_pct(volts)
    prev = self.state.get("battery") or {}
    prev_adc = prev.get("adc")
    self.state["battery"] = {"volts": volts, "pct": pct, "adc": adc, "clock": clock, "time": t,
                             "source": "check-in"}
    if prev.get("volts") != volts or prev.get("clock") is None:
        self.log(f"CHECK-IN battery {volts:.2f}V ({pct}%, adc={adc}) flap clock={clock} flags={flags:02x}")
    if flags & 0x02 and not getattr(self, "_ci_clock_warned", False):
        self.log("CHECK-IN: flap reports its clock is not set (flags bit 1)")
        self._ci_clock_warned = True
    elif not flags & 0x02:
        self._ci_clock_warned = False

    if prev_adc is not None and prev.get("source") == "check-in" and adc - prev_adc >= 20:
        self.log(f"SETTINGS: battery change detected from check-in (adc {prev_adc} -> {adc})")
        self.resync_settings("battery change", force=True)
    else:
        self.check_flap_clock(clock, t[:5])
    self._save_state()
    self.push_battery_sensor()
    self.push_settings_sensor()


# --- Pet direction ------------------------------------------------------------
# On this flap firmware a passage starts with a "movement" record (38 B, or 69 B when two
# passages are batched). Within one session its bytes 25-31 are fixed and bytes 23 and 24
# differ by exactly one bit between "in" and "out" (confirmed on 7/7 labelled passages,
# 2026-12-09/10). The session key changes after a power cut, so each new session is
# calibrated once: automatically from where the pet was last seen (its first passage must
# go the other way), or from one labelled passage ("Last passage was in/out" buttons),
# which also corrects a wrong automatic guess.
DIR_SIG = slice(25, 32)
PASSAGE_LENS = (38, 69)


def _cal(self, session: str):
    return (self.state.get("dir_cal") or {}).get(session)


def direction_of(self, b: bytes):
    """'in' / 'out' for a movement record in a calibrated session, else None."""
    if len(b) < 32:
        return None
    cal = _cal(self, b[2:4].hex())
    if not cal or b[DIR_SIG].hex() != cal["sig"]:
        return None
    if (b[23], b[24]) == (cal["out23"], cal["out24"]):
        return "out"
    if (b[23], b[24]) == (cal["out23"] ^ 1, cal["out24"] ^ 1):
        return "in"
    return None


def classify(self, ev) -> str:
    if ev["dirs"]:
        return "pet passage"
    lens = ev["lengths"]
    if any(n in PASSAGE_LENS for n in lens):
        return "pet passage"
    if 57 in lens:
        return "status report"
    return "other"


def _emit_direction(self, direction: str, flap_clock) -> None:
    """Hand a decoded direction to the upstream bridge (pet sensor, last event, HA event)."""
    slot = next(iter(self.pets)) if len(self.pets) == 1 else None
    self._emit_pet(time.strftime("%H:%M:%S"), direction, slot, flap_clock or "")


def _set_cal(self, b: bytes, direction: str, auto: bool) -> str:
    """Store the calibration for b's session, given that movement record b went `direction`."""
    session = b[2:4].hex()
    flip = 0 if direction == "out" else 1
    self.state.setdefault("dir_cal", {})[session] = {
        "sig": b[DIR_SIG].hex(), "out23": b[23] ^ flip, "out24": b[24] ^ flip,
        "set": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "auto": auto,
    }
    self._save_state()
    _publish_cal_state(self)
    return session


def _redecode(self, ev) -> list:
    """Directions of an event's messages under the current calibration (retransmissions once)."""
    seen, dirs = set(), []
    for b in ev.get("bytes", []):
        d = direction_of(self, b)
        if d and b[1] not in seen:
            seen.add(b[1])
            dirs.append(d)
    ev["done_ctrs"] = seen
    return dirs


def _sole_pet(self):
    return next(iter(self.pets.values())) if len(self.pets) == 1 else None


def auto_calibrate(self, ev, b: bytes):
    """First passage of an uncalibrated session (e.g. after a battery change): the pet must
    be going the opposite way to where the bridge last saw it. Returns the direction or None."""
    if len(b) not in PASSAGE_LENS or len(ev["bytes"]) != 1:
        return None  # only an event's first message is the movement record
    # If the scrambling didn't actually change with the new session, an earlier
    # calibration's signature still matches: reuse it (no guess needed).
    for old_session, c in (self.state.get("dir_cal") or {}).items():
        if c.get("sig") == b[DIR_SIG].hex() and (b[23], b[24]) in (
                (c["out23"], c["out24"]), (c["out23"] ^ 1, c["out24"] ^ 1)):
            self.state["dir_cal"][b[2:4].hex()] = {**c, "reused_from": old_session}
            self._save_state()
            _publish_cal_state(self)
            self.log(f"DIRECTION: new session {b[2:4].hex()} uses the same scrambling as "
                     f"session {old_session}; reusing its calibration")
            return direction_of(self, b)
    pet = _sole_pet(self)
    where = (self.state.get("location") or {}).get(pet) if pet else None
    if where not in ("inside", "outside"):
        return None
    direction = "out" if where == "inside" else "in"
    session = _set_cal(self, b, direction, auto=True)
    self.log(f"DIRECTION: new session {session} auto-calibrated - {pet} was {where}, so this "
             f"passage is '{direction}'. If that's wrong, press 'Last passage was "
             f"{'in' if direction == 'out' else 'out'}'")
    return direction


def calibrate(self, direction: str) -> None:
    """Called from the 'Last passage was in/out' buttons; also corrects an auto-calibration."""
    ev = getattr(self, "_last_passage", None)
    first = next((b for b in (ev or {}).get("bytes", []) if len(b) in PASSAGE_LENS), None)
    if first is None:
        self.log("DIRECTION: no recent passage to calibrate from - wait for the cat, then press again")
        return
    session = _set_cal(self, first, direction, auto=False)
    self.log(f"DIRECTION: session {session} calibrated from the {time.strftime('%H:%M', time.localtime(ev['start']))} "
             f"passage ({direction}); later passages will be decoded automatically")
    old = list(ev["dirs"])
    ev["dirs"] = _redecode(self, ev) or [direction]
    if ev["dirs"] != old:
        if old:
            self.log(f"DIRECTION: corrected that passage from {', '.join(old)} to {', '.join(ev['dirs'])}")
        _emit_direction(self, ev["dirs"][-1], ev.get("flap_clock"))
        _publish_activity(self, ev)


def _write_event_row(self, ev) -> None:
    """Append one finished event to events.csv."""
    with _csv_lock:
        if ev.get("written"):
            return
        ev["written"] = True
        try:
            os.makedirs(os.path.dirname(EVENTS_CSV), exist_ok=True)
            new = not os.path.exists(EVENTS_CSV)
            with open(EVENTS_CSV, "a", newline="") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(CSV_HEADER)
                w.writerow([
                    datetime.datetime.fromtimestamp(ev["start"]).astimezone().isoformat(timespec="seconds"),
                    ev["kind"], ev.get("flap_clock") or "", ev.get("session") or "",
                    " ".join(map(str, ev["lengths"])), " ".join(ev["seqs"]),
                    ev.get("checkin") or "", " ".join(ev["raw"]),
                    ", ".join(ev["dirs"]) + (" (decoded)" if ev["dirs"] else ""),
                ])
        except Exception as e:
            self.log(f"EVENTS file error: {e}")


def _schedule_write(self, ev) -> None:
    t = ev.get("timer")
    if t:
        t.cancel()
    ev["timer"] = threading.Timer(EVENT_GAP_S, _write_event_row, args=(self, ev))
    ev["timer"].daemon = True
    ev["timer"].start()


def _publish_activity(self, ev) -> None:
    ts = datetime.datetime.fromtimestamp(ev["start"]).astimezone().isoformat(timespec="seconds")
    attrs = {
        "kind": ev["kind"],
        "direction": ", ".join(ev["dirs"]) or None,
        "direction_calibrated": bool(_cal(self, ev.get("session") or "")),
        "direction_auto_calibrated": bool((_cal(self, ev.get("session") or "") or {}).get("auto")),
        "message_sizes": ev["lengths"],
        "message_counters": ev["seqs"],
        "flap_clock": ev.get("flap_clock"),
        "session": ev.get("session"),
        # raw (still scrambled) messages, kept in HA history for later decoding work
        "messages": ev["raw"],
        "checkin": ev.get("checkin"),
        "events_since_start": getattr(self, "_act_count", 0),
    }
    self._mqtt_pub("activity/state", ts, retain=True)
    self._mqtt_pub("activity/attrs", attrs, retain=True)


def _on_data(self, b: bytes) -> None:
    """Group data messages into events, decode direction, publish 'Last flap activity'."""
    now = time.time()
    ev = getattr(self, "_act", None)
    if not ev or now - ev["last"] > EVENT_GAP_S:
        if ev:
            if ev.get("timer"):
                ev["timer"].cancel()
            _write_event_row(self, ev)  # previous event is complete
        ev = {"start": now, "last": now, "lengths": [], "seqs": [], "raw": [], "bytes": [],
              "dirs": [], "done_ctrs": set(), "kind": None}
        self._act = ev
        self._act_count = getattr(self, "_act_count", 0) + 1
    ev["last"] = now
    ev["lengths"].append(len(b))
    ev["seqs"].append(f"{b[1]:02x}")
    ev["raw"].append(b.hex())
    ev["bytes"].append(b)
    flap_clock = (getattr(self, "_ci_last", None) or (None,))[0]
    ev["flap_clock"] = flap_clock
    ev["session"] = b[2:4].hex()
    ev["checkin"] = getattr(self, "_ci_raw", None)

    direction = direction_of(self, b)
    if direction is None and not _cal(self, ev["session"]):
        direction = auto_calibrate(self, ev, b)
    if direction and b[1] in ev["done_ctrs"]:  # retransmission: same counter, already handled
        direction = None
    if direction:
        ev["done_ctrs"].add(b[1])
        ev["dirs"].append(direction)
        _emit_direction(self, direction, flap_clock)

    kind = classify(self, ev)
    t = time.strftime("%H:%M:%S", time.localtime(ev["start"]))
    if kind != ev["kind"] or direction:
        if kind == "pet passage" and ev["dirs"]:
            detail = "direction " + ", ".join(ev["dirs"])
        elif kind == "pet passage":
            detail = (f"direction unknown - session {ev['session']} not calibrated yet: "
                      "press 'Last passage was in' or 'Last passage was out'")
        else:
            detail = f"message sizes {', '.join(map(str, ev['lengths']))}"
        self.log(f"ACTIVITY {t} {kind} ({detail}; flap clock {flap_clock})")
    ev["kind"] = kind
    if kind == "pet passage":
        self._last_passage = ev
    _schedule_write(self, ev)
    _publish_activity(self, ev)


def _publish_cal_state(self) -> None:
    cal = (self.state.get("dir_cal") or {})
    self._mqtt_pub("direction_cal/state", ", ".join(sorted(cal)) or "none", retain=True)


def _publish_activity_discovery(self) -> None:
    client = getattr(self, "mqtt_client", None)
    if not client:
        return
    dp, p = self.mqtt_discovery_prefix, self.mqtt_prefix
    dev = {"identifiers": ["sureflap_esp32_hub"]}
    avail = {"availability_topic": f"{p}/status", "payload_available": "online",
             "payload_not_available": "offline"}
    self._mqtt_pub(f"{dp}/sensor/sureflap_last_activity/config", {
        "name": "Last flap activity", "unique_id": "sureflap_catflap_last_activity",
        "default_entity_id": "sensor.catflap_last_activity", "device_class": "timestamp",
        "state_topic": f"{p}/activity/state", "json_attributes_topic": f"{p}/activity/attrs",
        "icon": "mdi:cat", "device": dev, **avail}, retain=True)
    self._mqtt_pub(f"{dp}/sensor/sureflap_battery_level/config", {
        "name": "Battery level", "unique_id": "sureflap_catflap_battery_level",
        "default_entity_id": "sensor.catflap_battery_level", "device_class": "battery",
        "unit_of_measurement": "%", "state_class": "measurement",
        "state_topic": f"{p}/battery/attrs", "value_template": "{{ value_json.battery_pct }}",
        "device": dev, **avail}, retain=True)
    for d in ("in", "out"):
        self._mqtt_pub(f"{dp}/button/sureflap_last_passage_{d}/config", {
            "name": f"Last passage was {d}", "unique_id": f"sureflap_catflap_last_passage_{d}",
            "default_entity_id": f"button.catflap_last_passage_{d}",
            "command_topic": f"{p}/direction_cal/set", "payload_press": d,
            "icon": "mdi:import" if d == "in" else "mdi:export",
            "entity_category": "config", "device": dev, **avail}, retain=True)
    topic = f"{p}/direction_cal/set"
    if not getattr(self, "_cal_subscribed", False):
        def on_cal(c, userdata, msg):
            d = msg.payload.decode("utf-8", errors="replace").strip().lower()
            if d in ("in", "out"):
                try:
                    calibrate(self, d)
                except Exception as e:
                    self.log(f"DIRECTION calibration error: {e}")
        client.message_callback_add(topic, on_cal)
        self._cal_subscribed = True
    client.subscribe(topic, qos=1)
    _publish_cal_state(self)


def install(mod) -> None:
    cls = mod.SureFlapBridge
    orig = cls.handle_stat_line

    def handle_stat_line(self, line: str) -> None:
        orig(self, line)
        try:  # never let the extension break the bridge
            m = ONLINE_RE.search(line)
            if m:
                _on_checkin(self, bytes.fromhex(m.group(1)))
                return
            m = DATA_RE.search(line)
            if m:
                b = bytes.fromhex(m.group(1))
                # the ESP32 logs each message twice; skip exact repeats within 2 s
                last = getattr(self, "_data_last", (None, 0.0))
                if last[0] == b and time.time() - last[1] < 2:
                    return
                self._data_last = (b, time.time())
                _on_data(self, b)
        except Exception as e:
            self.log(f"EXTENSION error: {e}")

    cls.handle_stat_line = handle_stat_line

    orig_batt = cls.push_battery_sensor

    def push_battery_sensor(self) -> None:
        batt = self.state.get("battery")
        if batt and isinstance(batt.get("volts"), (int, float)):
            batt["pct"] = battery_pct(batt["volts"])
        orig_batt(self)

    cls.push_battery_sensor = push_battery_sensor

    orig_disc = cls._publish_mqtt_discovery

    def _publish_mqtt_discovery(self) -> None:
        orig_disc(self)
        _publish_activity_discovery(self)

    cls._publish_mqtt_discovery = _publish_mqtt_discovery


if __name__ == "__main__":
    upstream = _load_upstream()
    install(upstream)
    upstream.main()
