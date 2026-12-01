"""Status sensor of the app in Home Assistant, through MQTT discovery.

The sensor shows whether the gateway works ("Running") or what the problem is, for example "USB
stick missing" or "Heat pump unreachable", with an explanation in the attribute `problem`. It
needs an MQTT broker (the Mosquitto broker app); the Supervisor provides its address and login.
Without a broker the app works as before, only without this sensor.

All messages are retained, so the sensor survives a restart of Home Assistant or the broker. The
broker publishes "offline" as the last will when the app stops or crashes; Home Assistant then
shows the sensor as unavailable.
"""
from __future__ import annotations

import json
import threading
import time

PREFIX = "homeassistant"        # MQTT discovery prefix of Home Assistant
BASE = "nibegw_telnet"
STATE_TOPIC = f"{BASE}/status"
AVAILABILITY_TOPIC = f"{BASE}/availability"
CONFIG_TOPIC = f"{PREFIX}/sensor/{BASE}/status/config"
URL = "https://github.com/martijnrenkema/ha-nibe-gateway"

RUNNING = "Running"
STARTING = "Starting"
SEARCHING = "Searching"
NOT_FOUND = "Heat pump not found"
UNREACHABLE = "Heat pump unreachable"
USB_MISSING = "USB stick missing"
NO_REPLY = "Console not responding"
CONSOLE_ERROR = "Console error"
GATEWAY_ERROR = "Gateway error"
STATES = [RUNNING, STARTING, SEARCHING, NOT_FOUND, UNREACHABLE, USB_MISSING, NO_REPLY, CONSOLE_ERROR,
          GATEWAY_ERROR]
# ConsoleError.kind of the gateway -> state
KIND_STATES = {"unreachable": UNREACHABLE, "no_key": USB_MISSING, "no_reply": NO_REPLY, "error": CONSOLE_ERROR}


def discovery_config(version: str) -> dict:
    return {
        "name": "Status",
        "unique_id": f"{BASE}_status",
        "default_entity_id": "sensor.nibe_gateway_status",
        "icon": "mdi:heat-pump-outline",
        "device_class": "enum",
        "options": STATES,
        "state_topic": STATE_TOPIC,
        "value_template": "{{ value_json.state }}",
        "json_attributes_topic": STATE_TOPIC,
        "json_attributes_template": "{{ {'problem': value_json.problem, 'detail': value_json.detail, "
                                    "'heat_pump': value_json.heat_pump, 'since': value_json.since} | tojson }}",
        "availability_topic": AVAILABILITY_TOPIC,
        "device": {"identifiers": [BASE], "name": "Heat Pump Gateway for NIBE", "model": "Service console gateway",
                   "sw_version": version},
        "origin": {"name": "Heat Pump Gateway for NIBE", "sw_version": version, "support_url": URL},
    }


class StatusSensor:
    """set() can be called from any thread; publishing happens in the MQTT client's own thread."""

    def __init__(self, say, version: str):
        self.say = say
        self.version = version
        self.client = None
        self.lock = threading.Lock()
        self.current: dict = {"state": STARTING, "problem": None, "detail": None, "heat_pump": None,
                              "since": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        self.connected_once = False

    def start(self, service: dict | None) -> None:
        """service: the Supervisor's MQTT service (host, port, username, password, ssl), or None."""
        if not service:
            self.say("status sensor off: no MQTT broker found (install the Mosquitto broker app to get it)")
            return
        try:
            import paho.mqtt.client as mqtt
        except ImportError:
            self.say("status sensor off: MQTT client library missing")
            return
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"{BASE}_app")
        if service.get("username"):
            c.username_pw_set(service["username"], service.get("password"))
        if service.get("ssl"):
            c.tls_set()
        c.will_set(AVAILABILITY_TOPIC, "offline", qos=1, retain=True)
        c.reconnect_delay_set(1, 60)
        c.on_connect = self._on_connect
        c.on_disconnect = self._on_disconnect
        self.client = c
        host, port = service["host"], int(service.get("port") or 1883)
        try:
            c.connect_async(host, port, keepalive=60)
            c.loop_start()
        except Exception as e:  # noqa: BLE001 - the sensor is optional; the gateway keeps working
            self.say(f"status sensor off: cannot connect to the MQTT broker {host}:{port}: {e}")
            self.client = None

    def _on_connect(self, client, userdata, flags, reason_code, properties=None) -> None:
        if reason_code.is_failure:
            self.say(f"status sensor: MQTT broker refused the connection: {reason_code}")
            return
        if not self.connected_once:
            self.say("status sensor: connected to the MQTT broker (entity sensor.nibe_gateway_status)")
            self.connected_once = True
        client.publish(CONFIG_TOPIC, json.dumps(discovery_config(self.version)), qos=1, retain=True)
        client.publish(AVAILABILITY_TOPIC, "online", qos=1, retain=True)
        with self.lock:
            client.publish(STATE_TOPIC, json.dumps(self.current), qos=1, retain=True)

    def _on_disconnect(self, client, userdata, flags, reason_code, properties=None) -> None:
        if reason_code.is_failure:
            self.say(f"status sensor: connection to the MQTT broker lost ({reason_code}); reconnecting")

    def set(self, state: str, problem: str | None = None, detail: str | None = None,
            heat_pump: str | None = None) -> None:
        with self.lock:
            new = {**self.current, "state": state, "problem": problem, "detail": detail}
            if heat_pump:
                new["heat_pump"] = heat_pump
            if new["state"] != self.current["state"]:
                new["since"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            if new == self.current:
                return
            self.current = new
            if self.client is not None and self.client.is_connected():
                self.client.publish(STATE_TOPIC, json.dumps(new), qos=1, retain=True)

    def stop(self) -> None:
        """Clean stop: the sensor becomes unavailable in Home Assistant."""
        c, self.client = self.client, None
        if c is None:
            return
        try:
            if c.is_connected():
                c.publish(AVAILABILITY_TOPIC, "offline", qos=1, retain=True).wait_for_publish(3)
            c.disconnect()
        except Exception:  # noqa: BLE001
            pass
        c.loop_stop()
