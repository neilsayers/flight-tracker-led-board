"""Wi-Fi setup hotspot, for boards that can't join a network (new owner, new router, wrong password).

A small root service (`python -m flightboard.wifi`) watches the connection. If the board has no Wi-Fi for a minute
or so, it starts its own network ("FlightBoard-XXXX"). The owner joins it with a phone, a setup page opens by itself
(captive portal), they pick their home Wi-Fi and type the password, and the board joins it and drops the hotspot.

The web server and the display never touch NetworkManager for this. They talk to the service through small files
in RUN_DIR (/run/flightboard, wiped on reboot):
  state.json  written by the service: what mode it is in, and what to show on the LED screen
  scan.json   written by the service: nearby networks, scanned before the hotspot starts (a single radio can't
              scan and host a hotspot at once)
  join.json   written by the web server: the network the owner picked
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger("flightboard.wifi")

RUN_DIR = Path(os.environ.get("FLIGHTBOARD_RUN", "/run/flightboard"))
IFACE = os.environ.get("FLIGHTBOARD_WIFI_IFACE", "wlan0")
AP_CON = "flightboard-setup"
AP_PASSWORD = "flightboard"
AP_ADDRESS = "10.42.0.1"          # NetworkManager's default for "shared" connections

BOOT_GRACE_SECS = 90              # on boot, give saved networks this long to connect before starting the hotspot
LOST_GRACE_SECS = 60              # same, when a working connection drops
NO_NETWORKS_GRACE_SECS = 15       # nothing saved at all (a brand-new board): don't wait long
RETRY_EVERY_SECS = 180            # while the hotspot is up and nobody is using it, try the saved networks again
RETRY_WAIT_SECS = 40
JOIN_WAIT_SECS = 40
POLL_SECS = 5

AP_MODES = ("ap", "joining")      # modes in which the setup page takes over


# ---- files shared with the web server and the display ------------------------------------------------------

def _read(name: str) -> Optional[dict]:
    try:
        return json.loads((RUN_DIR / name).read_text())
    except (OSError, ValueError):
        return None


def _write(name: str, obj: dict) -> None:
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    tmp = RUN_DIR / (name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)   # join.json holds a Wi-Fi password
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, RUN_DIR / name)


def read_state() -> dict:
    return _read("state.json") or {"mode": "client"}


def setup_active() -> bool:
    """True while the hotspot is up or being switched, i.e. while the setup page should take over."""
    return read_state().get("mode") in AP_MODES


def read_scan() -> list:
    return (_read("scan.json") or {}).get("networks", [])


def request_join(ssid: str, password: str, hidden: bool = False) -> None:
    _write("join.json", {"ssid": ssid, "password": password, "hidden": bool(hidden)})


def take_join_request() -> Optional[dict]:
    req = _read("join.json")
    if req is not None:
        try:
            (RUN_DIR / "join.json").unlink()
        except OSError:
            pass
    return req if req and req.get("ssid") else None


def valid_credentials(ssid: str, password: str) -> Optional[str]:
    """None if fine, otherwise a message for the owner."""
    if not 1 <= len(ssid) <= 32:
        return "Pick a network, or type its name (up to 32 characters)."
    if password and not 8 <= len(password) <= 63:
        return "Wi-Fi passwords are 8 to 63 characters. Check yours and try again."
    return None


def lines_for_display(state: dict) -> Optional[list]:
    """What the LED screen should say during setup, or None when the board should carry on as normal."""
    mode = state.get("mode")
    if mode == "joining":
        return ["Wi-Fi setup", "Joining", state.get("target") or "your Wi-Fi", "Please wait..."]
    if mode == "ap":
        head = "Couldn't join Wi-Fi" if state.get("error") else "Wi-Fi setup"
        return [head, "Join this Wi-Fi:", state.get("ap_ssid", ""), "Password:", state.get("ap_password", "")]
    return None


# ---- NetworkManager ------------------------------------------------------------------------------------------

def nmcli(*args: str, timeout: int = 30) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        return subprocess.CompletedProcess(args, 1, "", str(e))


def _split_terse(line: str) -> list:
    """Split an `nmcli -t` line on ':' (a backslash escapes a ':' or a backslash inside a value)."""
    parts, cur, i = [], "", 0
    while i < len(line):
        c = line[i]
        if c == "\\" and i + 1 < len(line):
            cur += line[i + 1]
            i += 2
        elif c == ":":
            parts.append(cur)
            cur, i = "", i + 1
        else:
            cur += c
            i += 1
    parts.append(cur)
    return parts


def parse_scan(text: str) -> list:
    """`nmcli -t -f SSID,SIGNAL,SECURITY device wifi list` output -> [{ssid, signal, secure}], strongest first."""
    best = {}
    for line in text.splitlines():
        parts = _split_terse(line)
        if len(parts) < 3 or not parts[0].strip():
            continue
        ssid, sig = parts[0], int(parts[1]) if parts[1].isdigit() else 0
        if ssid == AP_CON or ssid.startswith("FlightBoard-"):
            continue
        if ssid not in best or sig > best[ssid]["signal"]:
            best[ssid] = {"ssid": ssid, "signal": sig, "secure": bool(parts[2].strip()), "security": parts[2].strip()}
    return sorted(best.values(), key=lambda n: -n["signal"])


def scan() -> list:
    nmcli("device", "wifi", "rescan", "ifname", IFACE, timeout=15)
    time.sleep(4)
    out = nmcli("-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list", "ifname", IFACE)
    return parse_scan(out.stdout) if out.returncode == 0 else []


def ap_ssid() -> str:
    """FlightBoard-XXXX, where XXXX is the end of the Wi-Fi hardware address, so two boards in one house differ."""
    try:
        mac = Path(f"/sys/class/net/{IFACE}/address").read_text().strip().replace(":", "").upper()
        return "FlightBoard-" + mac[-4:]
    except OSError:
        return "FlightBoard-Setup"


def connected_to_network() -> bool:
    """On a real Wi-Fi network (our own hotspot doesn't count)."""
    out = nmcli("-t", "-g", "GENERAL.STATE,GENERAL.CONNECTION", "device", "show", IFACE)
    lines = out.stdout.splitlines()
    return out.returncode == 0 and len(lines) >= 2 and lines[0].startswith("100") and lines[1] != AP_CON


def saved_network_names() -> list:
    """Names of the Wi-Fi networks this board has saved (not counting its own setup hotspot)."""
    out = nmcli("-t", "-f", "TYPE,NAME", "connection", "show")
    names = []
    for line in out.stdout.splitlines():
        parts = _split_terse(line)
        if len(parts) >= 2 and parts[0] == "802-11-wireless" and parts[1] != AP_CON:
            names.append(parts[1])
    return names


def has_saved_networks() -> bool:
    return bool(saved_network_names())


NETPLAN_DIR = Path("/etc/netplan")


def forget_networks() -> int:
    """Delete every saved Wi-Fi network, so the board starts its setup hotspot (about 15 s later). Returns how many.

    Raspberry Pi Imager on Trixie keeps the Wi-Fi it was given in /etc/netplan, and NetworkManager rebuilds its
    profile from there on every boot, so those files go too."""
    names = saved_network_names()
    for name in names:
        nmcli("connection", "delete", name)
    try:
        for f in NETPLAN_DIR.glob("*.yaml"):
            if f.name.startswith("90-NM-") or "wifis:" in f.read_text():
                f.unlink()
    except OSError as e:
        log.warning("could not clear the netplan Wi-Fi files: %s", e)
    log.info("forgot %d saved Wi-Fi network(s)", len(names))
    return len(names)


def hotspot_in_use() -> bool:
    """True if a phone is connected to our hotspot right now (so don't pull it away to retry the saved networks)."""
    try:
        out = subprocess.run(["iw", "dev", IFACE, "station", "dump"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return "Station " in out.stdout


def start_hotspot() -> bool:
    nmcli("connection", "delete", AP_CON)
    add = nmcli("connection", "add", "type", "wifi", "ifname", IFACE, "con-name", AP_CON, "autoconnect", "no",
                "ssid", ap_ssid(), "802-11-wireless.mode", "ap", "802-11-wireless.band", "bg",
                "ipv4.method", "shared", "ipv6.method", "disabled",
                "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", AP_PASSWORD,
                # Say WPA2 outright. Left unset, the Pi Zero 2 W's Wi-Fi firmware picked old WPA1, which phones refuse to join.
                "wifi-sec.proto", "rsn", "wifi-sec.pairwise", "ccmp", "wifi-sec.group", "ccmp",
                # ...and no WPA3 or protected-management extras: the Zero's chip advertises them but fails the iPhone's handshake.
                "wifi-sec.pmf", "disable")
    if add.returncode != 0:
        log.error("could not create hotspot profile: %s", add.stderr.strip())
        return False
    up = nmcli("connection", "up", AP_CON, "ifname", IFACE, timeout=45)
    if up.returncode != 0:
        log.error("could not start hotspot: %s", up.stderr.strip())
        return False
    return True


def stop_hotspot() -> None:
    nmcli("connection", "down", AP_CON)
    nmcli("connection", "delete", AP_CON)


def key_mgmt_for(security: str) -> str:
    """wpa-psk for normal WPA/WPA2 (and WPA2/WPA3 mixed) networks; sae only for WPA3-only ones."""
    return "sae" if "WPA3" in security and "WPA2" not in security and "WPA1" not in security else "wpa-psk"


def join_network(ssid: str, password: str, hidden: bool = False) -> bool:
    """Save a profile for the network and connect to it. A profile that fails is deleted so a typo doesn't linger.

    The profile is built explicitly rather than with `nmcli device wifi connect`, which fails with
    "key-mgmt: property is missing" when a saved profile for that network already exists."""
    nmcli("device", "wifi", "rescan", "ifname", IFACE, timeout=15)
    time.sleep(3)
    security = next((n.get("security", "") for n in read_scan() if n["ssid"] == ssid), "")
    nmcli("connection", "delete", ssid)   # one we made earlier (e.g. with an old password)
    cmd = ["connection", "add", "type", "wifi", "ifname", IFACE, "con-name", ssid, "ssid", ssid,
           "connection.autoconnect", "yes", "connection.autoconnect-priority", "10"]   # beats a stale profile for the same network
    if hidden:
        cmd += ["802-11-wireless.hidden", "yes"]
    if password:
        cmd += ["wifi-sec.key-mgmt", key_mgmt_for(security), "wifi-sec.psk", password]
    add = nmcli(*cmd)
    if add.returncode != 0:
        log.warning("could not save %r: %s", ssid, add.stderr.strip()[:200])
        return False
    res = nmcli("--wait", str(JOIN_WAIT_SECS), "connection", "up", ssid, "ifname", IFACE, timeout=JOIN_WAIT_SECS + 20)
    if res.returncode == 0 and connected_to_network():
        return True
    log.warning("could not join %r: %s", ssid, (res.stderr or res.stdout).strip()[:200])
    nmcli("connection", "delete", ssid)
    return False


# ---- the watcher -----------------------------------------------------------------------------------------------

class Watcher:
    """One loop that owns the Wi-Fi mode. `clock` and `sleep` are injectable so the timing can be tested."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.clock, self.sleep = clock, sleep
        self.mode = "client"
        self.down_since: Optional[float] = self.clock()   # at boot we start out "not connected yet"
        self.booted = True
        self.ap_since = 0.0
        self.error = ""
        self.target = ""

    def publish(self) -> None:
        _write("state.json", {"mode": self.mode, "ap_ssid": ap_ssid(), "ap_password": AP_PASSWORD,
                              "target": self.target, "error": self.error, "ts": time.time()})

    def raise_hotspot(self) -> None:
        _write("scan.json", {"networks": scan(), "ts": time.time()})
        if start_hotspot():
            self.mode, self.ap_since = "ap", self.clock()
        else:
            self.mode, self.down_since = "client", self.clock()   # try again after another grace period
        self.publish()

    def grace(self) -> float:
        if not has_saved_networks():
            return NO_NETWORKS_GRACE_SECS
        return BOOT_GRACE_SECS if self.booted else LOST_GRACE_SECS

    def step(self) -> None:
        now = self.clock()
        if self.mode == "client":
            if connected_to_network():
                self.down_since, self.booted = None, False
                return
            if self.down_since is None:
                self.down_since = now
            if now - self.down_since >= self.grace():
                log.info("no Wi-Fi: starting the setup hotspot")
                self.error = ""
                self.raise_hotspot()
            return

        # mode == "ap"
        req = take_join_request()
        if req:
            self.mode, self.target = "joining", req["ssid"]
            self.publish()
            log.info("joining %r", self.target)
            stop_hotspot()
            if join_network(req["ssid"], req.get("password", ""), req.get("hidden", False)):
                log.info("joined %r", self.target)
                self.mode, self.error, self.down_since, self.booted = "client", "", None, False
                self.publish()
            else:
                self.error = f"Couldn't join {self.target}. Check the password and try again."
                self.raise_hotspot()
            return
        if now - self.ap_since >= RETRY_EVERY_SECS and has_saved_networks() and not hotspot_in_use():
            # e.g. the router was still starting up after a power cut. Drop the hotspot and try the saved networks.
            log.info("retrying saved networks")
            stop_hotspot()
            nmcli("device", "connect", IFACE, timeout=RETRY_WAIT_SECS + 10)
            deadline = now + RETRY_WAIT_SECS
            while self.clock() < deadline and not connected_to_network():
                self.sleep(2)
            if connected_to_network():
                self.mode, self.error, self.down_since, self.booted = "client", "", None, False
                self.publish()
            else:
                self.raise_hotspot()

    def run(self) -> None:
        self.publish()
        while True:
            try:
                self.step()
            except Exception:
                log.exception("wifi watcher step failed")
            self.sleep(POLL_SECS)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    stop_hotspot()   # a hotspot left over from before a crash or reboot
    Watcher().run()


if __name__ == "__main__":
    main()
