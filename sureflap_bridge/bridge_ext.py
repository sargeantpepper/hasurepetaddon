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
import importlib.util
import re
import sys
import time

UPSTREAM = "/app/sureflap_bridge.py"
ONLINE_RE = re.compile(r"\bHUB .* online (08[0-9a-f]{10,})\s*$")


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


def install(mod) -> None:
    cls = mod.SureFlapBridge
    orig = cls.handle_stat_line

    def handle_stat_line(self, line: str) -> None:
        orig(self, line)
        m = ONLINE_RE.search(line)
        if not m:
            return
        try:
            _on_checkin(self, bytes.fromhex(m.group(1)))
        except Exception as e:  # never let the extension break the bridge
            self.log(f"CHECK-IN parse error: {e}")

    cls.handle_stat_line = handle_stat_line


if __name__ == "__main__":
    upstream = _load_upstream()
    install(upstream)
    upstream.main()
