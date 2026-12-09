#!/usr/bin/env python3
"""Add-on extension for the upstream SureFlap bridge (/app/sureflap_bridge.py).

Some flaps (seen on a Cat Flap Connect paired from a newer Sure hub) never send the
hourly battery/clock register report the upstream bridge waits for. Their 5 s check-in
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
EVENT_GAP_S = 20  # data messages closer together than this belong to one event
EVENTS_CSV = os.environ.get("SUREFLAP_EVENTS_CSV", "/share/sureflap/events.csv")
CSV_HEADER = ["time", "kind", "flap_clock", "session", "message_sizes", "message_counters",
              "checkin", "messages", "direction"]
_csv_lock = threading.Lock()

# Message sizes seen from a Cat Flap Connect on newer firmware (2026-12-09):
#   38 B (sent twice, ~5 s apart) = pet passage;  57 B = battery/status report.
KIND_BY_LEN = {38: "pet passage", 57: "status report"}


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
    pct = max(0, min(100, round((volts - 4.4) / 1.6 * 100)))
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


def classify(lengths) -> str:
    for n in lengths:
        if KIND_BY_LEN.get(n) == "pet passage":
            return "pet passage"
    for n in lengths:
        if n in KIND_BY_LEN:
            return KIND_BY_LEN[n]
    return "other"


def _write_event_row(self, ev) -> None:
    """Append one finished event to events.csv (direction left blank for the user)."""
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
                    ev.get("checkin") or "", " ".join(ev["raw"]), "",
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


def _on_data(self, b: bytes) -> None:
    """Group data messages into activity events and publish 'Last flap activity'."""
    now = time.time()
    ev = getattr(self, "_act", None)
    if not ev or now - ev["last"] > EVENT_GAP_S:
        if ev:
            if ev.get("timer"):
                ev["timer"].cancel()
            _write_event_row(self, ev)  # previous event is complete
        ev = {"start": now, "last": now, "lengths": [], "seqs": [], "raw": [], "kind": None}
        self._act = ev
        self._act_count = getattr(self, "_act_count", 0) + 1
    ev["last"] = now
    ev["lengths"].append(len(b))
    ev["seqs"].append(f"{b[1]:02x}")
    ev["raw"].append(b.hex())
    kind = classify(ev["lengths"])
    flap_clock = (getattr(self, "_ci_last", None) or (None,))[0]
    t = time.strftime("%H:%M:%S", time.localtime(ev["start"]))
    if kind != ev["kind"]:
        self.log(f"ACTIVITY {t} {kind} (message sizes {', '.join(map(str, ev['lengths']))}; "
                 f"flap clock {flap_clock})")
    ev["kind"] = kind
    ev["flap_clock"] = flap_clock
    ev["session"] = b[2:4].hex()
    ev["checkin"] = getattr(self, "_ci_raw", None)
    _schedule_write(self, ev)
    ts = datetime.datetime.fromtimestamp(ev["start"]).astimezone().isoformat(timespec="seconds")
    attrs = {
        "kind": kind,
        "message_sizes": ev["lengths"],
        "message_counters": ev["seqs"],
        "flap_clock": flap_clock,
        "session": b[2:4].hex(),
        # raw (still scrambled) messages, kept in HA history for later decoding work
        "messages": ev["raw"],
        "checkin": getattr(self, "_ci_raw", None),
        "events_since_start": self._act_count,
    }
    self._mqtt_pub("activity/state", ts, retain=True)
    self._mqtt_pub("activity/attrs", attrs, retain=True)


def _publish_activity_discovery(self) -> None:
    if not getattr(self, "mqtt_client", None):
        return
    dp, p = self.mqtt_discovery_prefix, self.mqtt_prefix
    cfg = {
        "name": "Last flap activity",
        "unique_id": "sureflap_catflap_last_activity",
        "default_entity_id": "sensor.catflap_last_activity",
        "device_class": "timestamp",
        "state_topic": f"{p}/activity/state",
        "json_attributes_topic": f"{p}/activity/attrs",
        "icon": "mdi:cat",
        "device": {"identifiers": ["sureflap_esp32_hub"]},
        "availability_topic": f"{p}/status",
        "payload_available": "online",
        "payload_not_available": "offline",
    }
    self._mqtt_pub(f"{dp}/sensor/sureflap_last_activity/config", cfg, retain=True)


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

    orig_disc = cls._publish_mqtt_discovery

    def _publish_mqtt_discovery(self) -> None:
        orig_disc(self)
        _publish_activity_discovery(self)

    cls._publish_mqtt_discovery = _publish_mqtt_discovery


if __name__ == "__main__":
    upstream = _load_upstream()
    install(upstream)
    upstream.main()
