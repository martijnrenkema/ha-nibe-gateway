"""Entry point of the app: reads /data/options.json and starts the gateway (plab/nibegw_telnet.py).

UDP only listens on 127.0.0.1 (Home Assistant runs on the same host); logs and the audit trail
are written to /data. Starting the app is the deliberate action that enables the gateway.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from plab import nibegw, nibegw_telnet

DATA = Path(os.environ.get("NIBEGW_DATA", "/data"))  # only different in the smoke test
LOG = DATA / "nibegw-telnet.jsonl"
AUDIT = DATA / "audit.jsonl"
MAX_BYTES = 10_000_000


def say(msg: str) -> None:
    print(f"nibegw-telnet: {msg}", file=sys.stderr, flush=True)


def audit(event: str, **fields) -> None:
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event, "source": "ha-addon", **fields}
    with open(AUDIT, "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def rotate(path: Path) -> None:
    if path.exists() and path.stat().st_size > MAX_BYTES:
        path.replace(path.with_name(path.name + ".1"))


def write_line(rec: dict) -> str:
    """One line per change for the app log, with values as Home Assistant shows them."""
    factor = rec.get("factor") or 1

    def show(v):
        return "?" if not isinstance(v, (int, float)) else f"{v / factor:g}"

    title = f" {rec['title']}" if rec.get("title") else ""
    status = "OK" if rec.get("ok") else "REFUSED"
    return f"write {rec.get('reg')}{title}: {show(rec.get('before'))} -> {show(rec.get('value'))}, {status}: {rec.get('result', '')}"


def check_options(o: dict) -> list[str]:
    """Configuration errors the user can fix, in plain language."""
    errors = []
    if not str(o.get("pump_host") or "").strip():
        errors.append("Enter the IP address of the heat pump on the Configuration tab (pump_host).")
    ports = [o.get("gateway_read_port"), o.get("gateway_write_port"), o.get("ha_listening_port")]
    if len(set(ports)) != 3:
        errors.append("The gateway read port, gateway write port and Home Assistant listening port must be "
                      f"three different numbers; now: {ports}.")
    return errors


def main() -> None:
    o = json.loads((DATA / "options.json").read_text())
    commit = Path(__file__).with_name("BUILD_COMMIT")
    say(f"version {commit.read_text().strip() if commit.exists() else '?'}")
    errors = check_options(o)
    if errors:
        for e in errors:
            say(f"settings: {e}")
        say("the app stops; correct the configuration and start it again")
        sys.exit(1)
    o["pump_host"] = str(o["pump_host"]).strip()
    say(f"heat pump {o['pump_host']}:{o['pump_port']} ({o['model']})")
    say(f"NIBE Heat Pump integration (NibeGW) settings: remote address 127.0.0.1, remote read port "
        f"{o['gateway_read_port']}, remote write port {o['gateway_write_port']}, local listening port "
        f"{o['ha_listening_port']}")
    debug = bool(o.get("debug"))
    if debug:
        say("debug logging on: every console command is logged with its response and duration")
    allowed, notes = nibegw.check_write_allowlist(o.get("write_allow", []), o["model"])
    for n in notes:
        say(f"writable registers: {n}")
    def on_event(rec: dict) -> None:
        if rec.get("event") == "write":
            say(write_line(rec))
        elif debug and rec.get("event") in ("refused_source", "bad_request", "stop"):
            say(f"debug: {json.dumps(rec, ensure_ascii=False)}")

    trace = (lambda s: say(f"debug: console {s}")) if debug else None
    while True:
        rotate(LOG)
        rotate(AUDIT)
        audit("addon_start", console=f"{o['pump_host']}:{o['pump_port']}", write_allow=sorted(allowed))
        try:
            nibegw_telnet.run(
                o["pump_host"], o["pump_port"], None, udp_bind="127.0.0.1",
                read_port=o["gateway_read_port"], write_port=o["gateway_write_port"], allow_from=(),
                write_allow=allowed, push_target=f"127.0.0.1:{o['ha_listening_port']}",
                push_regs=o.get("push_registers") or (), push_interval=o["push_interval"],
                min_write_interval=o["min_write_interval"], max_writes_per_hour=o["max_writes_per_hour"],
                model=o["model"], out=str(LOG), audit=audit, on_event=on_event, trace=trace)
            return  # clean stop (SIGTERM when the app is stopped)
        except Exception as e:  # noqa: BLE001 - keep the gateway running, like a service restart
            say(f"stopped by an error: {e!r}; retrying in 30 s")
            time.sleep(30)


if __name__ == "__main__":
    main()
