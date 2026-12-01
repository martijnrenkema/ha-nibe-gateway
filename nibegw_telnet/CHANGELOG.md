# Changelog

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
