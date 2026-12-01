# Heat Pump Gateway for NIBE

![Logo](logo.png)

Read and control a **NIBE F1155 or F1255** heat pump from Home Assistant, locally over a
regular network cable. This app connects the official *NIBE Heat Pump* integration to the
heat pump's service console. No cloud account, no RS485 wiring and no MODBUS 40 accessory are
needed.

- Monitor every value the integration supports
- Control comfort settings such as room temperature, heating curve and hot water
- Safe writes: only registers on your list, never safety settings, and every change is
  rate limited, read back and logged
- Fully local, no account required

What you need: a USB stick in the heat pump with a file `TELNET.KEY` that contains only the
word `dextermorgan`, and a fixed IP address for the heat pump, preferably on an isolated
network segment. The app documentation has step-by-step instructions.

*Not made, endorsed or supported by NIBE. Use at your own risk.*
