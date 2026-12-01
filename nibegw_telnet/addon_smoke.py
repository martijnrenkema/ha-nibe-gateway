"""Smoke test of the app without a heat pump: simulated service console <-> run.py <-> nibe client (like HA).

Starts run.py as a separate process with its own options.json, the way the Supervisor does.
Everything runs on 127.0.0.1; nothing is sent to a device.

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
        "debug": True,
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
        "pump_host": " ", "pump_port": 23, "model": "F1255", "gateway_read_port": 10001,
        "gateway_write_port": 10001, "ha_listening_port": 9999, "write_allow": [], "push_registers": [],
        "push_interval": 30, "min_write_interval": 5, "max_writes_per_hour": 30}))
    r = subprocess.run([sys.executable, str(APP / "run.py")], env={**os.environ, "NIBEGW_DATA": str(data)},
                       capture_output=True, text=True, timeout=20)
    check("empty pump_host and duplicate port: exits with code 1", r.returncode == 1, r.returncode)
    check("message names pump_host and the ports", "pump_host" in r.stderr and "different" in r.stderr, r.stderr[-300:])


def main() -> None:
    config_check()
    asyncio.run(asyncio.wait_for(scenario(), 60))
    print("APP", "PASSED" if not failures else f"FAILED ({len(failures)}: {', '.join(failures)})")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
