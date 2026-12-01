"""Find the service console of a NIBE F series heat pump on the network.

A NIBE service console (TCP 23) sends nothing after a connection is made and answers "RV" with
its software version, for example "9240, 35, 36". Without the USB key (TELNET.KEY) it accepts the
connection and closes it without answering.

What the search sends:
- Only TCP connections to the console port (23).
- The "RV" command only to hosts that stay silent after connecting. Devices that send anything
  first (a login prompt, a banner) never receive a command.
- When the MAC address of a host is known (same network segment as Home Assistant), "RV" is only
  sent if the MAC address belongs to a network module used in NIBE heat pumps. Other silent
  devices are reported, but not probed.
- Hosts in routed networks have no known MAC address. Those networks are only searched when the
  user lists them, and slowly, because a firewall with intrusion prevention may see a fast search
  as a port scan.

Command line (for testing):
  python -m plab.nibe_discovery [network ...] [--port 23] [--concurrency N] [--interval S]
Without networks it searches the networks this machine is directly connected to.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import ipaddress
import re
import socket
import struct
import time
from dataclasses import dataclass

PORT = 23
NIBE_OUIS = {"68:27:19"}   # Microchip network module, found in the F1255 (firmware 9240R2)
RV_RE = re.compile(r"^\d{3,5}(\s*,\s*\d+){2}$")
TELNET_IAC = re.compile(rb"\xff[\xfb-\xfe].|\xff[\xf0-\xfa]", re.S)
MAX_ADDRESSES = 1024       # largest network that will be searched (/22)
EXCLUDED_IFACES = ("lo", "docker", "hassio", "veth", "br-", "tailscale", "wg", "tun", "zt")
LOCAL_PACE = {"concurrency": 32, "interval": 0.0}
ROUTED_PACE = {"concurrency": 2, "interval": 0.5}


@dataclass
class Result:
    host: str
    state: str          # "nibe", "no_key", "silent" (not probed) or "other"
    detail: str = ""


def local_networks(route_text: str | None = None) -> list[ipaddress.IPv4Network]:
    """IPv4 networks this machine is directly connected to, from /proc/net/route."""
    if route_text is None:
        try:
            with open("/proc/net/route") as f:
                route_text = f.read()
        except OSError:
            return []
    nets: list[ipaddress.IPv4Network] = []
    for line in route_text.splitlines()[1:]:
        f = line.split()
        if len(f) < 8 or f[0].startswith(EXCLUDED_IFACES):
            continue
        dest, gateway, mask = (int(x, 16) for x in (f[1], f[2], f[7]))
        if gateway != 0 or mask == 0:
            continue
        net = ipaddress.IPv4Network((socket.inet_ntoa(struct.pack("<I", dest)),
                                     socket.inet_ntoa(struct.pack("<I", mask))), strict=False)
        if net.is_loopback or net.is_link_local or net.num_addresses > MAX_ADDRESSES or net in nets:
            continue
        nets.append(net)
    return nets


def parse_networks(text: str) -> tuple[list[ipaddress.IPv4Network], list[str]]:
    """'10.77.0.0/24, 192.0.2.10' -> (networks, errors in plain language)."""
    nets, errors = [], []
    for part in re.split(r"[,;\s]+", (text or "").strip()):
        if not part:
            continue
        try:
            net = ipaddress.IPv4Network(part, strict=False)
        except ValueError:
            errors.append(f"'{part}' is not a valid IPv4 network (example: 10.77.0.0/24)")
            continue
        if net.num_addresses > MAX_ADDRESSES:
            errors.append(f"{net} is too large to search (at most /22, {MAX_ADDRESSES} addresses)")
            continue
        nets.append(net)
    return nets, errors


def is_local(net: ipaddress.IPv4Network, local: list[ipaddress.IPv4Network]) -> bool:
    return any(net.subnet_of(n) for n in local)


def hosts(nets) -> list[str]:
    seen, out = set(), []
    for net in nets:
        for ip in net.hosts():
            s = str(ip)
            if s not in seen:
                seen.add(s)
                out.append(s)
    return out


def mac_of(host: str, arp_text: str | None = None) -> str | None:
    """MAC address of a host on the same network segment, from the ARP table (None if unknown)."""
    if arp_text is None:
        try:
            with open("/proc/net/arp") as f:
                arp_text = f.read()
        except OSError:
            return None
    for line in arp_text.splitlines()[1:]:
        f = line.split()
        if len(f) >= 4 and f[0] == host and f[2] != "0x0" and f[3] != "00:00:00:00:00:00":
            return f[3].lower()
    return None


async def probe(host: str, port: int = PORT, connect_timeout: float = 1.0, silence: float = 1.0,
                reply_timeout: float = 3.0, mac_lookup=mac_of) -> Result | None:
    """Check one host. None if nothing listens on the port."""
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), connect_timeout)
    except (OSError, asyncio.TimeoutError):
        return None
    try:
        # A NIBE console stays silent after connecting. Collect what arrives in the silence window;
        # telnet negotiation bytes alone do not count as speaking.
        first = b""
        deadline = time.monotonic() + silence
        closed = False
        while (left := deadline - time.monotonic()) > 0:
            try:
                chunk = await asyncio.wait_for(reader.read(256), left)
            except asyncio.TimeoutError:
                break
            if not chunk:
                closed = True
                break
            first += chunk
        if TELNET_IAC.sub(b"", first).strip():
            return Result(host, "other", "sends data after connecting (not a NIBE console)")
        if closed:
            return Result(host, "no_key", "accepts the connection but closes it without answering "
                                          "(a NIBE without the USB key with TELNET.KEY?)")
        mac = mac_lookup(host)
        if mac is not None and mac[:8] not in NIBE_OUIS:
            return Result(host, "silent", f"silent device, MAC {mac} is not a known NIBE network module; not probed")
        writer.write(b"RV\r\n")
        await writer.drain()
        deadline = time.monotonic() + reply_timeout
        while True:
            raw = await asyncio.wait_for(reader.readuntil(b"\n"), max(0.01, deadline - time.monotonic()))
            text = TELNET_IAC.sub(b"", raw).decode("ascii", "replace").strip()
            if text:
                break
        if RV_RE.match(text):
            return Result(host, "nibe", text)
        return Result(host, "other", f"unexpected reply to RV: {text[:40]!r}")
    except asyncio.IncompleteReadError:
        return Result(host, "no_key", "closes the connection after RV without answering "
                                      "(a NIBE without the USB key with TELNET.KEY?)")
    except (OSError, asyncio.TimeoutError, asyncio.LimitOverrunError):
        return Result(host, "other", "no reply to RV")
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(writer.wait_closed(), 1)


async def search(nets, port: int = PORT, concurrency: int = 32, interval: float = 0.0, **probe_kw) -> list[Result]:
    """Probe every host in the networks; returns the hosts where something listens, sorted by address."""
    sem = asyncio.Semaphore(concurrency)
    results: list[Result] = []

    async def one(host: str) -> None:
        async with sem:
            r = await probe(host, port, **probe_kw)
            if r:
                results.append(r)
            if interval:
                await asyncio.sleep(interval)

    await asyncio.gather(*(one(h) for h in hosts(nets)))
    return sorted(results, key=lambda r: ipaddress.IPv4Address(r.host))


def main() -> None:
    ap = argparse.ArgumentParser(description="Find a NIBE service console on the network")
    ap.add_argument("networks", nargs="*", help="networks such as 10.77.0.0/24 (default: directly connected)")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--concurrency", type=int)
    ap.add_argument("--interval", type=float)
    a = ap.parse_args()
    nets, errors = parse_networks(" ".join(a.networks))
    if errors:
        raise SystemExit("; ".join(errors))
    local = local_networks()
    nets = nets or local
    for net in nets:
        pace = dict(LOCAL_PACE if is_local(net, local) else ROUTED_PACE)
        if a.concurrency:
            pace["concurrency"] = a.concurrency
        if a.interval is not None:
            pace["interval"] = a.interval
        t0 = time.monotonic()
        found = asyncio.run(search([net], a.port, **pace))
        print(f"{net} ({'local' if is_local(net, local) else 'routed'}, {pace}): {time.monotonic() - t0:.0f} s")
        for r in found:
            print(f"  {r.host:<15} {r.state:<7} {r.detail}")
        if not found:
            print("  nothing listens on this port")


if __name__ == "__main__":
    main()
