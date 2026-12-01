"""Tests for plab.nibe_discovery with simulated devices on 127.0.0.1; nothing leaves this machine.

  python tests/nibe_discovery_test.py
"""
from __future__ import annotations

import asyncio
import ipaddress
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from plab import nibe_discovery as d  # noqa: E402

failures: list[str] = []


def check(name: str, ok: bool, detail="") -> None:
    print(f"  {'OK  ' if ok else 'FAIL'} {name}{'' if ok else f'  ({detail})'}")
    if not ok:
        failures.append(name)


ROUTE = """Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT
enp2s0\t00000000\t010200C0\t0003\t0\t0\t100\t00000000\t0\t0\t0
enp2s0\t000200C0\t00000000\t0001\t0\t0\t100\t00FFFFFF\t0\t0\t0
hassio\t00201EAC\t00000000\t0001\t0\t0\t0\t00FEFFFF\t0\t0\t0
docker0\t00E81EAC\t00000000\t0001\t0\t0\t0\t00FEFFFF\t0\t0\t0
tailscale0\t00000064\t00000000\t0001\t0\t0\t0\t0000C0FF\t0\t0\t0
eth1\t00004D0A\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0
"""
ARP = """IP address       HW type     Flags       HW address            Mask     Device
192.0.2.50     0x1         0x2         68:27:19:00:00:01     *        enp2s0
192.0.2.60     0x1         0x2         aa:bb:cc:dd:ee:ff     *        enp2s0
192.0.2.70     0x1         0x0         00:00:00:00:00:00     *        enp2s0
"""


def unit_checks() -> None:
    nets = d.local_networks(ROUTE)
    check("local networks: LAN and eth1, without docker/hassio/tailscale/default route",
          [str(n) for n in nets] == ["192.0.2.0/24", "10.77.0.0/24"], nets)
    nets, errors = d.parse_networks("10.77.0.0/24, 10.77.0.100 ; nonsense 10.0.0.0/8")
    check("parse networks: valid ones kept", [str(n) for n in nets] == ["10.77.0.0/24", "10.77.0.100/32"], nets)
    check("parse networks: invalid and too large reported", len(errors) == 2 and "nonsense" in errors[0]
          and "too large" in errors[1], errors)
    check("a /24 has 254 hosts", len(d.hosts([ipaddress.IPv4Network("10.77.0.0/24")])) == 254)
    check("a /32 is the address itself", d.hosts([ipaddress.IPv4Network("10.77.0.100/32")]) == ["10.77.0.100"])
    local = d.local_networks(ROUTE)
    check("subnet of a local network counts as local", d.is_local(ipaddress.IPv4Network("192.0.2.96/28"), local))
    check("other network counts as routed", not d.is_local(ipaddress.IPv4Network("10.88.0.0/24"), local))
    check("MAC from the ARP table", d.mac_of("192.0.2.50", ARP) == "68:27:19:00:00:01")
    check("incomplete ARP entry = unknown", d.mac_of("192.0.2.70", ARP) is None)
    check("RV reply recognised", bool(d.RV_RE.match("9240, 35, 36")) and not d.RV_RE.match("login:"))


async def serve(handler):
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def nibe(reader, writer):  # silent, answers RV
    try:
        line = await reader.readuntil(b"\n")
        writer.write(b"9240, 35, 36\r\n" if line.strip() == b"RV" else b"?\r\n")
        await writer.drain()
        await reader.read(10)
    except (asyncio.IncompleteReadError, ConnectionError):
        pass
    writer.close()


async def nibe_iac(reader, writer):  # telnet negotiation first, then silent; answers RV
    writer.write(b"\xff\xfb\x01\xff\xfb\x03")
    await writer.drain()
    await nibe(reader, writer)


async def banner(reader, writer):  # router or printer with a login prompt
    writer.write(b"\xff\xfb\x01login: ")
    await writer.drain()
    received.append(await reader.read(100))
    writer.close()


async def no_key(reader, writer):  # NIBE without the USB key: accepts and closes
    writer.close()


async def other_silent(reader, writer):  # silent device with a different reply
    try:
        await reader.readuntil(b"\n")
        writer.write(b"ERROR\r\n")
        await writer.drain()
    except (asyncio.IncompleteReadError, ConnectionError):
        pass
    writer.close()


received: list[bytes] = []


async def probe_checks() -> None:
    unknown_mac = lambda host: None                      # routed: MAC unknown  # noqa: E731
    wrong_mac = lambda host: "aa:bb:cc:dd:ee:ff"         # local: not a NIBE module  # noqa: E731
    nibe_mac = lambda host: "68:27:19:00:00:01"          # local: NIBE module  # noqa: E731
    servers = {}
    for name, h in (("nibe", nibe), ("nibe_iac", nibe_iac), ("banner", banner), ("no_key", no_key),
                    ("other", other_silent)):
        servers[name] = await serve(h)
    port = {k: v[1] for k, v in servers.items()}
    kw = {"silence": 0.3, "reply_timeout": 1.0}

    r = await d.probe("127.0.0.1", port["nibe"], mac_lookup=unknown_mac, **kw)
    check("NIBE recognised (routed, MAC unknown)", r and r.state == "nibe" and r.detail == "9240, 35, 36", r)
    r = await d.probe("127.0.0.1", port["nibe"], mac_lookup=nibe_mac, **kw)
    check("NIBE recognised (local, NIBE MAC)", r and r.state == "nibe", r)
    r = await d.probe("127.0.0.1", port["nibe_iac"], mac_lookup=unknown_mac, **kw)
    check("telnet negotiation alone still counts as silent", r and r.state == "nibe", r)
    r = await d.probe("127.0.0.1", port["nibe"], mac_lookup=wrong_mac, **kw)
    check("silent device with another MAC: not probed", r and r.state == "silent", r)
    r = await d.probe("127.0.0.1", port["banner"], mac_lookup=unknown_mac, **kw)
    await asyncio.sleep(0.1)
    check("device with a login prompt: other, and never receives RV", r and r.state == "other"
          and not any(b"RV" in x for x in received), (r, received))
    r = await d.probe("127.0.0.1", port["no_key"], mac_lookup=unknown_mac, **kw)
    check("accepts and closes: possibly a NIBE without the USB key", r and r.state == "no_key", r)
    r = await d.probe("127.0.0.1", port["other"], mac_lookup=unknown_mac, **kw)
    check("silent device with a different reply: other", r and r.state == "other" and "ERROR" in r.detail, r)
    for s, _ in servers.values():
        s.close()

    # Closed port: nothing listens.
    closed_srv, closed_port = await serve(nibe)
    closed_srv.close()
    await closed_srv.wait_closed()
    check("closed port: no result", await d.probe("127.0.0.1", closed_port, **kw) is None)

    # search() over a /32 network.
    srv, p = await serve(nibe)
    found = await d.search([ipaddress.IPv4Network("127.0.0.1/32")], p, mac_lookup=unknown_mac, **kw)
    check("search finds the NIBE", [r.host for r in found if r.state == "nibe"] == ["127.0.0.1"], found)
    srv.close()


def main() -> None:
    unit_checks()
    asyncio.run(asyncio.wait_for(probe_checks(), 30))
    print("DISCOVERY", "PASSED" if not failures else f"FAILED ({len(failures)}: {', '.join(failures)})")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
