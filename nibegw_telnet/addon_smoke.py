"""Smoke test of the app without a heat pump: simulated service console <-> run.py <-> nibe client (like HA).

Starts run.py as a separate process with its own options.json, the way the Supervisor does. A
simulated Home Assistant API checks the automatic setup of the integration, including the same
connectivity check the real config flow does. Everything runs on 127.0.0.1; nothing is sent to a device.

  python addon_smoke.py
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP = Path(__file__).resolve().parent
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "tests"))
from nibe_telnet_e2e import REGS, FakeConsole  # noqa: E402

failures: list[str] = []


def check(name: str, ok: bool, detail="") -> None:
    print(f"  {'OK  ' if ok else 'FAIL'} {name}{'' if ok else f'  ({detail})'}")
    if not ok:
        failures.append(name)


async def scenario() -> None:
    from nibe.connection.nibegw import NibeGW
    from nibe.exceptions import WriteException
    from nibe.heatpump import HeatPump, Model

    fake = FakeConsole(REGS)
    server = await asyncio.start_server(fake.handle, "127.0.0.1", 0)
    data = Path(tempfile.mkdtemp())
    (data / "options.json").write_text(json.dumps({
        "pump_host": "127.0.0.1", "pump_port": server.sockets[0].getsockname()[1], "model": "F1255",
        "gateway_read_port": 10001, "gateway_write_port": 10002, "ha_listening_port": 19899,
        "write_allow": [47398, 47011, 47041, 48132, 47007, 48043, 47019],  # 47019 must be refused by the check
        "push_registers": [40004, 40033], "push_interval": 1, "min_write_interval": 1, "max_writes_per_hour": 30,
        "auto_setup_integration": False, "debug": True,
    }))
    proc = subprocess.Popen([sys.executable, str(APP / "run.py")], env={**os.environ, "NIBEGW_DATA": str(data)},
                            stderr=subprocess.PIPE, text=True)
    await asyncio.sleep(1.5)

    hp = HeatPump(Model.F1255)
    await hp.initialize()
    pushed = {}
    hp.subscribe(HeatPump.COIL_UPDATE_EVENT, lambda cd: pushed.__setitem__(cd.coil.address, cd.value))
    conn = NibeGW(hp, "127.0.0.1", remote_read_port=10001, remote_write_port=10002,
                  listening_ip="127.0.0.1", listening_port=19899)
    await conn.start()
    try:
        check("read 40004 = 9.2 °C through run.py", (await conn.read_coil(hp.get_coil_by_address(40004))).value == 9.2)
        cd = await conn.read_coil(hp.get_coil_by_address(47398))
        cd.value = 20.5
        await conn.write_coil(cd)
        check("write 47398 = 20.5 reaches the console as WI", fake.values[47398] == 205, fake.writes(47398))
        try:
            cd = await conn.read_coil(hp.get_coil_by_address(47019))
            cd.value = 50.0
            await conn.write_coil(cd)
            check("47019 (safety) refused despite the options", False, "accepted")
        except WriteException:
            check("47019 (safety) refused despite the options", not fake.writes(47019))
        await asyncio.sleep(1.5)
        check("periodic telegram to the Home Assistant listening port", pushed.get(40033) == 21.0, pushed)
    finally:
        await conn.stop()
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        server.close()
    err = proc.stderr.read()
    check("clean stop on SIGTERM (code 0)", proc.returncode == 0, f"{proc.returncode}: {err[-400:]}")
    check("allowlist note for 47019 in the log", "47019" in err and "safety setting, refused" in err, err[-400:])
    check("write 47398 in the log (20 -> 20.5, OK)", "write 47398" in err and "-> 20.5, OK: written and read back" in err,
          err[-600:])
    check("refusal of 47019 with reason in the log", "write 47019" in err and "REFUSED: refused: register is not on the writable list" in err,
          err[-600:])
    check("debug: console command with reply and duration", "debug: console RI 40004 -> " in err and " ms)" in err, err[-600:])
    dutch = [w for w in ("geweigerd", "bereikbaar", "antwoordt", "toegestaan", "schrijven", "lezen", "instellingen") if w in err]
    check("no Dutch messages in the app log", not dutch, dutch)
    check("startup message with the integration settings", "remote read port 10001" in err, err[-400:])
    log = (data / "nibegw-telnet.jsonl").read_text()
    check("write log in /data", '"event": "write"' in log and "47398" in log, log[-300:])
    check("audit trail in /data", "addon_start" in (data / "audit.jsonl").read_text())


def config_check() -> None:
    data = Path(tempfile.mkdtemp())
    (data / "options.json").write_text(json.dumps({
        "pump_host": " ", "search_networks": "10.77.0.0/24, 10.0.0.0/8", "pump_port": 23, "model": "F1255",
        "gateway_read_port": 10001, "gateway_write_port": 10001, "ha_listening_port": 9999, "write_allow": [],
        "push_registers": [], "push_interval": 30, "min_write_interval": 5, "max_writes_per_hour": 30}))
    r = subprocess.run([sys.executable, str(APP / "run.py")], env={**os.environ, "NIBEGW_DATA": str(data)},
                       capture_output=True, text=True, timeout=20)
    check("duplicate port and too large network: exits with code 1", r.returncode == 1, r.returncode)
    check("message names the ports and the network", "different" in r.stderr and "10.0.0.0/8 is too large" in r.stderr,
          r.stderr[-300:])


class FakeHA:
    """Just enough of the Home Assistant API for the automatic setup. The final step runs the same
    connectivity check as the real nibe_heatpump config flow against the gateway. Also serves the
    Supervisor's MQTT service when `mqtt` is set."""

    def __init__(self, entries=(), mqtt: dict | None = None):
        self.entries = list(entries)
        self.mqtt = mqtt
        self.calls: list[tuple[str, str]] = []
        self.submitted: dict | None = None
        self.check_error: str | None = None
        self.notifications: list[str] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, obj, code=200):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n) or b"null")

            def do_GET(self):
                fake.calls.append(("GET", self.path))
                if self.headers.get("Authorization") != "Bearer test-token":
                    return self.reply({"message": "unauthorized"}, 401)
                if self.path.startswith("/config/config_entries/entry"):
                    return self.reply(fake.entries)
                if self.path == "/config/config_entries/flow":  # like the real API: no GET here
                    return self.reply({"message": "405: Method Not Allowed"}, 405)
                if self.path == "/services/mqtt":
                    if fake.mqtt is None:  # like the Supervisor without a broker
                        return self.reply({"result": "error", "message": "No mqtt service available"}, 400)
                    return self.reply({"result": "ok", "data": fake.mqtt})
                if self.path == "/addons/self/info":
                    return self.reply({"result": "ok", "data": {"version": "9.9.9"}})
                self.reply({}, 404)

            def do_DELETE(self):
                fake.calls.append(("DELETE", self.path))
                self.reply({})

            def do_POST(self):
                body = self.body()
                fake.calls.append(("POST", self.path))
                if self.path == "/services/persistent_notification/create":
                    fake.notifications.append(body["message"])
                    return self.reply([])
                if self.path == "/config/config_entries/flow" and body.get("handler") == "nibe_heatpump":
                    return self.reply({"type": "menu", "flow_id": "f1", "step_id": "user",
                                       "menu_options": ["modbus", "nibegw"]})
                if self.path == "/config/config_entries/flow/f1" and body == {"next_step_id": "nibegw"}:
                    return self.reply({"type": "form", "flow_id": "f1", "step_id": "nibegw", "errors": None})
                if self.path == "/config/config_entries/flow/f1":
                    fake.submitted = body
                    fake.check_error = asyncio.run(verify(body))
                    if fake.check_error:
                        return self.reply({"type": "form", "flow_id": "f1", "step_id": "nibegw",
                                           "errors": {"base": fake.check_error}})
                    fake.entries.append({"title": f"{body['model']} at {body['ip_address']}"})
                    return self.reply({"type": "create_entry", "title": f"{body['model']} at {body['ip_address']}"})
                self.reply({"message": "not found"}, 404)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


async def verify(data: dict) -> str | None:
    """The connectivity check of the real config flow (validate_nibegw_input)."""
    from nibe.connection import verify_connectivity_read_write_alarm
    from nibe.connection.nibegw import NibeGW
    from nibe.heatpump import HeatPump, Model

    hp = HeatPump(Model[data["model"]])
    await hp.initialize()
    conn = NibeGW(hp, data["ip_address"], remote_read_port=data["remote_read_port"],
                  remote_write_port=data["remote_write_port"], listening_ip="127.0.0.1",
                  listening_port=data["listening_port"])
    try:
        await conn.start()
        await verify_connectivity_read_write_alarm(conn, hp)
        return None
    except Exception as e:  # noqa: BLE001
        return repr(e)
    finally:
        await conn.stop()


def run_app(options: dict, data: Path, ha: FakeHA, wait_for: str, timeout: float = 30) -> str:
    """Start run.py, wait until `wait_for` appears in its log, stop it; returns the log."""
    (data / "options.json").write_text(json.dumps(options))
    env = {**os.environ, "NIBEGW_DATA": str(data), "NIBEGW_HA_API": ha.url, "SUPERVISOR_TOKEN": "test-token"}
    proc = subprocess.Popen([sys.executable, str(APP / "run.py")], env=env, stderr=subprocess.PIPE, text=True)
    lines: list[str] = []
    threading.Thread(target=lambda: lines.extend(proc.stderr), daemon=True).start()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not any(wait_for in line for line in lines):
        time.sleep(0.2)
    time.sleep(0.5)
    proc.send_signal(signal.SIGTERM)
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        proc.kill()
    time.sleep(0.2)
    return "".join(lines)


def discovery_check() -> None:
    """Empty IP address: the app finds the simulated console and adds the integration once."""
    fake = FakeConsole(REGS)
    loop = asyncio.new_event_loop()
    ready = threading.Event()
    port: list[int] = []

    def console() -> None:
        asyncio.set_event_loop(loop)
        server = loop.run_until_complete(asyncio.start_server(fake.handle, "127.0.0.1", 0))
        port.append(server.sockets[0].getsockname()[1])
        ready.set()
        loop.run_forever()

    threading.Thread(target=console, daemon=True).start()
    ready.wait(5)
    options = {
        "pump_host": "", "search_networks": "127.0.0.1/32", "pump_port": port[0], "model": "F1255",
        "gateway_read_port": 10011, "gateway_write_port": 10012, "ha_listening_port": 19898,
        "write_allow": [47398], "push_registers": [40004], "push_interval": 30, "min_write_interval": 1,
        "max_writes_per_hour": 30, "auto_setup_integration": True, "debug": False,
    }
    data = Path(tempfile.mkdtemp())
    ha = FakeHA()
    log = run_app(options, data, ha, "NIBE Heat Pump integration added", timeout=40)
    check("search finds the simulated heat pump", "NIBE heat pump found at 127.0.0.1 (RV = 9240, 35, 36)" in log,
          log[-600:])
    check("found address remembered in /data", json.loads((data / "discovered.json").read_text())["host"] == "127.0.0.1")
    check("integration added through the config flow", "NIBE Heat Pump integration added: F1255 at 127.0.0.1" in log,
          (ha.check_error, log[-600:]))
    check("submitted settings match the app", ha.submitted == {
        "model": "F1255", "ip_address": "127.0.0.1", "listening_port": 19898,
        "remote_read_port": 10011, "remote_write_port": 10012}, ha.submitted)
    check("connectivity check of the config flow passes through the gateway", ha.check_error is None, ha.check_error)
    check("alarm reset never sent to the console", not fake.writes(45171), fake.writes(45171))
    check("notification about the added integration", any("was added" in n for n in ha.notifications), ha.notifications)

    # Second start: address from /data, integration already there.
    calls = len(ha.calls)
    log = run_app(options, data, ha, "already set up", timeout=30)
    check("second start: heat pump found again without a search", "heat pump found again at 127.0.0.1" in log
          and "searching for the heat pump" not in log, log[-600:])
    check("second start: integration not added twice", "already set up ('F1255 at 127.0.0.1')" in log
          and not any(m == "POST" and p == "/config/config_entries/flow" for m, p in ha.calls[calls:]), log[-400:])

    # Integration removed by the user: not added again.
    ha.entries.clear()
    calls = len(ha.calls)
    log = run_app(options, data, ha, "not adding it again", timeout=30)
    check("removed by the user: not added again", "not adding it again" in log
          and not any(m == "POST" and p == "/config/config_entries/flow" for m, p in ha.calls[calls:]), log[-400:])

    # Nothing to find: clear message and a notification, no crash.
    loop.call_soon_threadsafe(loop.stop)
    empty = Path(tempfile.mkdtemp())
    ha2 = FakeHA()
    log = run_app({**options, "pump_port": port[0]}, empty, ha2, "searching again in", timeout=30)
    check("nothing found: clear message, waits and searches again",
          "No NIBE heat pump was found on 127.0.0.1/32" in log and "searching again in 60 minutes" in log, log[-500:])
    check("nothing found: notification in Home Assistant", any("No NIBE heat pump" in n for n in ha2.notifications),
          ha2.notifications)
    check("search log has no Dutch words", not any(w in log for w in ("gevonden", "zoeken", "warmtepomp")), log[-300:])


class FakeBroker:
    """Just enough MQTT 3.1.1 to record what the app publishes, including its last will."""

    def __init__(self):
        self.retained: dict[str, str] = {}
        self.history: list[tuple[str, str]] = []
        self.logins: list[tuple[str, str]] = []

    def publish(self, topic: str, payload: str, retain: bool) -> None:
        self.history.append((topic, payload))
        if retain:
            self.retained[topic] = payload

    async def handle(self, reader, writer):
        will, clean = None, False
        try:
            while True:
                header = (await reader.readexactly(1))[0]
                n, mult = 0, 1
                while True:
                    b = (await reader.readexactly(1))[0]
                    n += (b & 0x7F) * mult
                    mult *= 128
                    if not b & 0x80:
                        break
                body = await reader.readexactly(n)
                kind = header >> 4
                if kind == 1:  # CONNECT
                    i = 2 + int.from_bytes(body[:2], "big")
                    flags = body[i + 1]
                    i += 4

                    def field():
                        nonlocal i
                        ln = int.from_bytes(body[i:i + 2], "big")
                        i += 2 + ln
                        return body[i - ln:i]

                    field()  # client id
                    if flags & 0x04:
                        will = (field().decode(), field().decode(), bool(flags & 0x20))
                    user = field().decode() if flags & 0x80 else ""
                    password = field().decode() if flags & 0x40 else ""
                    self.logins.append((user, password))
                    writer.write(b"\x20\x02\x00\x00")
                elif kind == 3:  # PUBLISH
                    ln = int.from_bytes(body[:2], "big")
                    i = 2 + ln
                    qos = (header >> 1) & 3
                    if qos:
                        writer.write(bytes([0x40 if qos == 1 else 0x50, 2]) + body[i:i + 2])
                        i += 2
                    self.publish(body[2:2 + ln].decode(), body[i:].decode(), bool(header & 1))
                elif kind == 8:  # SUBSCRIBE
                    writer.write(bytes([0x90, 3]) + body[:2] + b"\x00")
                elif kind == 12:  # PINGREQ
                    writer.write(b"\xd0\x00")
                elif kind == 14:  # DISCONNECT: no last will
                    clean = True
                    break
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        if will and not clean:
            self.publish(*will)
        writer.close()

    def state(self) -> dict:
        return json.loads(self.retained.get("nibegw_telnet/status", "{}"))


async def status_check() -> None:
    """Status sensor through MQTT: Running, heat pump unreachable, USB stick missing, back, offline."""
    from asyncio import sleep

    broker = FakeBroker()
    bserver = await asyncio.start_server(broker.handle, "127.0.0.1", 0)
    ha = FakeHA(entries=[{"title": "F1255 at 127.0.0.1"}],
                mqtt={"host": "127.0.0.1", "port": bserver.sockets[0].getsockname()[1], "ssl": False,
                      "protocol": "3.1.1", "username": "addons", "password": "secret"})
    fake = FakeConsole(REGS)
    cserver = await asyncio.start_server(fake.handle, "127.0.0.1", 0)
    cport = cserver.sockets[0].getsockname()[1]
    data = Path(tempfile.mkdtemp())
    (data / "options.json").write_text(json.dumps({
        "pump_host": "127.0.0.1", "pump_port": cport, "model": "F1255",
        "gateway_read_port": 10021, "gateway_write_port": 10022, "ha_listening_port": 19897,
        "write_allow": [47398], "push_registers": [40004], "push_interval": 1, "min_write_interval": 1,
        "max_writes_per_hour": 30, "auto_setup_integration": False, "debug": False}))
    env = {**os.environ, "NIBEGW_DATA": str(data), "NIBEGW_HA_API": ha.url, "NIBEGW_SUPERVISOR": ha.url,
           "SUPERVISOR_TOKEN": "test-token"}
    proc = subprocess.Popen([sys.executable, str(APP / "run.py")], env=env, stderr=subprocess.PIPE, text=True)
    lines: list[str] = []
    threading.Thread(target=lambda: lines.extend(proc.stderr), daemon=True).start()

    async def until(pred, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not pred():
            await sleep(0.1)
        return pred()

    async def no_key(reader, writer):
        writer.close()

    try:
        ok = await until(lambda: broker.state().get("state") == "Running")
        check("status: Running once the console answers", ok, (broker.retained, "".join(lines)[-500:]))
        cfg = json.loads(broker.retained.get("homeassistant/sensor/nibegw_telnet/status/config", "{}"))
        check("status: discovery config (enum sensor with all states, version from the Supervisor)",
              cfg.get("device_class") == "enum" and "USB stick missing" in cfg.get("options", [])
              and cfg.get("unique_id") == "nibegw_telnet_status" and cfg["device"]["sw_version"] == "9.9.9", cfg)
        check("status: availability online", broker.retained.get("nibegw_telnet/availability") == "online")
        check("status: login from the Supervisor's MQTT service", broker.logins[-1:] == [("addons", "secret")],
              broker.logins)
        check("status: heat pump address in the attributes", broker.state().get("heat_pump") == f"127.0.0.1:{cport}",
              broker.state())

        cserver.close()  # cable out: nothing answers at the address any more
        cserver.close_clients()  # also the gateway's open session
        await cserver.wait_closed()
        ok = await until(lambda: broker.state().get("state") == "Heat pump unreachable")
        check("status: Heat pump unreachable when nothing answers", ok, broker.state())
        check("status: problem explains cable and power", "network cable" in (broker.state().get("problem") or ""),
              broker.state())

        cserver = await asyncio.start_server(no_key, "127.0.0.1", cport)  # heat pump back, without the key
        ok = await until(lambda: broker.state().get("state") == "USB stick missing")
        check("status: USB stick missing when the console closes without answering", ok, broker.state())
        check("status: problem names TELNET.KEY", "TELNET.KEY" in (broker.state().get("problem") or ""),
              broker.state())
        cserver.close()
        cserver.close_clients()
        await cserver.wait_closed()

        cserver = await asyncio.start_server(fake.handle, "127.0.0.1", cport)  # key back
        ok = await until(lambda: broker.state().get("state") == "Running")
        check("status: Running again, problem cleared", ok and broker.state().get("problem") is None, broker.state())
        states = [json.loads(p)["state"] for t, p in broker.history if t == "nibegw_telnet/status"]
        check("status: only transitions are published",
              states == ["Starting", "Running", "Heat pump unreachable", "USB stick missing", "Running"], states)
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            await asyncio.to_thread(proc.wait, 10)  # the broker keeps running meanwhile
        except subprocess.TimeoutExpired:
            proc.kill()
        cserver.close()
    await until(lambda: broker.retained.get("nibegw_telnet/availability") == "offline", 5)
    check("status: offline after a clean stop", broker.retained.get("nibegw_telnet/availability") == "offline",
          broker.retained)
    check("status: clean stop (code 0)", proc.returncode == 0, "".join(lines)[-400:])
    log = "".join(lines)
    check("status: log names the cause", "console unreachable: the heat pump accepts the connection but closes it"
          in log and "console unreachable: no connection to the heat pump" in log, log[-800:])

    # Crash: the broker publishes the last will, so Home Assistant shows the sensor as unavailable.
    broker.retained.clear()
    proc = subprocess.Popen([sys.executable, str(APP / "run.py")], env=env, stderr=subprocess.DEVNULL)
    await until(lambda: broker.retained.get("nibegw_telnet/availability") == "online")
    proc.kill()
    proc.wait()
    ok = await until(lambda: broker.retained.get("nibegw_telnet/availability") == "offline", 5)
    check("status: offline (last will) after a crash", ok, broker.retained)
    bserver.close()
    ha.server.shutdown()


def main() -> None:
    config_check()
    asyncio.run(asyncio.wait_for(scenario(), 60))
    discovery_check()
    asyncio.run(asyncio.wait_for(status_check(), 90))
    print("APP", "PASSED" if not failures else f"FAILED ({len(failures)}: {', '.join(failures)})")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
