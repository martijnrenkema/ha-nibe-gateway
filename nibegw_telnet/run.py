"""Entry point of the app: reads /data/options.json and starts the gateway (plab/nibegw_telnet.py).

Without an IP address the app searches for the heat pump (plab/nibe_discovery.py) and remembers
it in /data/discovered.json. Once the console responds, it adds the NIBE Heat Pump integration to
Home Assistant if that is not set up yet. With an MQTT broker it also publishes a status sensor
(status_sensor.py). UDP only listens on 127.0.0.1 (Home Assistant runs on the same host); logs and
the audit trail are written to /data.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from plab import nibe_discovery, nibegw, nibegw_telnet
import status_sensor as st

DATA = Path(os.environ.get("NIBEGW_DATA", "/data"))  # only different in the smoke test
LOG = DATA / "nibegw-telnet.jsonl"
AUDIT = DATA / "audit.jsonl"
CACHE = DATA / "discovered.json"
ADDED = DATA / "integration_added"  # the app added the integration once; never again
HA_API = os.environ.get("NIBEGW_HA_API", "http://supervisor/core/api")
SUPERVISOR = os.environ.get("NIBEGW_SUPERVISOR", "http://supervisor")
MAX_BYTES = 10_000_000
RETRY_LOCAL = 15 * 60     # seconds between searches when nothing was found (own network)
RETRY_ROUTED = 60 * 60    # idem when listed networks are searched (slow, may look like a scan)
ADD_LINK = "/config/integrations/dashboard/add?domain=nibe_heatpump"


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
    ports = [o.get("gateway_read_port"), o.get("gateway_write_port"), o.get("ha_listening_port")]
    if len(set(ports)) != 3:
        errors.append("The gateway read port, gateway write port and Home Assistant listening port must be "
                      f"three different numbers; now: {ports}.")
    _, net_errors = nibe_discovery.parse_networks(o.get("search_networks") or "")
    errors += [f"Networks to search: {e}." for e in net_errors]
    return errors


# ---------- Home Assistant API ----------

def ha(method: str, path: str, body=None, timeout: float = 30, base: str = HA_API):
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        raise RuntimeError("no access to the Home Assistant API")
    req = urllib.request.Request(base + path, method=method,
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        text = r.read()
    return json.loads(text) if text else None


def notify(message: str) -> None:
    try:
        ha("POST", "/services/persistent_notification/create",
           {"notification_id": "nibegw_telnet", "title": "Heat Pump Gateway for NIBE", "message": message})
    except Exception as e:  # noqa: BLE001 - a notification is a convenience
        say(f"could not show a notification in Home Assistant: {e}")


def mqtt_service() -> dict | None:
    """Address and login of the MQTT broker from the Supervisor, or None without a broker."""
    try:
        return (ha("GET", "/services/mqtt", base=SUPERVISOR, timeout=10) or {}).get("data") or None
    except (urllib.error.URLError, RuntimeError, ValueError, OSError):
        return None


def app_version() -> str:
    try:
        return ha("GET", "/addons/self/info", base=SUPERVISOR, timeout=10)["data"]["version"]
    except Exception:  # noqa: BLE001
        commit = Path(__file__).with_name("BUILD_COMMIT")
        return commit.read_text().strip() if commit.exists() else "?"


def manual_steps(o: dict) -> str:
    return (f"[Add the NIBE Heat Pump integration]({ADD_LINK}), choose **NibeGW** and enter: remote address "
            f"`127.0.0.1`, local listening port `{o['ha_listening_port']}`, remote read port "
            f"`{o['gateway_read_port']}`, remote write port `{o['gateway_write_port']}`.")


def setup_integration(o: dict) -> None:
    """Add the NIBE Heat Pump integration through its normal config flow, unless it already exists."""
    flow_id = None
    try:
        entries = ha("GET", "/config/config_entries/entry?domain=nibe_heatpump") or []
        if entries:
            titles = ", ".join(repr(e.get("title")) for e in entries)
            say(f"NIBE Heat Pump integration already set up ({titles}); nothing to do")
            return
        if ADDED.exists():
            say("the NIBE Heat Pump integration was removed after this app added it; not adding it again. "
                f"To add it yourself: {manual_steps(o)}")
            return
        say("adding the NIBE Heat Pump integration to Home Assistant ...")
        flow = ha("POST", "/config/config_entries/flow", {"handler": "nibe_heatpump", "show_advanced_options": False})
        flow_id = flow["flow_id"]
        if flow.get("type") == "menu":
            flow = ha("POST", f"/config/config_entries/flow/{flow_id}", {"next_step_id": "nibegw"})
        if flow.get("type") != "form" or flow.get("step_id") != "nibegw":
            raise RuntimeError(f"unexpected step {flow.get('type')}/{flow.get('step_id')}")
        result = ha("POST", f"/config/config_entries/flow/{flow_id}", {
            "model": o["model"], "ip_address": "127.0.0.1", "listening_port": o["ha_listening_port"],
            "remote_read_port": o["gateway_read_port"], "remote_write_port": o["gateway_write_port"]}, timeout=120)
        if result.get("type") == "create_entry":
            flow_id = None
            ADDED.write_text(time.strftime("%Y-%m-%dT%H:%M:%S%z"))
            title = result.get("title") or (result.get("result") or {}).get("title") or "NIBE Heat Pump"
            say(f"NIBE Heat Pump integration added: {title}")
            notify(f"The NIBE Heat Pump integration was added ({title}). Most entities are disabled by "
                   "default: enable the ones you need under Settings → Devices & services → NIBE Heat Pump.")
            return
        raise RuntimeError(f"the integration reported {result.get('errors') or result.get('type')}")
    except (urllib.error.URLError, RuntimeError, KeyError, ValueError, OSError) as e:
        if flow_id:  # do not leave a half-finished setup behind in Home Assistant
            try:
                ha("DELETE", f"/config/config_entries/flow/{flow_id}")
            except Exception:  # noqa: BLE001
                pass
        say(f"could not add the NIBE Heat Pump integration automatically: {e}")
        notify(f"The NIBE Heat Pump integration could not be added automatically ({e}). {manual_steps(o)}")


# ---------- finding the heat pump ----------

def read_cache() -> str | None:
    try:
        return json.loads(CACHE.read_text()).get("host")
    except (OSError, ValueError):
        return None


def find_pump(o: dict, status: st.StatusSensor) -> tuple[str | None, bool]:
    """Returns (host, routed search used). Logs every step in plain language."""
    port = o["pump_port"]
    cached = read_cache()
    if cached:
        r = asyncio.run(nibe_discovery.probe(cached, port))
        if r and r.state == "nibe":
            say(f"heat pump found again at {cached} (RV = {r.detail})")
            return cached, False
        say(f"the heat pump no longer answers at {cached}; searching again")
    listed, _ = nibe_discovery.parse_networks(o.get("search_networks") or "")
    local = nibe_discovery.local_networks()
    nets = listed or local
    routed = any(not nibe_discovery.is_local(n, local) for n in nets)
    if not nets:
        say("no network to search; enter the IP address of the heat pump on the Configuration tab")
        status.set(st.NOT_FOUND, "No network to search. Enter the IP address of the heat pump on the "
                   "Configuration tab of the app.")
        return None, routed
    where = "the listed networks" if listed else "the network Home Assistant is connected to"
    say(f"searching for the heat pump on {where}: {', '.join(map(str, nets))} (TCP port {port})")
    status.set(st.SEARCHING, f"Searching for the heat pump on {where}: {', '.join(map(str, nets))}.")
    slow = sum(n.num_addresses for n in nets if not nibe_discovery.is_local(n, local))
    if slow > 16:
        say(f"a separate network is searched slowly, to avoid looking like a port scan; this takes about "
            f"{max(1, round(slow * 0.75 / 60))} minutes")
    t0 = time.monotonic()
    results = []
    for net in nets:
        pace = nibe_discovery.LOCAL_PACE if nibe_discovery.is_local(net, local) else nibe_discovery.ROUTED_PACE
        results += asyncio.run(nibe_discovery.search([net], port, **pace))
    say(f"search finished in {time.monotonic() - t0:.0f} s")
    for r in results:
        if r.state != "nibe":
            say(f"  {r.host}: {r.detail}")
    nibes = [r for r in results if r.state == "nibe"]
    if len(nibes) == 1:
        host = nibes[0].host
        say(f"NIBE heat pump found at {host} (RV = {nibes[0].detail})")
        CACHE.write_text(json.dumps({"host": host, "rv": nibes[0].detail, "t": time.strftime("%Y-%m-%dT%H:%M:%S%z")}))
        if nibe_discovery.is_local(ipaddress.IPv4Network(host), local):
            say("note: the heat pump is on the same network as Home Assistant. The service console has no "
                "password, so every device on this network can change its settings. The documentation "
                "explains how to put it on a separate network.")
        return host, routed
    if len(nibes) > 1:
        hosts = ", ".join(r.host for r in nibes)
        say(f"several heat pumps found ({hosts}); enter the IP address of the one to use on the Configuration tab")
        notify(f"Several NIBE heat pumps were found ({hosts}). Enter the IP address of the one to use on the "
               "Configuration tab of the app and restart it.")
        status.set(st.NOT_FOUND, f"Several NIBE heat pumps were found ({hosts}). Enter the IP address of the "
                   "one to use on the Configuration tab of the app.")
        return None, routed
    no_key = [r.host for r in results if r.state == "no_key"]
    silent = [r.host for r in results if r.state == "silent"]
    if no_key:
        msg = (f"Port {port} on {', '.join(no_key)} accepts connections but does not answer. If that is your "
               "heat pump, check the USB stick: it needs a file TELNET.KEY that contains only the word "
               "dextermorgan, and a key symbol should appear in the menu of the heat pump.")
    elif silent:
        msg = (f"No NIBE heat pump was recognised on {', '.join(map(str, nets))}. Port {port} is open on "
               f"{', '.join(silent)}, but the network module is not one known from NIBE heat pumps, so the "
               "app did not query it. If one of these is your heat pump, enter its IP address on the "
               "Configuration tab of the app.")
    else:
        msg = (f"No NIBE heat pump was found on {', '.join(map(str, nets))}. Check the network cable and the "
               "USB stick with TELNET.KEY. If the heat pump is on another network, enter its IP address (or "
               "that network) on the Configuration tab of the app.")
    say(msg)
    notify(msg)
    status.set(st.USB_MISSING if no_key else st.NOT_FOUND, msg)
    return None, routed


def main() -> None:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # clean stop while searching or waiting
    status = st.StatusSensor(say, app_version())
    status.start(mqtt_service())
    try:
        gateway(status)
    finally:
        status.stop()


def gateway(status: st.StatusSensor) -> None:
    o = json.loads((DATA / "options.json").read_text())
    commit = Path(__file__).with_name("BUILD_COMMIT")
    say(f"version {commit.read_text().strip() if commit.exists() else '?'}")
    errors = check_options(o)
    if errors:
        for e in errors:
            say(f"settings: {e}")
        say("the app stops; correct the configuration and start it again")
        sys.exit(1)
    host = str(o.get("pump_host") or "").strip()
    if not host:
        say("no IP address configured; the app searches for the heat pump")
        while True:
            host, routed = find_pump(o, status)
            if host:
                break
            wait = RETRY_ROUTED if routed else RETRY_LOCAL
            say(f"searching again in {wait // 60} minutes (or restart the app)")
            time.sleep(wait)
    o["pump_host"] = host
    pump = f"{o['pump_host']}:{o['pump_port']}"
    status.set(st.STARTING, f"Connecting to the service console at {pump}.", heat_pump=pump)
    say(f"heat pump {pump} ({o['model']})")
    say(f"NIBE Heat Pump integration (NibeGW) settings: remote address 127.0.0.1, remote read port "
        f"{o['gateway_read_port']}, remote write port {o['gateway_write_port']}, local listening port "
        f"{o['ha_listening_port']}")
    debug = bool(o.get("debug"))
    if debug:
        say("debug logging on: every console command is logged with its response and duration")
    allowed, notes = nibegw.check_write_allowlist(o.get("write_allow", []), o["model"])
    for n in notes:
        say(f"writable registers: {n}")

    console_ready = threading.Event()

    def on_event(rec: dict) -> None:
        if rec.get("event") in ("console", "console_up"):
            console_ready.set()
            status.set(st.RUNNING)
        elif rec.get("event") == "console_down":
            kind = rec.get("kind") or "error"
            problem = nibegw_telnet.PROBLEMS.get(kind, kind)
            status.set(st.KIND_STATES.get(kind, st.CONSOLE_ERROR), f"{problem[0].upper()}{problem[1:]}.",
                       rec.get("error"))
        if rec.get("event") == "write":
            say(write_line(rec))
        elif debug and rec.get("event") in ("refused_source", "bad_request", "stop"):
            say(f"debug: {json.dumps(rec, ensure_ascii=False)}")

    if o.get("auto_setup_integration", True):
        def setup_when_ready() -> None:
            console_ready.wait()
            time.sleep(2)  # let the UDP ports settle
            setup_integration(o)
        threading.Thread(target=setup_when_ready, daemon=True).start()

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
            status.set(st.GATEWAY_ERROR, "The gateway stopped by an error and restarts in 30 seconds.", repr(e))
            time.sleep(30)


if __name__ == "__main__":
    main()
