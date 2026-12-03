"""E2E: commission the thread-probe Matter/Thread USB dongle onto the RPi4.

Prerequisites:
- OTBR add-on running with an active Thread network (test_core_addons.py)
- Matter server add-on running with the BLE proxy enabled (the test enables
  ble_proxy/bluetooth_adapter_id itself if needed)
- the thread-probe dongle (nRF52840, firmware in thread-probe/) attached to
  the test host OR to the RPi4. The TP1 CLI (tools/tp1ctl.py) is run locally
  or over SSH accordingly. NOTE: the BLE PASE session is done by the RPi4's
  own Bluetooth (hci0) over the air, so the dongle must be close to the RPi4
  (ideally plugged into it) for commissioning to succeed; a dongle attached
  to the test host several meters away is only discovered, not commissioned.

Env:
- HEVEA_THREAD_PROBE_DIR  thread-probe repo (default /home/bob/dev/hevea/thread-probe)
- HEVEA_PROBE_PORT        explicit serial port of the probe dongle (overrides
                          auto-detection, e.g. /dev/ttyACM2 on the host)

Flow: erase the probe (opens the commissioning window) -> read its QR payload
-> HA websocket matter/commission -> assert the probe joined the RPi4's Thread
network (fabric + network name) and that HA exposes and controls the OnOff
light endpoint -> erase again to leave it re-commissionable.
"""

import glob
import json
import logging
import os
import subprocess
import sys
import time

import pytest
import requests
import websocket

from hevea_test import commission_common as cc


_LOGGER = logging.getLogger(__name__)

OTBR = "core_openthread_border_router"
MATTER = "core_matter_server"
PROBE_DIR = os.environ.get("HEVEA_THREAD_PROBE_DIR", "/home/bob/dev/hevea/thread-probe")
TP1CTL = os.path.join(PROBE_DIR, "tools", "tp1ctl.py")
SSH_KEY = os.path.join(os.path.dirname(__file__), "test_ssh_key")

# The probe firmware enumerates as a Zephyr USB CDC ACM device; the OTBR RCP
# dongle enumerates as "Nordic ... OpenThread Device" — do not confuse them.
PROBE_BYID_KEYS = ("Zephyr", "CDC", "probe")


def _shell_text(shell, cmd):
    out = shell.run(cmd)
    lines = out[0] if isinstance(out, tuple) else out
    return "\n".join(lines)


def _parse_tlv(hex_str):
    """Parse a hex-encoded Thread TLV stream into {type: value_bytes}."""
    data = bytes.fromhex(hex_str.strip().lower())
    out = {}
    off = 0
    while off + 2 <= len(data):
        t, l = data[off], data[off + 1]
        out[t] = data[off + 2:off + 2 + l]
        off += 2 + l
    return out


def find_probe(shell):
    """Locate the thread-probe dongle: HEVEA_PROBE_PORT, then the host's
    /dev/serial/by-id, then the RPi's. Returns a (location, port) tuple or
    None."""
    env_port = os.environ.get("HEVEA_PROBE_PORT", "")
    if env_port:
        if os.path.exists(env_port):
            return "host", env_port
        if _shell_text(shell, f"test -e {env_port} && echo yes").strip() == "yes":
            return "rpi", env_port
        return None
    for p in sorted(glob.glob("/dev/serial/by-id/*")):
        if any(k in os.path.basename(p) for k in PROBE_BYID_KEYS):
            return "host", p
    out = _shell_text(shell, "ls /dev/serial/by-id/ 2>/dev/null")
    for line in out.splitlines():
        line = line.strip()
        if any(k in line for k in PROBE_BYID_KEYS):
            return "rpi", f"/dev/serial/by-id/{line}"
    return None


class TP1:
    """TP1 CLI over a local subprocess or over SSH (dongle on the RPi)."""

    def __init__(self, location, port, shell=None):
        self.location = location
        self.port = port
        self.shell = shell
        self.remote_tool = "/tmp/tp1ctl.py"
        if location == "rpi":
            assert shell is not None and os.path.isfile(TP1CTL), \
                f"tp1ctl.py not found at {TP1CTL}"
            host = os.environ.get("LG_RPI_IP", "192.168.1.150")
            ssh_base = ["ssh", "-i", SSH_KEY, "-p", "22222",
                        "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                        "-o", "BatchMode=yes", f"root@{host}"]
            with open(TP1CTL, "rb") as f:
                proc = subprocess.run(ssh_base + [f"cat > {self.remote_tool}"],
                                      input=f.read(), capture_output=True, timeout=60)
            assert proc.returncode == 0, proc.stderr.decode()[:200]
            # the RPi has no pyserial: ship the pure-python package from the venv
            import tarfile, io
            serial_dir = subprocess.run(
                [sys.executable, "-c",
                 "import serial, os; print(os.path.dirname(serial.__file__))"],
                capture_output=True, text=True, timeout=30)
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tar:
                tar.add(serial_dir.stdout.strip(), arcname="serial")
            proc = subprocess.run(
                ssh_base + ["mkdir -p /tmp/pylibs && tar -C /tmp/pylibs -xzf -"],
                input=buf.getvalue(), capture_output=True, timeout=60)
            assert proc.returncode == 0, proc.stderr.decode()[:200]

    def run(self, *args, timeout=180):
        if self.location == "host":
            p = subprocess.run(["python3", TP1CTL, "-p", self.port, *args],
                               capture_output=True, text=True, timeout=timeout)
            return p.stdout + p.stderr
        out = self.shell.run(
            f"PYTHONPATH=/tmp/pylibs python3 {self.remote_tool} -p {self.port} {' '.join(args)}")
        lines = out[0] if isinstance(out, tuple) else out
        return "\n".join(lines)

    def status(self):
        return json.loads(self.run("--json", "status"))

    def erase(self):
        self.run("erase", timeout=180)
        st = self.status()
        assert st["matter"]["f"] == 0 and st["matter"]["w"] == 1, \
            f"erase did not open the commissioning window: {st}"
        return st

    def payload(self):
        return json.loads(self.run("--json", "payload"))


def _ws_command(token, msg, result_timeout=300):
    ws = websocket.create_connection(
        cc.HA_VM_URL.replace("http://", "ws://", 1) + "/api/websocket",
        timeout=result_timeout)
    try:
        ws.recv()
        ws.send(json.dumps({"type": "auth", "access_token": token}))
        auth = json.loads(ws.recv())
        assert auth.get("type") == "auth_ok", auth
        ws.send(json.dumps(msg))
        while True:
            m = json.loads(ws.recv())
            if m.get("id") == msg["id"]:
                return m
    finally:
        ws.close()


def _addon(shell_json, slug):
    apps = shell_json("ha apps --raw-json")
    return next((a for a in apps.get("data", {}).get("addons", [])
                 if a.get("slug") == slug), None)


def _ensure_matter_ble(shell, shell_json):
    """Matter server running with the BLE proxy enabled + host BT powered."""
    ap = _addon(shell_json, MATTER)
    assert ap is not None, f"{MATTER} not installed"
    if ap.get("state") not in ("started", "starting"):
        shell.run(f"ha apps start {MATTER} --no-progress 2>&1 || true")
        cc.wait_for(lambda: (_addon(shell_json, MATTER) or {}).get("state")
                    in ("started", "starting"),
                    timeout=180, description="matter server started")
    opts = shell_json(f"ha apps info {MATTER} --raw-json").get("data", {}).get("options", {})
    # The thread-probe uses an uncertified test DAC (VID 0xFFF1): the Matter
    # server must allow test-net DCL attestation, and BLE must be proxied to
    # the host adapter for the PASE session.
    if not opts.get("ble_proxy") or not opts.get("enable_test_net_dcl"):
        _LOGGER.info("configuring matter-server: ble_proxy=true, adapter 0, enable_test_net_dcl=true")
        gw = cc.find_gateway_container(shell)
        shell.run(f"docker exec {gw} hevea addon-options set {MATTER} ble_proxy true 2>&1 || true")
        shell.run(f"docker exec {gw} hevea addon-options set {MATTER} bluetooth_adapter_id 0 2>&1 || true")
        shell.run(f"docker exec {gw} hevea addon-options set {MATTER} enable_test_net_dcl true 2>&1 || true")
        shell.run(f"ha apps restart {MATTER} --no-progress 2>&1 || true")
        cc.wait_for(lambda: "BLE proxy" in _shell_text(
            shell, f"docker logs app_{MATTER} --tail 50 2>/dev/null"),
            timeout=180, description="matter-server BLE proxy registered")
    shell.run("bluetoothctl power on 2>&1 || true")


def _otbr_thread_name(shell):
    # ot-ctl prints the value then "Done": keep only the first line
    return _shell_text(
        shell, f"docker exec app_{OTBR} ot-ctl networkname 2>/dev/null | head -1").strip()


def _probe_entities(token):
    r = requests.get(f"{cc.HA_VM_URL}/api/states",
                     headers={"Authorization": f"Bearer {token}"}, timeout=15)
    r.raise_for_status()
    return [s for s in r.json()
            if "probe" in s["entity_id"].lower()
            or "matter" in str(s.get("attributes", {})).lower()]


@pytest.mark.timeout(300)
def test_gateway_thread_dataset_route(shell, shell_json):
    """GET /api/v1/thread/dataset on the gateway portal returns the OTBR's
    active Thread dataset (TLV hex) and network name. Skipped when the
    gateway image predates the route (404)."""
    cc.wait_system_ready(shell)

    def otbr_up():
        state = _shell_text(
            shell, f"docker exec app_{OTBR} ot-ctl state 2>/dev/null | head -1").strip()
        return state in ("leader", "router", "child")
    cc.wait_for(otbr_up, timeout=180, interval=10,
                description="OTBR Thread network active")

    r = requests.get(f"{cc.GATEWAY_VM_URL}/api/v1/thread/dataset", timeout=15)
    if r.status_code == 404:
        pytest.skip("gateway image predates GET /api/v1/thread/dataset")
    assert r.status_code == 200, f"thread/dataset: {r.status_code} {r.text[:200]}"
    data = r.json()
    tlv = data.get("activeOperationalDatasetTlv", "")
    assert tlv and len(tlv) % 2 == 0, f"bad TLV hex: {tlv!r}"
    route_tlvs = _parse_tlv(tlv)

    # Same dataset and network name as the OTBR itself (ot-ctl dataset active -x)
    otbr_tlv = _shell_text(
        shell, f"docker exec app_{OTBR} ot-ctl dataset active -x 2>/dev/null | head -1").strip().lower()
    otbr_name = _shell_text(
        shell, f"docker exec app_{OTBR} ot-ctl networkname 2>/dev/null | head -1").strip()
    otbr_tlvs = _parse_tlv(otbr_tlv)
    # essential operational dataset fields must match: channel(0x00), panId(0x01),
    # extPanId(0x02), networkName(0x03), pskc(0x04), networkKey(0x05),
    # meshLocalPrefix(0x07), activeTimestamp(0x0e)
    for t in (0x00, 0x01, 0x02, 0x03, 0x04, 0x05, 0x07, 0x0e):
        assert route_tlvs.get(t) == otbr_tlvs.get(t), \
            f"TLV 0x{t:02x} mismatch: route {route_tlvs.get(t)!r} != ot-ctl {otbr_tlvs.get(t)!r}"
    assert data.get("networkName") == otbr_name, \
        f"route networkName {data.get('networkName')!r} != ot-ctl {otbr_name!r}"
    _LOGGER.info("thread/dataset OK: network %s, dataset %s...", otbr_name, tlv[:32])


@pytest.mark.timeout(900)
def test_matter_probe_commissioning(shell, shell_json):
    if not os.path.isfile(TP1CTL):
        pytest.skip(f"thread-probe tools not found at {TP1CTL} (set HEVEA_THREAD_PROBE_DIR)")
    found = find_probe(shell)
    if not found:
        pytest.skip("no thread-probe dongle found (host or RPi /dev/serial/by-id)")
    location, port = found
    _LOGGER.info("thread-probe dongle: %s on %s", port, location)
    probe = TP1(location, port, shell=shell)

    # Preconditions: OTBR with an active Thread network, matter server with BLE
    cc.wait_system_ready(shell)
    otbr_name = None

    def otbr_up():
        nonlocal otbr_name
        state = _shell_text(
            shell, f"docker exec app_{OTBR} ot-ctl state 2>/dev/null | head -1").strip()
        if state in ("leader", "router", "child"):
            otbr_name = _otbr_thread_name(shell)
            return bool(otbr_name)
        return False
    cc.wait_for(otbr_up, timeout=180, interval=10,
                description="OTBR Thread network active")
    _ensure_matter_ble(shell, shell_json)

    # HA core may be mid-restart (auth provider reload): retry the login
    token = None
    last_err = None
    for _ in range(12):
        try:
            token = cc.ha_command_line_token()
            break
        except Exception as e:
            last_err = e
            time.sleep(10)
    assert token, f"HA command_line login failed after retries: {last_err}"

    # Give the matter server the Thread operational dataset of the RPi4's
    # OTBR network, so it can provision the probe onto it during commissioning
    # (matter/set_thread, dataset in TLV hex from `ot-ctl dataset active -x`).
    dataset = _shell_text(
        shell, f"docker exec app_{OTBR} ot-ctl dataset active -x 2>/dev/null | head -1").strip()
    assert dataset and dataset != "Done", f"no active dataset on the OTBR: {dataset!r}"
    res = _ws_command(token, {"id": 2, "type": "matter/set_thread",
                             "thread_operation_dataset": dataset})
    assert res.get("success"), f"matter/set_thread failed: {res}"
    _LOGGER.info("thread dataset set on the matter server")

    probe.erase()
    payload = probe.payload()
    code = payload.get("qr") or payload.get("manual_code")
    assert code, f"no pairing code in payload: {payload}"
    _LOGGER.info("pairing code: %s", code)

    commissioned = False
    last_err = ""
    for attempt in (1, 2):
        msg = {"id": 1, "type": "matter/commission", "code": code,
               "network_only": False}
        _LOGGER.info("matter/commission attempt %d (code=%s)", attempt, code)
        res = _ws_command(token, msg, result_timeout=300)
        if res.get("success"):
            commissioned = True
            break
        last_err = json.dumps(res.get("error"))[:300]
        _LOGGER.warning("commission attempt %d failed: %s", attempt, last_err)
        probe.erase()  # re-open the window if it closed

    if not commissioned:
        if location != "rpi":
            pytest.skip(
                f"commissioning failed with the probe attached to the test host "
                f"({last_err}) — the RPi4's BLE (hci0) cannot sustain PASE at this "
                f"distance; plug the probe dongle into the RPi4")
        pytest.fail(f"matter/commission failed: {last_err}")

    # The probe joined the RPi4's Thread network
    def probe_joined():
        st = probe.status()
        th = st.get("thread", {})
        ok = (st["matter"]["f"] == 1 and st["matter"]["w"] == 0
              and th.get("role") in (1, 2, 3, 4)  # any attached Thread role
              and th.get("name") == otbr_name)
        _LOGGER.info("probe status: %s (otbr network %s)", st, otbr_name)
        return ok
    cc.wait_for(probe_joined, timeout=120, interval=10,
                description=f"probe commissioned and joined Thread network {otbr_name}")

    # HA exposes the probe (Matter entities appear after the interview)
    def ha_has_probe():
        ents = _probe_entities(token)
        _LOGGER.info("probe entities in HA: %s", [e["entity_id"] for e in ents])
        return bool(ents)
    cc.wait_for(ha_has_probe, timeout=180, interval=10,
                description="probe entities visible in HA")

    # Control the OnOff light endpoint from HA and check the state on the dongle
    def light_entity():
        return next((s["entity_id"] for s in _probe_entities(token)
                     if s["entity_id"].startswith("light.")), None)
    cc.wait_for(lambda: light_entity(), timeout=120, interval=10,
                description="probe light entity in HA")
    ent = light_entity()
    r = requests.post(f"{cc.HA_VM_URL}/api/services/light/turn_on",
                      headers={"Authorization": f"Bearer {token}"},
                      json={"entity_id": ent}, timeout=15)
    assert r.status_code == 200, r.text[:200]

    def lamp_on():
        return probe.status()["status"]["l"] == 1
    cc.wait_for(lamp_on, timeout=60, interval=5,
                description="probe lamp on (driven from HA)")
    r = requests.post(f"{cc.HA_VM_URL}/api/services/light/turn_off",
                      headers={"Authorization": f"Bearer {token}"},
                      json={"entity_id": ent}, timeout=15)
    assert r.status_code == 200, r.text[:200]

    def lamp_off():
        return probe.status()["status"]["l"] == 0
    cc.wait_for(lamp_off, timeout=60, interval=5,
                description="probe lamp off (driven from HA)")

    # Leave the probe re-commissionable
    probe.erase()
    _LOGGER.info("Matter probe commissioning: OK")
