#!/usr/bin/env python3
"""Home Assistant add-on entry point for the SureFlap ESP32-C5 bridge.

Turns the add-on options (/data/options.json) and the Supervisor's MQTT
service details into the bridge's config.json, optionally flashes the ESP32
over USB, then runs the upstream bridge and restarts it if it exits.
"""
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request

OPTIONS = "/data/options.json"
CONFIG = "/data/config.json"
BRIDGE = "/bridge_ext.py"  # upstream /app/sureflap_bridge.py + check-in battery/clock extension
FIRMWARE = "/app/firmware/sureflap_hub_merged.bin"
FLASHED_MARKER = "/data/.flashed_firmware"
WEB_PORT = 8000
CAPTURE_DIR = "/share/sureflap"


def log(msg: str) -> None:
    print(f"[addon] {msg}", flush=True)


def supervisor_mqtt() -> dict:
    """MQTT broker details from the Supervisor (Mosquitto add-on)."""
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return {}
    req = urllib.request.Request(
        "http://supervisor/services/mqtt",
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r).get("data", {}) or {}
    except Exception as e:  # noqa: BLE001
        log(f"Could not read MQTT service from Supervisor: {e}")
        return {}


def resolvable(host: str) -> bool:
    try:
        socket.getaddrinfo(host, None)
        return True
    except OSError:
        return False


def supervisor_mqtt_with_retry(opts: dict) -> dict:
    """The Supervisor can briefly return no MQTT login (e.g. while Mosquitto restarts).
    Without one the broker refuses us ("null username"), so wait for it."""
    if opts.get("mqtt_username"):
        return supervisor_mqtt()
    for attempt in range(12):
        svc = supervisor_mqtt()
        if svc.get("username"):
            return svc
        log(f"No MQTT login from the Supervisor yet (attempt {attempt + 1}/12); "
            "is the Mosquitto broker add-on running? Retrying in 10 s")
        time.sleep(10)
    log("ERROR: still no MQTT login from the Supervisor. Restart the Mosquitto broker add-on "
        "and then this add-on, or set mqtt_username / mqtt_password (a Home Assistant user) "
        "in this add-on's options.")
    return svc


def build_config(opts: dict) -> dict:
    svc = supervisor_mqtt_with_retry(opts)
    host = opts.get("mqtt_host") or svc.get("host") or "127.0.0.1"
    # This add-on runs on the host network, where Supervisor's internal names
    # (e.g. core-mosquitto) may not resolve. Mosquitto also listens on the
    # host itself, so fall back to that.
    if not resolvable(host):
        log(f"MQTT host '{host}' does not resolve from the host network; using 127.0.0.1")
        host = "127.0.0.1"

    cfg = {
        "esp32_ctrl_port": 17755,
        "zep_listen_port": 17754,
        "stat_listen_port": 17756,
        "state_file": "/data/state.json",
        "log_file": "",
        "pcap_file": opts.get("_pcap_path", ""),
        "mqtt": {
            "enabled": True,
            "host": host,
            "port": int(opts.get("mqtt_port") or svc.get("port") or 1883),
            "username": opts.get("mqtt_username") or svc.get("username", ""),
            "password": opts.get("mqtt_password") or svc.get("password", ""),
            "topic_prefix": "sureflap",
            "discovery_prefix": "homeassistant",
        },
        # REST polling of HA is not used: everything goes through MQTT.
        "home_assistant": {"url": "", "token": ""},
        "pets": {str(p["slot"]): p["name"] for p in opts.get("pets", [])},
        "toggle_on_in": bool(opts.get("toggle_on_in", True)),
        "curfew_fallback": {
            "lock_time": opts.get("curfew_lock", "18:30"),
            "unlock_time": opts.get("curfew_unlock", "06:00"),
        },
        "enforce_curfew": bool(opts.get("enforce_curfew", False)),
        "keep_clock_synced": bool(opts.get("keep_clock_synced", True)),
        "clock_tolerance_min": 5,
        "daily_clock_sync": "03:30",
        "ota_enabled": bool(opts.get("web_server", True)),
        "ota_port": WEB_PORT,
        "ota_dir": "/data/ota",
        "firmware_dir": "/app/firmware",
    }
    if opts.get("esp32_ip"):
        cfg["esp32_ip"] = opts["esp32_ip"]
    if opts.get("bridge_ip"):
        cfg["bridge_ip"] = opts["bridge_ip"]
    return cfg


def firmware_version() -> str:
    try:
        with open("/app/firmware/ver.txt") as f:
            return f.read().strip()
    except OSError:
        return "unknown"


def maybe_flash(opts: dict) -> None:
    if not opts.get("flash_esp32"):
        return
    port = opts.get("serial_port")
    if not port:
        log("flash_esp32 is on but no serial_port is set; skipping flash.")
        return
    version = firmware_version()
    marker = f"{port}|{version}"
    try:
        with open(FLASHED_MARKER) as f:
            if f.read().strip() == marker:
                log(f"Firmware {version} already flashed to {port}; skipping. "
                    "Turn flash_esp32 off now that the ESP32 is set up.")
                return
    except OSError:
        pass
    log(f"Flashing ESP32-C5 on {port} with firmware {version} ...")
    rc = subprocess.call([
        sys.executable, "-m", "esptool", "--chip", "esp32c5", "--port", port,
        "write_flash", "0x0", FIRMWARE,
    ])
    if rc == 0:
        with open(FLASHED_MARKER, "w") as f:
            f.write(marker)
        log("Flash complete. Unplug the ESP32, power it near the cat flap, then join the "
            "'SureFlap-Hub-Setup' Wi-Fi to configure it (see the add-on Documentation tab).")
    else:
        log(f"esptool failed (exit {rc}). Hold BOOT while plugging in the board and retry.")


# --- Radio capture -----------------------------------------------------------
FRAME_TYPES = {0: "beacon", 1: "data", 2: "ack", 3: "command"}


def parse_mac_header(frame: bytes):
    """Return (type, src_pan, src_addr, dst_pan, dst_addr) of an 802.15.4 frame.

    Addresses are hex strings in the byte order they appear in the frame, which
    is the order the firmware's HUB_EUI64_INIT uses.
    """
    if len(frame) < 3:
        return None
    fcf = frame[0] | (frame[1] << 8)
    ftype = fcf & 7
    panc = (fcf >> 6) & 1
    dam = (fcf >> 10) & 3
    sam = (fcf >> 14) & 3
    o = 3
    dst_pan = dst = src_pan = src = None
    if dam:
        if o + 2 > len(frame):
            return None
        dst_pan = frame[o] | (frame[o + 1] << 8)
        o += 2
        n = 2 if dam == 2 else 8
        dst = frame[o:o + n].hex(":")
        o += n
    if sam:
        if not (panc and dam):
            if o + 2 > len(frame):
                return None
            src_pan = frame[o] | (frame[o + 1] << 8)
            o += 2
        else:
            src_pan = dst_pan
        n = 2 if sam == 2 else 8
        if o + n > len(frame):
            return None
        src = frame[o:o + n].hex(":")
    return FRAME_TYPES.get(ftype, f"type{ftype}"), src_pan, src, dst_pan, dst


def watch_capture(path: str) -> None:
    """Follow the bridge's pcap file and log each new radio address seen."""
    seen = set()
    pos = 24  # skip pcap global header
    while True:
        try:
            with open(path, "rb") as f:
                f.seek(pos)
                while True:
                    hdr = f.read(16)
                    if len(hdr) < 16:
                        break
                    _, _, incl, _ = struct.unpack("<IIII", hdr)
                    frame = f.read(incl)
                    if len(frame) < incl:
                        break
                    pos = f.tell()
                    info = parse_mac_header(frame)
                    if not info:
                        continue
                    ftype, src_pan, src, dst_pan, dst = info
                    key = (ftype, src_pan, src)
                    if src and key not in seen:
                        seen.add(key)
                        pan = f"0x{src_pan:04x}" if src_pan is not None else "?"
                        to = f" -> {dst} (PAN 0x{dst_pan:04x})" if dst else ""
                        log(f"CAPTURE new {ftype} frame from {src} (PAN {pan}){to}; "
                            f"raw: {frame[:40].hex()}")
        except FileNotFoundError:
            pass
        except Exception as e:  # noqa: BLE001
            log(f"capture watcher error: {e}")
        time.sleep(1)


def setup_capture(opts: dict) -> None:
    if not opts.get("capture"):
        return
    os.makedirs(CAPTURE_DIR, exist_ok=True)
    path = os.path.join(CAPTURE_DIR, time.strftime("capture-%Y%m%d-%H%M%S.pcap"))
    opts["_pcap_path"] = path
    log(f"Radio capture ON: saving to {path} (Samba/SSH: share/sureflap). "
        "New radio addresses will be logged with a CAPTURE prefix.")
    threading.Thread(target=watch_capture, args=(path,), daemon=True).start()



# --- Channel scan ------------------------------------------------------------
SCAN_COMMANDS = ["kb 5 1", "kb 6 0", "kb 8 1", "hop 3000"]
# listen-only, radio always on, promiscuous (SNIFF firmware only; ignored otherwise), hop every 3 s


def esp32_ip(opts: dict) -> str:
    if opts.get("esp32_ip"):
        return opts["esp32_ip"]
    try:
        with open("/data/state.json") as f:
            return json.load(f).get("esp32_ip", "")
    except (OSError, ValueError):
        return ""


def scan_loop(opts: dict) -> None:
    """Send scan and/or custom commands to the ESP32 every 60 s (re-sent in case it reboots)."""
    commands = (SCAN_COMMANDS if opts.get("scan") else []) + list(opts.get("esp32_commands") or [])
    announced = False
    while True:
        ip = esp32_ip(opts)
        if ip:
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                for cmd in commands:
                    s.sendto(cmd.encode(), (ip, 17755))
                    time.sleep(0.2)
                s.close()
                if not announced and opts.get("esp32_commands"):
                    log(f"Sending to ESP32 {ip} every 60 s: {opts['esp32_commands']}")
                if not announced and opts.get("scan"):
                    log(f"Channel scan ON: ESP32 {ip} is listen-only and hopping channels 11-26 "
                        "(3 s each). Per-channel counts appear in the STAT lines. Turn 'scan' off and "
                        "unplug/replug the ESP32 to return to normal.")
                announced = True
            except OSError as e:
                log(f"scan: could not reach ESP32 at {ip}: {e}")
        time.sleep(60)


def setup_scan(opts: dict) -> None:
    if opts.get("scan") or opts.get("esp32_commands"):
        threading.Thread(target=scan_loop, args=(opts,), daemon=True).start()


def main() -> None:
    with open(OPTIONS) as f:
        opts = json.load(f)

    if opts.get("timezone"):
        os.environ["TZ"] = opts["timezone"]
    tz = os.environ.get("TZ", "")
    if not tz:
        log("WARNING: no timezone set. Set the 'timezone' option (e.g. Europe/London); "
            "the bridge needs local time to match the flap's clock.")
    else:
        log(f"Timezone: {tz}")

    setup_capture(opts)
    cfg = build_config(opts)
    with open(CONFIG, "w") as f:
        json.dump(cfg, f, indent=2)
    os.chmod(CONFIG, 0o600)
    mq = cfg["mqtt"]
    log(f"MQTT: {mq['host']}:{mq['port']} user={'(set)' if mq['username'] else '(none)'}; "
        f"pets: {cfg['pets'] or '(none configured)'}; firmware: {firmware_version()}; "
        f"battery type: {opts.get('battery_type', 'alkaline (default, option not saved)')}; "
        f"web page: {'on, port ' + str(WEB_PORT) if opts.get('web_server', True) else 'off'}")

    maybe_flash(opts)
    setup_scan(opts)

    delay = 5
    while True:
        started = time.time()
        os.environ["SUREFLAP_BATTERY_TYPE"] = str(opts.get("battery_type", "alkaline"))
        rc = subprocess.call([sys.executable, "-u", BRIDGE, "-c", CONFIG])
        if time.time() - started > 300:
            delay = 5
        log(f"Bridge exited with code {rc}; restarting in {delay}s")
        time.sleep(delay)
        delay = min(delay * 2, 120)


if __name__ == "__main__":
    main()
