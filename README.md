<p align="center">
  <img src="nibegw_telnet/logo.png" alt="Heat Pump Gateway for NIBE" width="500">
</p>

# Heat Pump Gateway for NIBE

A Home Assistant app (add-on) that connects the official **NIBE Heat Pump** integration to a
**NIBE F1155 or F1255** through the heat pump's built-in service console, over a regular
network cable. Everything runs locally: no cloud account, no RS485 wiring and no MODBUS 40
accessory.

[![Open your Home Assistant instance and add this repository.](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fmartijnrenkema%2Fha-nibe-gateway)

## Features

- **Automatic setup:** the app finds the heat pump on your network and adds the NIBE Heat Pump
  integration with the right settings.
- **Monitoring:** every value the NIBE Heat Pump integration supports, such as temperatures,
  degree minutes, compressor frequency, energy meters and operating hours.
- **Control:** comfort settings such as room temperature, heating curve and hot water, limited
  to a list of registers you choose.
- **Safe writes:** values are validated and rate limited, every change is read back and
  logged, and safety settings can never be changed.
- **Fast updates:** key values are pushed to Home Assistant every 30 seconds.
- **Status sensor:** shows whether the connection works, or what is wrong, such as a missing USB
  stick or an unreachable heat pump (with an MQTT broker).
- **Fully local:** the app only talks to your heat pump and to Home Assistant.

## How it works

```
Home Assistant ──UDP (127.0.0.1)──▶ this app ──TCP 23──▶ heat pump
 NIBE Heat Pump integration ◀─────── NibeGW protocol      service console
```

To the NIBE Heat Pump integration the app looks like a NibeGW gateway. It translates every read
and write into service console commands (`RV`, `RI`, `WI`) on the heat pump.

## Requirements

- A NIBE F1255 (tested, firmware 9240R2) or F1155 (same register map) with a network connection.
- A USB stick in the heat pump with a file `TELNET.KEY` that contains only the word
  `dextermorgan` (no line break).
- A network connection for the heat pump, preferably on an isolated network segment with a fixed
  IP address. The service console has no password.
- Home Assistant OS or a Supervised installation on amd64 or aarch64.

## Installation

1. Click the button above. Or open **Settings → Apps → App store**, choose **⋮ → Repositories**
   and add `https://github.com/martijnrenkema/ha-nibe-gateway`.
2. Install **Heat Pump Gateway for NIBE** and start it. On the same network as Home Assistant,
   the app finds the heat pump and sets up the integration by itself.
3. The [documentation](nibegw_telnet/DOCS.md) covers the USB key, network isolation, a heat pump
   on a separate network, all options and troubleshooting.

## Development

The app contains a smoke test, an end-to-end test and a discovery test. They use a simulated
service console and Home Assistant API on 127.0.0.1 and never contact a real heat pump:

```
python nibegw_telnet/addon_smoke.py
python nibegw_telnet/tests/nibe_telnet_e2e.py
python nibegw_telnet/tests/nibe_discovery_test.py
```

Install the dependencies first with `pip install -r nibegw_telnet/requirements.txt`.

## License

MIT, see [LICENSE](LICENSE). The app uses the [nibe](https://github.com/yozik04/nibe) library
(LGPL-3.0), the same library the Home Assistant integration uses.

## Disclaimer

This project is not made, endorsed or supported by NIBE. The service console is intended for
installers. Use at your own risk.
