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
# On this flap firmware a passage produces a "movement" record and a "follow-up" record
# (38 B each, or 69 B when batched). Each session scrambles them with its own key, but the
# key is the same for both records, so XOR-ing the two cancels it and leaves the plaintext
# difference, which is the same in every session:
#   bytes 25-31: movement ^ follow-up = 39 59 75 54 42 ee 01  (identifies the pair)
#   bytes 23, 24: movement ^ follow-up = 03 03 for "in", 02 02 for "out"
# Found in session 8768 (34 passages, 7 confirmed on camera) and session c08c (after a
# power cut, 2026-12-11). So no calibration is needed: a passage is decoded as soon as the
# session's follow-up record has been seen once (normally in the same passage).
# The movement record is the one whose bytes 23/24 change between passages; until that
# has been seen, the first record of each passage is assumed to be the movement record.
# The "Last passage was in/out" buttons correct a passage, and if a decoded passage was
# wrong they flip the in/out rule for good (state["dir_invert"]).
DIR_SIG = slice(25, 32)
PASSAGE_LENS = (38, 69)
PAIR_SIG_XOR = bytes.fromhex("39597554" "42ee01")
XOR_DIR = {3: "in", 2: "out"}


def _flip(d):
    return {"in": "out", "out": "in"}.get(d, d)


def _refs(self, session: str) -> dict:
    """sig hex -> distinct [b23, b24] values seen for that record type in this session."""
    return self.state.setdefault("dir_refs", {}).setdefault(session, {})


def _move_sig(refs: dict):
    """The movement record type: the one whose bytes 23/24 have toggled (an in and an out)."""
    for sig, vals in refs.items():
        if any(a[0] ^ b[0] == 1 and a[1] ^ b[1] == 1 for a in vals for b in vals):
            return sig
    return None


def _pair_dir(self, sig_a: str, va, sig_b: str, vb):
    if sig_a == sig_b:
        return None
    if bytes(x ^ y for x, y in zip(bytes.fromhex(sig_a), bytes.fromhex(sig_b))) != PAIR_SIG_XOR:
        return None
    x23, x24 = va[0] ^ vb[0], va[1] ^ vb[1]
    if x23 != x24 or x23 not in XOR_DIR:
        return None
    d = XOR_DIR[x23]
    return _flip(d) if self.state.get("dir_invert") else d


def session_ready(self, session: str) -> bool:
    """True once this session's records can be decoded (a movement/follow-up pair seen)."""
    refs = (self.state.get("dir_refs") or {}).get(session) or {}
    sigs = list(refs)
    return any(bytes(x ^ y for x, y in zip(bytes.fromhex(a), bytes.fromhex(b))) == PAIR_SIG_XOR
               for i, a in enumerate(sigs) for b in sigs[i + 1:])


def decode_direction(self, ev, b: bytes):
    """'in' / 'out' for the movement record b, or None (follow-up, other record, or no
    reference yet). Also remembers b as a reference for later passages."""
    if len(b) not in PASSAGE_LENS:
        return None
    session, sig, val = b[2:4].hex(), b[DIR_SIG].hex(), [b[23], b[24]]
    refs = _refs(self, session)
    vals = refs.setdefault(sig, [])
    if val not in vals:
        vals.append(val)
        del vals[:-4]
    move = _move_sig(refs)
    if move and sig != move:
        return None  # follow-up (or another record type)
    earlier = [x for x in ev["bytes"][:-1] if len(x) in PASSAGE_LENS and x[2:4] == b[2:4]]
    if not move:
        # movement record not identified yet: if an earlier record in this passage has a
        # different type and already gave the direction, b is its follow-up
        if any(x[DIR_SIG].hex() != sig and x[1] in ev["done_ctrs"] for x in earlier):
            return None
    # partner: the other record type, from this passage first, else remembered
    partners = [(x[DIR_SIG].hex(), [x[23], x[24]]) for x in earlier if x[DIR_SIG].hex() != sig]
    partners += [(s, v) for s, vs in refs.items() if s != sig for v in vs[-1:]]
    for s, v in partners:
        d = _pair_dir(self, sig, val, s, v)
        if d:
            return d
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


def calibrate(self, direction: str) -> None:
    """'Last passage was in/out' buttons: set or correct the most recent passage."""
    ev = getattr(self, "_last_passage", None)
    if not ev:
        self.log("DIRECTION: no recent passage to correct - wait for the cat, then press again")
        return
    old = list(ev["dirs"])
    when = time.strftime('%H:%M', time.localtime(ev['start']))
    if old and old[-1] == direction:
        self.log(f"DIRECTION: the {when} passage is already '{direction}' - nothing to change")
        return
    if old and old[-1] == _flip(direction) and ev.get("decoded"):
        # decoding gave the opposite answer: flip the rule for all passages from now on
        self.state["dir_invert"] = not self.state.get("dir_invert", False)
        self._save_state()
        self.log(f"DIRECTION: the {when} passage was decoded as '{old[-1]}' but was '{direction}'; "
                 f"in/out rule flipped for future passages")
        ev["dirs"] = [_flip(d) for d in old]
    else:
        self.log(f"DIRECTION: the {when} passage set to '{direction}'")
        ev["dirs"] = old[:-1] + [direction] if old else [direction]
    _emit_direction(self, ev["dirs"][-1], ev.get("flap_clock"))
    ev["corrected"] = True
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
                    ", ".join(ev["dirs"]) + (" (corrected)" if ev.get("corrected") else
                                             " (decoded)" if ev["dirs"] else ""),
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
        # kept under the old name for the status card: True once this session can be decoded
        "direction_calibrated": session_ready(self, ev.get("session") or ""),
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

    direction = None
    if b[1] not in ev["done_ctrs"] and b.hex() not in ev["raw"][:-1]:  # skip retransmissions
        direction = decode_direction(self, ev, b)
    if direction:
        ev["done_ctrs"].add(b[1])
        ev["dirs"].append(direction)
        ev["decoded"] = True
        self._save_state()
        _emit_direction(self, direction, flap_clock)

    kind = classify(self, ev)
    t = time.strftime("%H:%M:%S", time.localtime(ev["start"]))
    if kind != ev["kind"] or direction:
        if kind == "pet passage" and ev["dirs"]:
            detail = "direction " + ", ".join(ev["dirs"])
        elif kind == "pet passage":
            detail = (f"direction not decoded yet - new session {ev['session']}, it will be "
                      "from the next passage (or press 'Last passage was in/out')")
        else:
            detail = f"message sizes {', '.join(map(str, ev['lengths']))}"
        self.log(f"ACTIVITY {t} {kind} ({detail}; flap clock {flap_clock})")
    ev["kind"] = kind
    if kind == "pet passage":
        self._last_passage = ev
    _schedule_write(self, ev)
    _publish_activity(self, ev)


def _publish_cal_state(self) -> None:
    ready = [s for s in (self.state.get("dir_refs") or {}) if session_ready(self, s)]
    self._mqtt_pub("direction_cal/state", ", ".join(sorted(ready)) or "none", retain=True)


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

    orig_note_ip = cls.note_esp_ip

    def note_esp_ip(self, src_ip: str) -> None:
        # Upstream keeps the first IP it ever saw. Follow the ESP32 if its address changes,
        # unless the esp32_ip option pins it.
        if (src_ip and self.esp_ip and src_ip != self.esp_ip
                and not getattr(self, "_esp_ip_pinned", False)):
            self.log(f"ESP32-C5 IP changed: {self.esp_ip} -> {src_ip}")
            self.esp_ip = ""
        orig_note_ip(self, src_ip)

    cls.note_esp_ip = note_esp_ip

    orig_init = cls.__init__

    def __init__(self, cfg, *a, **k):
        orig_init(self, cfg, *a, **k)
        self._esp_ip_pinned = bool(cfg.get("esp32_ip"))

    cls.__init__ = __init__

    orig_disc = cls._publish_mqtt_discovery

    def _publish_mqtt_discovery(self) -> None:
        orig_disc(self)
        _publish_activity_discovery(self)

    cls._publish_mqtt_discovery = _publish_mqtt_discovery


if __name__ == "__main__":
    upstream = _load_upstream()
    install(upstream)
    upstream.main()
