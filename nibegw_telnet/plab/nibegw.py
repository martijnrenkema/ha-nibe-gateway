"""NibeGW for Linux: RS485 accessory bus of a NIBE F series heat pump <-> UDP.

Compatible with the NibeGW connection of the nibe library (yozik04/nibe) and therefore with the
Home Assistant integration `nibe_heatpump` (connection type NibeGW):
  - frames from the pump to our address are sent as raw bytes over UDP to the UDP target
    (default 127.0.0.1:9999);
  - read requests (C0 69 02 reg reg chk) arrive on the read port (9999), write requests
    (C0 6B 06 reg reg v v v v chk) on the write port (10000).

Passive (default): only listen, decode and forward; nothing is sent on the bus.
Active: behaves like a MODBUS 40 (address 0x20). ACK on every valid frame to our address, NAK on
a bad checksum, and on the read/write token (0x69/0x6B) a pending request, otherwise an ACK. The
ACK goes on the bus before logging or forwarding.

Writing: only registers in the write allowlist (default none: read only). Registers whose title
points to a safety setting are always refused.

Note: if MODBUS 40 is enabled in the pump (menu 5.2) and the gateway stops, the pump raises alarm
251 after about 15 s and may block heating. Disable MODBUS 40 first before stopping the gateway
for a longer time.
"""
from __future__ import annotations

import collections
import json
import re
import select
import socket
import sys
import time

from .decoders import nibe

ACK, NAK = b"\x06", b"\x15"
MODBUS40 = 0x20
MAX_LEN = 0xC0           # longer than this is not a valid frame (0x68 = at most 80 bytes + escapes)
FRAME_GAP = 0.1          # drop a partial frame after 100 ms of silence

# Titles that point to protections, limits or auxiliary heating: never write.
UNSAFE_TITLE = re.compile(
    r"\b(add|addition|additive|legionella|periodic|alarm|max|min|limit|brine|compr|compressor|protect"
    r"|protection|safety|pressure|block|blocked|stop|start|frost|defrost|emergency|reset|fuse|power"
    r"|current|flow guard|high|low)\b",
    re.I,
)


def parse_hostport(s: str, default_port: int) -> tuple[str, int]:
    host, _, port = s.rpartition(":")
    return (host, int(port)) if host else (s, default_port)


def load_write_allowlist(path: str | None, model: str = "F1255") -> tuple[set[int], list[str]]:
    """Read register numbers (one per line, # = comment). Returns (allowed, notes)."""
    if not path:
        return set(), []
    with open(path) as f:
        return check_write_allowlist(f, model)


def check_write_allowlist(entries, model: str = "F1255") -> tuple[set[int], list[str]]:
    """Check registers (numbers or text lines with # comments): only known, writable registers that
    are not a safety setting pass. Returns (allowed, notes)."""
    allowed, notes = set(), []
    table = nibe.coil_table(model)
    for line in entries:
        line = str(line).split("#", 1)[0].strip()
        if not line:
            continue
        reg = int(line, 0)
        coil = table.get(reg)
        title = getattr(coil, "title", "") or ""
        if coil is None:
            notes.append(f"{reg}: unknown register for {model}, refused")
        elif not coil.is_writable:
            notes.append(f"{reg} {title}: read-only, refused")
        elif UNSAFE_TITLE.search(title):
            notes.append(f"{reg} {title}: looks like a safety setting, refused")
        else:
            allowed.add(reg)
            notes.append(f"{reg} {title}: writing allowed")
    return allowed, notes


class Gateway:
    """Bus protocol without I/O: feed() receives serial bytes, the callbacks do the rest."""

    def __init__(self, serial_write, udp_forward, log, active: bool = False, addresses=(MODBUS40,),
                 write_allow: set[int] | None = None, version_reply: bytes | None = None):
        self.serial_write = serial_write
        self.udp_forward = udp_forward
        self.log = log
        self.active = active
        self.addresses = set(addresses)
        self.write_allow = set(write_allow or ())
        self.version_reply = version_reply
        self.buf = bytearray()
        self.last_rx = 0.0
        self.echo = bytearray()
        self.read_q: collections.deque[bytes] = collections.deque(maxlen=64)
        self.write_q: collections.deque[bytes] = collections.deque(maxlen=8)
        self.stats = collections.Counter()

    # ---- bus -> gateway
    def feed(self, data: bytes, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        if self.buf and now - self.last_rx > FRAME_GAP:
            self.stats["dropped_partial"] += 1
            self.buf.clear()
        self.last_rx = now
        for b in data:
            if self.echo:  # our own transmitted bytes coming back (half-duplex adapters)
                if b == self.echo[0]:
                    del self.echo[0]
                    continue
                self.echo.clear()
            self.buf.append(b)
            self._scan()

    def _send(self, data: bytes) -> None:
        if not self.active:
            return
        self.serial_write(data)
        self.echo = bytearray(data)

    def _scan(self) -> None:
        buf = self.buf
        while buf:
            if buf[0] != 0x5C:
                del buf[0]
                continue
            if len(buf) < 2:
                return
            if buf[1] != 0x00:
                del buf[0]
                continue
            if len(buf) < 5:
                return
            addr, cmd, ln = buf[2], buf[3], buf[4]
            if ln > MAX_LEN:
                del buf[0]
                continue
            total = 6 + ln
            if len(buf) < total:
                return
            frame = bytes(buf[:total])
            del buf[:total]
            self._on_frame(frame, addr, cmd, ln)

    def _on_frame(self, frame: bytes, addr: int, cmd: int, ln: int) -> None:
        wire = frame[5:-1]
        ok = frame[-1] == nibe.pump_checksum(addr, cmd, wire)
        ours = addr in self.addresses
        action = "-"
        if ours and not ok:
            self._send(NAK)
            action = "NAK"
            self.stats["nak"] += 1
        elif ours:
            if cmd == 0x69 and ln == 0:
                action = self._token(self.read_q, "read")
            elif cmd == 0x6B and ln == 0:
                action = self._token(self.write_q, "write")
            elif cmd == 0xEE and self.version_reply:
                self._send(self.version_reply)
                action = "VERSION"
            else:
                self._send(ACK)
                action = "ACK"
            self.stats["frames_ours"] += 1
        else:
            self.stats["frames_other"] += 1
        # only after the answer: forward (no tokens, just like NibeGW) and log
        if ours and ok and not (cmd in (0x69, 0x6B) and ln == 0):
            self.udp_forward(frame)
        self.log({"dir": "pump->acc", "addr": addr, "cmd": nibe.COMMANDS.get(cmd, f"0x{cmd:02x}"), "ok": ok,
                  "hex": frame.hex(), "action": action if self.active else f"(passive) {action}"})

    def _token(self, q, kind: str) -> str:
        if q:
            req = q.popleft()
            self._send(req)
            self.stats[f"{kind}_sent"] += 1
            self.log({"dir": "acc->pump", "cmd": f"MODBUS_{kind.upper()}_REQ", "hex": req.hex()})
            return f"{kind.upper()}_REQ"
        self._send(ACK)
        return "ACK"

    # ---- UDP -> gateway
    def on_udp_read(self, data: bytes) -> bool:
        if len(data) != 6 or data[:3] != b"\xc0\x69\x02" or data[5] != nibe.acc_checksum(data[:5]):
            self.log({"udp": "read", "refused": "not a valid read request", "hex": data.hex()})
            return False
        if data not in self.read_q:
            self.read_q.append(bytes(data))
        return True

    def on_udp_write(self, data: bytes) -> bool:
        if len(data) != 10 or data[:3] != b"\xc0\x6b\x06" or data[9] != nibe.acc_checksum(data[:9]):
            self.log({"udp": "write", "refused": "not a valid write request", "hex": data.hex()})
            return False
        reg = int.from_bytes(data[3:5], "little")
        if reg not in self.write_allow:
            self.stats["write_refused"] += 1
            self.log({"udp": "write", "refused": f"register {reg} is not on the allowlist", "hex": data.hex()})
            return False
        self.write_q.append(bytes(data))
        self.log({"udp": "write", "queued": reg, "value_raw": int.from_bytes(data[5:9], "little"), "hex": data.hex()})
        return True


def run(device: str, baud: int = 9600, active: bool = False, udp_target: str = "127.0.0.1:9999",
        udp_bind: str = "127.0.0.1", read_port: int = 9999, write_port: int = 10000,
        write_allow: set[int] | None = None, out: str | None = None, address: int = MODBUS40,
        version_reply: bytes | None = None, audit=None) -> None:
    from .serialtools import open_passive

    ser = open_passive(device, baud, "8N1", timeout=0)
    target = parse_hostport(udp_target, 9999)
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rsock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    wsock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rsock.bind((udp_bind, read_port))
    wsock.bind((udp_bind, write_port))
    logf = open(out, "a") if out else None

    def log(rec):
        rec = {"t": round(time.time(), 4), **rec}
        if logf:
            logf.write(json.dumps(rec) + "\n")
            logf.flush()

    def ser_write(b):
        ser.write(b)

    gw = Gateway(ser_write, lambda f: tx.sendto(f, target), log, active=active, addresses=(address,),
                 write_allow=write_allow, version_reply=version_reply)
    mode = "ACTIVE (ACK/NAK, MODBUS 40)" if active else "passive (sends nothing)"
    print(f"nibegw {mode} on {device} {baud} 8N1, address 0x{address:02x}; UDP -> {target[0]}:{target[1]}, "
          f"read on {udp_bind}:{read_port}, write on {udp_bind}:{write_port}, "
          f"writable registers: {sorted(gw.write_allow) or 'none'}", file=sys.stderr)
    last_stats = time.monotonic()
    try:
        while True:
            r, _, _ = select.select([ser.fileno(), rsock, wsock], [], [], 0.05)
            if ser.fileno() in r:
                data = ser.read(ser.in_waiting or 1)
                if data:
                    gw.feed(data)
            if rsock in r:
                gw.on_udp_read(rsock.recv(64))
            if wsock in r:
                data = wsock.recv(64)
                if gw.on_udp_write(data) and audit:
                    audit("nibegw write", hex=data.hex())
            if time.monotonic() - last_stats > 60:
                last_stats = time.monotonic()
                print(f"nibegw: {dict(gw.stats)}", file=sys.stderr, flush=True)
    finally:
        ser.close()
