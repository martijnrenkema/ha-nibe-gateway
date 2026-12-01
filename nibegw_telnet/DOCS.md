# Heat Pump Gateway for NIBE

This app (add-on) lets Home Assistant read and control a NIBE F1155 or F1255 heat pump directly.
It connects the official **NIBE Heat Pump** integration to the heat pump's built-in service
console over a regular network cable. No cloud account, no RS485 wiring and no MODBUS 40
accessory are needed. Everything stays on your own network.

> Older Home Assistant versions call apps *add-ons*; everything below works the same.

> **Please note:** this app is not made, endorsed or supported by NIBE. The service console
> is intended for installers. Use this app at your own risk.

```
Home Assistant ──UDP (127.0.0.1)──▶ this app ──TCP 23──▶ heat pump
 NIBE Heat Pump integration ◀─────── NibeGW protocol        service console
```

## Features

- **Automatic setup:** the app finds the heat pump on your network and adds the NIBE Heat
  Pump integration with the right settings.
- **Monitoring:** every value the integration supports, such as temperatures, degree minutes,
  compressor frequency, energy meters and operating hours.
- **Control:** a limited list of comfort settings, such as room temperature, heating curve and
  hot water. You decide which registers are writable.
- **Fast updates:** key values are pushed to Home Assistant every 30 seconds.
- **Safe writes:** every change is validated, rate limited, read back and logged. Safety
  settings can never be changed.
- **Status sensor:** shows whether the connection works, or what the problem is, such as a
  missing USB stick or an unreachable heat pump (needs an MQTT broker).

## Supported heat pumps

| Model | Status |
|---|---|
| NIBE F1255 | Tested (firmware 9240R2) |
| NIBE F1155 | Same register map and controller; expected to work |
| Other NIBE models | Not supported |

The heat pump must have a network connection and a USB port for the service key.

## Preparation

### 1. Service key on a USB stick

The service console only responds while a USB stick with a key file is inserted in the heat
pump.

1. Format a USB stick as **FAT32**.
2. In the root of the stick, create a file named exactly **`TELNET.KEY`**.
3. The file must contain only the word **`dextermorgan`**: all lowercase, no quotes, no spaces
   and no line break at the end. The file is exactly 12 bytes.
   - **Linux:** `printf 'dextermorgan' > /media/$USER/<stick>/TELNET.KEY`
   - **macOS:** `printf 'dextermorgan' > /Volumes/<stick>/TELNET.KEY`
   - **Windows:** open Notepad, type `dextermorgan` and do **not** press Enter. Choose
     *Save as*, set *Save as type* to *All files* and enter `TELNET.KEY` as the file name.
     Turn on *File name extensions* in File Explorer and make sure the file is not called
     `TELNET.KEY.txt`.

   On Linux and macOS, `wc -c TELNET.KEY` should print `12`.
4. Insert the stick into the heat pump's USB port and leave it there. A key symbol appears in
   the menu.

### 2. Network address for the heat pump

On a network with DHCP the heat pump gets an address by itself, and the app finds it. A fixed
address is still recommended, so the connection keeps working when your router hands out
different addresses: reserve the address in your router, or set it in the heat pump's network
settings (menu *internet → tcp/ip settings*), for example `10.77.0.100`, `255.255.255.0` and
`10.77.0.1`.

On a separate network without DHCP, such as the VLAN in the next step, a fixed address on the
heat pump is required.

### 3. Isolate the heat pump on your network (strongly recommended)

The service console has **no password**. Any device that can reach port 23 on the heat pump
can change every setting, including the ones this app protects. Put the heat pump on its
own network segment:

- its **own VLAN** with its own firewall zone;
- **only Home Assistant** may connect to the heat pump, on TCP port 23;
- the heat pump itself may **not reach the internet** or your other networks.

Example for a UniFi gateway:

1. Create a virtual network "NIBE", for example VLAN 77 with gateway `10.77.0.1/24`, with
   DHCP turned off.
2. Create a firewall zone "NIBE" and move the network into it.
3. Add one policy that allows the IP address of Home Assistant to reach the IP address of
   the heat pump on TCP port 23.
4. Check the default policies from the NIBE zone to *External* and *Gateway*. A new zone may
   allow this traffic; block it.
5. Set the heat pump's switch port to the NIBE network as native VLAN, with tagged VLANs set
   to *Block All* and PoE turned off.

No VLAN support on your router? Connect the heat pump to a second network adapter on the
machine that runs Home Assistant, for example. Avoid putting it directly on your home network.

## Installation

1. Install the app from **Settings → Apps → App store** and open the **Configuration** tab.
2. Choose how the app finds the heat pump:
   - **Same network as Home Assistant:** leave **Heat pump IP address** empty.
   - **Separate network (VLAN):** enter the IP address of the heat pump, or enter that network
     under **Networks to search**, for example `10.77.0.0/24`.

   The other settings can usually stay as they are.
3. Start the app and open the **Log** tab. When the app has to search, this takes less than a
   minute on your own network and a few minutes on a separate network. Then you should see a
   line ending in `RV = 9240, 35, 36`. This is the software version reported by your heat
   pump, and your numbers may differ. It means the service console is responding.
4. The app then adds the NIBE Heat Pump integration and shows a notification (see
   [Adding the NIBE Heat Pump integration](#adding-the-nibe-heat-pump-integration)).
5. Once everything works, turn on **Start on boot** and **Watchdog**.

### Finding the heat pump automatically

When **Heat pump IP address** is empty, the app searches the network Home Assistant is
connected to, or the networks under **Networks to search**. The search is careful:

- It only makes TCP connections to port 23.
- A NIBE service console stays silent after a connection is made. Devices that send anything
  first, such as a login prompt, are closed right away and never receive a command.
- Silent devices receive one command, `RV` (read the software version), and only a reply in
  the NIBE format counts. On Home Assistant's own network, `RV` is only sent to devices whose
  network module is known from NIBE heat pumps. Other silent devices are listed in the log,
  so you can enter the right address yourself.
- A separate network is searched slowly (two addresses at a time), so a firewall with
  intrusion prevention does not mistake it for a port scan. A /24 network takes about three
  minutes. Networks larger than /22 are refused.

The address that was found is remembered in `/data/discovered.json`. At the next start the
app checks that address first and only searches again if the heat pump no longer answers
there. If nothing is found, the app shows a notification with the likely cause and searches
again every 15 minutes (every hour for separate networks).

### Configuration options

| Option | Default | Description |
|---|---|---|
| Heat pump IP address | empty | Empty: the app searches for the heat pump. Otherwise the address from step 2. |
| Networks to search | empty | Only used when the IP address is empty. For a heat pump on a separate network, for example `10.77.0.0/24`. Empty: the network Home Assistant is connected to. |
| Service console port | 23 | Only change this if you use port forwarding. |
| Model | F1255 | F1155 and F1255 share the same register map. |
| Gateway read / write port | 10001 / 10002 | You enter these in the integration (see below). |
| Home Assistant listening port | 9999 | Must match *Local listening port* in the integration. |
| Writable registers | see below | Registers Home Assistant is allowed to change. |
| Telegram registers | 20 registers | Values the gateway pushes without being asked. |
| Telegram interval | 30 s | How often the telegram registers are pushed. |
| Minimum time between changes | 2 s | A faster change waits for the rest of this time (at most 3 s, because Home Assistant waits 5 s for an answer); with a longer setting, a change that would have to wait longer is refused. |
| Maximum changes per hour | 30 | Protects against automations that keep writing. |
| Add the integration automatically | on | Adds the NIBE Heat Pump integration once, when the heat pump responds and the integration is not set up yet. |
| Debug logging | off | Logs every console command with its response and duration. Only turn this on while troubleshooting, because the log grows quickly. |

## Adding the NIBE Heat Pump integration

The app adds the integration by itself as soon as the heat pump responds, unless it is
already set up. You get a notification when it is done. This happens only once: if you remove
the integration later, the app does not add it again. Turn off **Add the integration
automatically** if you prefer to do it yourself.

To add it by hand, or if the automatic setup fails (the notification says why):

1. Go to **Settings → Devices & services → Add integration** and select **NIBE Heat Pump**.
2. Choose **NibeGW** and enter:

   | Field | Value |
   |---|---|
   | Model of heat pump | F1255 or F1155 (same register map) |
   | Remote address | `127.0.0.1` |
   | Local listening port | `9999` |
   | Remote read port | `10001` |
   | Remote write port | `10002` |

   The app also prints these values in its log when it starts.
3. While setting up, the integration tests the connection by reading the "alarm reset"
   register and writing 0 to it. If the value is already 0, the app confirms the write
   without sending anything to the heat pump. Otherwise it refuses the write, and the
   integration accepts that as well.
4. The integration creates hundreds of entities, most of them disabled by default. Enable the
   ones you need under **Devices → your heat pump**.

## Status sensor

With an MQTT broker installed (the **Mosquitto broker** app with the MQTT integration), the app
adds the device **Heat Pump Gateway for NIBE** with the sensor `sensor.nibe_gateway_status`.
It shows whether the connection to the heat pump works, or what is wrong:

| State | Meaning |
|---|---|
| Running | The service console answers. |
| Starting | The app has started and is connecting to the service console. |
| Searching | The app is searching for the heat pump on the network. |
| Heat pump not found | The search found no NIBE heat pump. |
| Heat pump unreachable | No connection to the heat pump: network cable unplugged, heat pump without power, or a network problem. The app cannot tell these apart. |
| USB stick missing | The heat pump accepts the connection but closes it without answering. This is what the service console does without the USB stick with `TELNET.KEY`. |
| Console not responding | The service console accepts the connection but does not answer in time. |
| Console error | Unexpected answer from the service console. |
| Gateway error | The app stopped by an error and restarts in 30 seconds. |
| Unavailable | The app is not running (stopped or crashed). |

The attribute `problem` explains the state in a sentence, `detail` gives the technical error,
`heat_pump` the address and `since` the time the state began. The state changes as soon as
the app notices: within one telegram interval (30 seconds) when telegrams are on.

The heat pump reads the USB stick when it starts. If you remove the stick while it is running,
the console probably keeps working until the next restart or power cut of the heat pump (not
tested), so the sensor would only show **USB stick missing** from that moment.

Example automation that sends a message to your phone when the connection is down for 10
minutes:

```yaml
triggers:
  - trigger: state
    entity_id: sensor.nibe_gateway_status
    not_to: Running
    for: "00:10:00"
actions:
  - action: notify.mobile_app_your_phone
    data:
      title: Heat pump
      message: >-
        {{ states('sensor.nibe_gateway_status') }}:
        {{ state_attr('sensor.nibe_gateway_status', 'problem') or 'the app is not running' }}
```

Without an MQTT broker the app works the same, only without this sensor. The log then says
`status sensor off: no MQTT broker found`.

## Control and safety

By default, Home Assistant may change these registers:

| Register | Setting | Entity in Home Assistant |
|---|---|---|
| 47398 | Room temperature setpoint, climate system 1 | climate, number |
| 47011 | Heating curve offset, climate system 1 | number |
| 47007 | Heating curve, climate system 1 | number |
| 47041 | Hot water comfort mode | select |
| 48132 | Temporary lux (extra hot water) | select |
| 48043 | Holiday mode | switch |

Holiday mode (48043) uses the holiday settings from the heat pump's menu 4.7 (room temperature and
hot water mode during the holiday). Turn it off yourself, or with an automation, when you come
back; do not count on the dates in that menu to end it. Some firmware stores "on" as 10; the app
reports that as on.

Every change is checked as follows:

- **Always refused:** read-only registers, unknown registers and safety settings (legionella,
  limits, compressor, brine, auxiliary heating, alarms), even if you add them to the list.
- **Validated:** the value must be within the register's range, and a choice must be a valid
  option.
- **Rate limited:** at least 2 seconds between changes to the same setting (a quicker change waits) and at most 30 changes per hour.
- **Read back:** after each change the app reads the value back and pushes it to Home
  Assistant immediately. A refused change therefore snaps back to the real value within a
  second.
- **No duplicates:** if the requested value is already set, nothing is sent to the heat pump.

In *heat/cool* mode, the Home Assistant thermostat also sends the cooling setpoint. That
register is not on the list. As long as its value does not change, it is accepted without
anything being written. For the same reason the thermostat mode (off, heat only) cannot be
changed.

Want to make another register writable? Look up what it does in your heat pump's manual
first, then add its number to **Writable registers**. At startup the log lists every register
in that list together with the result of the check.

## Troubleshooting

| Symptom | Likely cause | Solution |
|---|---|---|
| Log shows `No NIBE heat pump was found` | Cable, USB key, or the heat pump is on another network | Check the cable and the key symbol in the menu. For a separate network, enter the IP address or the network under **Networks to search**. |
| Log shows `Port 23 on ... is open, but the network module is not one known from NIBE heat pumps` | The app did not recognise the network module of your heat pump | Enter the IP address shown in the log under **Heat pump IP address**. |
| Log shows `Port 23 on ... accepts connections but does not answer` | USB stick with `TELNET.KEY` missing or incorrect | See the row about the USB stick below. |
| Log shows that the console cannot be reached | Wrong IP address, loose cable, firewall blocking, or heat pump switched off | Check the IP address on the heat pump's display and the firewall policy from Home Assistant to TCP port 23. |
| Console connects but does not respond, or drops the connection immediately | USB stick with `TELNET.KEY` missing or incorrect | Check for the key symbol in the menu. Recreate the file: it must contain only `dextermorgan`, without a line break (12 bytes). |
| Integration times out during setup | Wrong ports, or app not running | Use `127.0.0.1`, `10001`, `10002` and `9999`, and check that the app is running. |
| Integration was not added automatically | Shown in the notification and the log | Add it by hand with the values from the log, or use the link in the notification. |
| A change snaps back | Register not on the list, value out of range, or changes too fast | The app log has a line starting with `write` that gives the reason. |
| Entities are unavailable | App stopped, or heat pump unreachable | Check the status sensor and the app log. With Watchdog enabled the app restarts automatically. |
| Status sensor shows `USB stick missing` | The heat pump started without the USB stick, or the file is wrong | Put the stick back and check for the key symbol in the menu. |
| Status sensor shows `Heat pump unreachable` | Network cable, power of the heat pump, or network | Check the cable at both ends and the link light, and whether the heat pump is on. |
| No status sensor | No MQTT broker | Install the Mosquitto broker app and the MQTT integration, then restart this app. |

### Reading the log

The app log shows the startup, changes in the console connection, every change with its
result, and a line with statistics every 5 minutes (read requests, telegrams, successful and
refused writes, connections). A change looks like this:

```
nibegw-telnet: write 47398 Room sensor setpoint S1: 20 -> 20.5, OK: written and read back
nibegw-telnet: write 47019 Max Supply System 1: 45 -> 50, REFUSED: refused: register is not on the writable list
```

### Debug logging

Turn on **Debug logging** on the Configuration tab and restart the app. The log then also
shows every command sent to the service console, with the response and how long it took:

```
nibegw-telnet: debug: console RI 47398 -> 200 (38 ms)
```

Asking for help? Turn on debug logging, reproduce the problem, and share the log. Turn it off
again afterwards: Home Assistant reads every few seconds, so the log grows quickly.

All changes and refusals are also recorded in `/data/nibegw-telnet.jsonl` and
`/data/audit.jsonl` inside the app.

## Privacy

The app only connects to your heat pump, to Home Assistant on the same machine and, for the
status sensor, to the MQTT broker that Home Assistant provides. While
searching for the heat pump, it also connects to port 23 of the addresses in the searched
networks, as described above. It sends nothing to the internet and does not use any cloud
service or account.

## Technical details

- Towards Home Assistant the app behaves like a NibeGW (UDP, gateway address 0x20). Towards
  the heat pump it uses the service console commands `RV`, `RI` (read, up to 10 registers per
  command) and `WI` (write). No other commands are sent.
- The app keeps a single connection to the console and reconnects automatically if it
  drops.
- The app answers register 48852 (word order) itself, so 32-bit values are correct without
  extra settings.
- The UDP ports only listen on 127.0.0.1, so other devices on your network cannot use the
  gateway.
- Access to the Home Assistant API is only used to check whether the NIBE Heat Pump
  integration exists, to add it through its normal setup, and to show notifications.
- The status sensor uses MQTT discovery with retained messages. The broker publishes
  `offline` as the app's last will, so the sensor becomes unavailable when the app stops or
  crashes. The Supervisor provides the broker address and login (`mqtt:want`).
