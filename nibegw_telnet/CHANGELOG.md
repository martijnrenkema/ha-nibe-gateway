# Changelog

## 1.4.0 – 1 December 2026

- **Status sensor:** with an MQTT broker (Mosquitto broker app), the app adds the device Heat
  Pump Gateway for NIBE with the sensor `sensor.nibe_gateway_status`. It shows `Running`, or
  the problem: `Heat pump unreachable` (network cable, power or network), `USB stick missing`
  (the console closes the connection without answering), `Console not responding`, and more.
  The attribute `problem` explains it in a sentence. When the app stops or crashes, the sensor
  becomes unavailable. See **Status sensor** in the documentation for an example automation.
- The log now names the likely cause when the console connection is lost, and logs a change of
  cause (for example from unreachable to USB stick missing).

## 1.3.2 – 1 December 2026

- **Thermostat steps no longer jump back:** clicking the setpoint up or down step by step sent a
  change sooner than the minimum time between changes, which was refused, so the setpoint jumped
  back half a degree. A quicker change now waits for the rest of that time (at most 3 seconds)
  and is then written.
- The default minimum time between changes is now 2 seconds (was 5). If you changed this option
  before, set it to 2 under **Configuration**; with 5, a change within 2 seconds is still refused.

## 1.3.1 – 1 December 2026

- **Holiday mode works:** an F1255 (firmware 9240R2) stores "on" for holiday mode as 10 instead
  of 1. The app now reports this as on, so the switch no longer becomes unavailable and turning
  holiday mode on is no longer reported as failed.

## 1.3.0 – 1 December 2026

- **Automatic discovery:** leave the heat pump's IP address empty and the app finds the heat
  pump on your network. For a heat pump on a separate network (VLAN), enter that network under
  the new option **Networks to search**. The address that was found is remembered.
- **Automatic integration setup:** once the heat pump responds, the app adds the NIBE Heat
  Pump integration with the right settings, if it is not set up yet. Only once; turn this off
  with the new option **Add the integration automatically**.
- Notifications in Home Assistant when the heat pump cannot be found, with the likely cause.
- The IP address is no longer required.

## 1.2.0 – 1 December 2026

- Every change and refusal now appears in the add-on log, with the values as Home Assistant
  shows them and the reason.
- New option **Debug logging**: logs every service console command with its response and
  duration.
- All log messages are now in English.

## 1.1.0 – 1 December 2026

- New name: Heat Pump Gateway for NIBE. New icon and logo.
- Complete documentation in English: preparation (including the `TELNET.KEY` file with
  `dextermorgan`), network isolation, configuration, integration setup, safety and
  troubleshooting.
- Configuration options translated into English and Dutch.
- Settings are checked at startup with a clear message: the heat pump's IP address is
  required, and the three UDP ports must be different.
- At startup the log shows the values to enter in the integration.

## 1.0.0 – 1 December 2026

- First release: NibeGW for the NIBE Heat Pump integration through the service console
  (TCP 23).
- List of writable registers, with range and option checks. Safety settings are always
  refused.
- Rate limits on changes; every change is read back.
- A telegram with the real value is pushed right after each change, so Home Assistant does
  not snap back.
- Periodic telegrams for fast updates.
- UDP listens on 127.0.0.1 only.
