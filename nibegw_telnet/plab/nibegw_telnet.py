"""NibeGW through the service console (telnet, TCP 23) of a NIBE F series heat pump.

Home Assistant `nibe_heatpump` (connection type NibeGW) and the nibe library talk UDP to a
gateway. This gateway answers those requests through the heat pump's service console instead of
the RS485 bus:

  HA --C0 69 (read)----> gateway :9999  --"RI <reg>"------> pump :23 --> 5C 00 20 6A (value)  --> HA
  HA --C0 6B (write)---> gateway :10000 --"WI <reg> <v>"--> pump :23 --> 5C 00 20 6C (result) --> HA

Optionally it reads a fixed set of registers periodically and sends them as a 0x68 telegram
(like LOG.SET on the bus) to the push target, so Home Assistant does not have to poll them.

Byte order: the gateway builds the UDP frames itself, so it also decides the word order of 32-bit
values. It always encodes without word swap and therefore answers register 48852 (Modbus40 Word
Swap) itself with 1 (ON), which makes the nibe library use the same order.

Safety:
- Always active (sends RI to the heat pump): only start it deliberately.
- Requests are only accepted from allow_from (for example the Home Assistant IP) and 127.0.0.1.
- Writes only to registers in write_allow (same check as nibegw: writable in the register map, no
  title that points to a safety setting), within min/max and the enum values of the map, with a
  rate limit: at least min_write_interval between writes to one register (a write that comes sooner
  waits, at most MAX_WRITE_WAIT, otherwise it is refused) and at most max_writes_per_hour. If the
  value is already set, nothing is sent to the heat pump. Every WI is followed
  by an RI read-back; only an equal value counts as success (after PUMP_ALIASES).
- Only the console commands RV, RI and WI; never RM/WM or anything else.
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import re
import signal
import struct
import sys
import time

from .decoders import nibe

MODBUS40 = 0x20
DATA_MSG, READ_REQ, READ_RESP, WRITE_REQ, WRITE_RESP = 0x68, 0x69, 0x6A, 0x6B, 0x6C
RI_MAX = 10                # the console returns at most 10 registers per RI
DATA_SLOTS = 20            # a 0x68 telegram has 20 slots of (register, 16 bit)
WORD_SWAP_REG = 48852
SIZES = {"u8": (1, False), "s8": (1, True), "u16": (2, False), "s16": (2, True),
         "u32": (4, False), "s32": (4, True)}
INT_RE = re.compile(r"-?\d+")
# Raw values this firmware stores differently from the register map, as {register: {pump value: map
# value}}. F1255 9240R2 accepts "WI 48043 1" (holiday on) and then reads 10; the map only knows 0/1,
# so Home Assistant would show the switch as unavailable. Towards Home Assistant the gateway reports
# the map value, and a write of 1 that reads back 10 counts as success.
PUMP_ALIASES = {48043: {10: 1}}
# A write that comes sooner than min_write_interval after the previous one to the same register waits
# for the rest of the interval, but at most this long: Home Assistant waits 5 s for the response.
# Clicking a thermostat up in steps sends one write per step.
MAX_WRITE_WAIT = 3.0
TELNET_IAC = re.compile(rb"\xff[\xfb-\xfe].|\xff[\xf0-\xfa]", re.S)


# ---------- frames and values ----------

def pump_frame(cmd: int, data: bytes, addr: int = MODBUS40) -> bytes:
    """Frame as the pump passes it on through NibeGW: 5C 00 addr cmd len data chk (0x5C doubled)."""
    wire = data.replace(b"\x5c", b"\x5c\x5c")
    return bytes([0x5C, 0x00, addr, cmd, len(wire)]) + wire + bytes([nibe.pump_checksum(addr, cmd, wire)])


def to_map(reg: int, raw: int) -> int:
    """Raw value from the pump -> value as the register map (and Home Assistant) knows it."""
    return PUMP_ALIASES.get(reg, {}).get(raw, raw)


def encode_value(raw: int) -> bytes:
    """Raw register value -> 4 bytes little endian, as the nibe library reads them (word swap ON)."""
    return (raw & 0xFFFFFFFF).to_bytes(4, "little")


def decode_value(data: bytes, size: str) -> int:
    """4 bytes from a write request -> raw register value according to the size in the map."""
    n, signed = SIZES[size]
    return int.from_bytes(data[:n], "little", signed=signed)


def parse_request(data: bytes, cmd: int) -> tuple[int, bytes] | None:
    """Read (C0 69 02 reg reg chk) or write request (C0 6B 06 reg reg v v v v chk) -> (reg, value)."""
    ln = 2 if cmd == READ_REQ else 6
    if len(data) != 4 + ln or data[0] != 0xC0 or data[1] != cmd or data[2] != ln:
        return None
    if data[-1] != nibe.acc_checksum(data[:-1]):
        return None
    return int.from_bytes(data[3:5], "little"), bytes(data[5:-1])


def slots(size: str) -> int:
    return 2 if SIZES[size][0] == 4 else 1


# ---------- service console ----------

# Why the service console cannot be used, as ConsoleError.kind. The text is for the log and the status
# sensor of the Home Assistant app.
PROBLEMS = {
    "unreachable": "no connection to the heat pump; check the network cable and the power of the heat pump",
    "no_key": ("the heat pump accepts the connection but closes it without answering; usually the USB stick "
               "with TELNET.KEY is missing from the heat pump"),
    "no_reply": "the service console accepts the connection but does not answer in time",
    "error": "unexpected answer from the service console",
}


class ConsoleError(Exception):
    """kind: see PROBLEMS. "no_key" is the behaviour of a console without the USB key: it accepts the
    TCP connection and closes it without answering (FINDINGS #12 of the research)."""

    def __init__(self, msg: str, kind: str = "error"):
        super().__init__(msg)
        self.kind = kind


class Console:
    """One persistent TCP session with the service console; commands strictly one after another."""

    def __init__(self, host: str, port: int = 23, source: str | None = None, timeout: float = 4.0,
                 connect_timeout: float = 3.0, stats: collections.Counter | None = None, trace=None):
        self.host, self.port, self.source = host, port, source
        self.trace = trace  # optional: function(str) that receives every command with reply and duration
        self.timeout, self.connect_timeout = timeout, connect_timeout
        self.stats = stats if stats is not None else collections.Counter()
        self._lock = asyncio.Lock()
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._phase = "connect"   # where the last round trip got to: "connect" or "command"
        self._fresh = True        # the last round trip used a new connection

    async def _connect(self) -> None:
        local = (self.source, 0) if self.source else None
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port, local_addr=local), self.connect_timeout)
        self.stats["console_connects"] += 1

    async def close(self) -> None:
        writer, self._reader, self._writer = self._writer, None, None
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), 1)

    async def _roundtrip(self, line: str) -> str:
        if self._reader is not None and self._reader.at_eof():
            await self.close()  # the pump closed the session (for example after inactivity)
        self._fresh = self._writer is None
        if self._fresh:
            self._phase = "connect"
            await self._connect()
        self._phase = "command"
        self._writer.write(line.encode("ascii") + b"\r\n")
        await self._writer.drain()
        deadline = time.monotonic() + self.timeout
        while True:  # skip empty lines; the reply is one line of text
            raw = await asyncio.wait_for(self._reader.readuntil(b"\n"), max(0.01, deadline - time.monotonic()))
            text = TELNET_IAC.sub(b"", raw).decode("ascii", "backslashreplace").strip()
            if text:
                return text

    def _failure_kind(self, exc: Exception) -> str:
        if self._phase == "connect":
            return "unreachable"
        if self._fresh and isinstance(exc, (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError)):
            return "no_key"  # a new connection, closed before any answer
        if isinstance(exc, asyncio.TimeoutError):
            return "no_reply"
        return "error"

    async def command(self, line: str) -> str:
        """One command, one reply line. On a broken session, reconnect once and retry; that is safe
        for WI as well, because WI sets an absolute value (and is read back)."""
        if line.split()[0] not in ("RV", "RI", "WI"):
            raise ValueError(f"console command not allowed: {line!r}")
        async with self._lock:
            for attempt in (1, 2):
                t0 = time.monotonic()
                try:
                    reply = await self._roundtrip(line)
                    self.stats["console_cmds"] += 1
                    if self.trace:
                        self.trace(f"{line} -> {reply} ({(time.monotonic() - t0) * 1000:.0f} ms)")
                    return reply
                except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
                    self.stats["console_errors"] += 1
                    if self.trace:
                        self.trace(f"{line} -> {type(exc).__name__}: {exc} (attempt {attempt}/2)")
                    kind = self._failure_kind(exc)  # the second attempt always uses a new connection
                    await self.close()
                    if attempt == 2:
                        raise ConsoleError(f"{line.split()[0]}: {type(exc).__name__}: {exc}", kind) from exc
        raise AssertionError("unreachable")

    async def read(self, regs: list[int]) -> dict[int, int]:
        out: dict[int, int] = {}
        for i in range(0, len(regs), RI_MAX):
            chunk = regs[i:i + RI_MAX]
            line = await self.command("RI " + " ".join(str(r) for r in chunk))
            values = [int(v) for v in INT_RE.findall(line)]
            if len(values) != len(chunk):
                raise ConsoleError(f"RI {chunk}: {len(values)} values returned: {line!r}")
            out.update(zip(chunk, values))
        return out

    async def write(self, reg: int, value: int) -> str:
        return await self.command(f"WI {reg} {value}")


# ---------- gateway ----------

class TelnetGateway:
    """UDP requests (NibeGW) -> console commands. Testable without sockets through handle()."""

    def __init__(self, console: Console, coils: dict, *, allow_from=(), write_allow=(), log=None, audit=None,
                 min_write_interval: float = 2.0, max_writes_per_hour: int = 30,
                 push_target: tuple[str, int] | None = None, push_regs=(), push_interval: float = 30.0):
        self.console = console
        self.coils = coils
        self.allow_from = {"127.0.0.1", *allow_from}
        self.write_allow = set(write_allow)
        self.log = log or (lambda rec: None)
        self.audit = audit
        self.min_write_interval = min_write_interval
        self.max_writes_per_hour = max_writes_per_hour
        self.push_target = push_target
        self.push_regs = list(push_regs)
        self.push_interval = push_interval
        self.echo_delay = 0.5      # seconds between the write response and the telegram with the real value
        self.stats = console.stats
        self.write_times: collections.deque[float] = collections.deque()
        self.last_write: dict[int, float] = {}
        self.write_locks: dict[int, asyncio.Lock] = {}
        self.refused_logged: dict[str, float] = {}
        self.console_up: bool | None = None
        self.console_kind: str | None = None
        self.tasks: set[asyncio.Task] = set()
        used = sum(slots(self.size(r)) for r in self.push_regs)
        if used > DATA_SLOTS:
            raise ValueError(f"push registers use {used} slots, at most {DATA_SLOTS} (32 bit counts twice)")

    def console_state(self, up: bool, error: str = "", kind: str = "error") -> None:
        """Only log transitions (lost, back, or a different cause), not every failed attempt."""
        kind = None if up else kind
        if (up, kind) != (self.console_up, self.console_kind):
            self.console_up, self.console_kind = up, kind
            if up:
                self.log({"event": "console_up"})
                print("nibegw-telnet: console reachable", file=sys.stderr, flush=True)
            else:
                self.log({"event": "console_down", "kind": kind, **({"error": error} if error else {})})
                print(f"nibegw-telnet: console unreachable: {PROBLEMS.get(kind, kind)} ({error})",
                      file=sys.stderr, flush=True)

    def size(self, reg: int) -> str:
        coil = self.coils.get(reg)
        return getattr(coil, "size", None) or "s32"

    # -- entry point for both UDP ports
    def handle(self, kind: str, data: bytes, addr, send) -> None:
        if addr[0] not in self.allow_from:
            self.stats["refused_source"] += 1
            now = time.monotonic()
            if now - self.refused_logged.get(addr[0], -1e9) > 3600:
                self.refused_logged[addr[0]] = now
                self.log({"event": "refused_source", "src": addr[0], "kind": kind, "hex": data.hex()})
            return
        cmd = READ_REQ if kind == "read" else WRITE_REQ
        req = parse_request(data, cmd)
        if req is None:
            self.stats["bad_request"] += 1
            self.log({"event": "bad_request", "kind": kind, "src": addr[0], "hex": data.hex()})
            return
        coro = self._read(req[0], addr, send) if kind == "read" else self._write(req[0], req[1], addr, send)
        task = asyncio.ensure_future(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _read(self, reg: int, addr, send) -> None:
        if reg == WORD_SWAP_REG:
            raw = 1  # see the module docstring: this gateway always encodes without word swap
        else:
            try:
                raw = to_map(reg, (await self.console.read([reg]))[reg])
                self.console_state(True)
            except ConsoleError as exc:
                # No answer: the client gets a timeout, just like with a silent bus.
                self.stats["read_errors"] += 1
                self.console_state(False, str(exc), exc.kind)
                return
        send(pump_frame(READ_RESP, struct.pack("<H", reg) + encode_value(raw)), addr)
        self.stats["reads"] += 1

    async def _write(self, reg: int, value_bytes: bytes, addr, send) -> None:
        rec = {"event": "write", "src": addr[0], "reg": reg, "hex": value_bytes.hex()}
        ok = False
        try:
            ok, rec["result"] = await self._try_write(reg, value_bytes, rec)
        except ConsoleError as exc:
            rec["result"] = f"console error: {exc}"
            self.console_state(False, str(exc), exc.kind)
        finally:
            send(pump_frame(WRITE_RESP, bytes([1 if ok else 0])), addr)
            rec["ok"] = ok
            self.stats["writes_ok" if ok else "writes_refused"] += 1
            self.log(rec)
            # Shortly after the response, a telegram with the real value. After a write, Home Assistant
            # (nibe_heatpump) only updates its display, not the value from the last telegram ("seed"),
            # and takes over that seed in the next read cycle; after a refused write it would show the
            # requested value. With this telegram Home Assistant is right in both cases straight away.
            actual = rec.get("after", rec.get("before"))
            if actual is not None:
                asyncio.get_running_loop().call_later(
                    self.echo_delay, send, self.data_frame({reg: actual}, [reg]), addr)
            if self.audit and rec.get("sent"):
                self.audit("nibegw-telnet write", **{k: v for k, v in rec.items() if k != "event"})

    async def _try_write(self, reg: int, value_bytes: bytes, rec: dict) -> tuple[bool, str]:
        coil = self.coils.get(reg)
        if coil is None:
            return False, "refused: register not in the register map"
        rec["title"] = coil.title
        factor = getattr(coil, "factor", 1) or 1
        rec["factor"] = factor

        def show(v):  # raw value -> value as Home Assistant shows it (for example 205 -> 20.5)
            return "?" if v is None else f"{v / factor:g}"

        value = decode_value(value_bytes, coil.size)
        rec["value"] = value
        rec["before"] = (await self.console.read([reg]))[reg]
        current = to_map(reg, rec["before"])
        if reg not in self.write_allow:
            # Home Assistant sometimes sends an unchanged value along (climate in heat_cool: heating and
            # cooling). We answer that with "success" without writing anything; a different value never.
            if current == value:
                return True, "not on the writable list, but the value was already set; nothing written"
            return False, "refused: register is not on the writable list"
        if not coil.is_raw_value_valid(value):
            return False, f"refused: {show(value)} outside min/max ({show(coil.raw_min)}..{show(coil.raw_max)})"
        if coil.mappings and str(value) not in coil.mappings:
            return False, f"refused: {value} is not a valid choice ({', '.join(coil.mappings)})"
        # One write per register at a time, in the order they arrive (the last value wins).
        lock = self.write_locks.setdefault(reg, asyncio.Lock())
        queued = lock.locked()
        async with lock:
            wait = self.min_write_interval - (time.monotonic() - self.last_write.get(reg, -1e9))
            if wait > MAX_WRITE_WAIT:
                return False, f"refused: less than {self.min_write_interval:g} s after the previous write to {reg}"
            if wait > 0:
                rec["waited"] = round(wait, 1)
                await asyncio.sleep(wait)
            if queued or wait > 0:  # another write may have changed the value in the meantime
                rec["before"] = (await self.console.read([reg]))[reg]
                current = to_map(reg, rec["before"])
            if current == value:
                return True, "value already set; nothing sent to the heat pump"
            now = time.monotonic()
            while self.write_times and now - self.write_times[0] > 3600:
                self.write_times.popleft()
            if len(self.write_times) >= self.max_writes_per_hour:
                return False, f"refused: limit of {self.max_writes_per_hour} writes per hour reached"
            self.write_times.append(now)
            self.last_write[reg] = now
            rec["sent"] = True
            rec["reply"] = await self.console.write(reg, value)
            after = (await self.console.read([reg]))[reg]
            rec["after"] = after
        if to_map(reg, after) != value:
            return False, f"heat pump replied {rec['reply']!r}, read back {show(after)} instead of {show(value)}"
        waited = f" (waited {rec['waited']:g} s: minimum time between changes)" if rec.get("waited") else ""
        return True, "written and read back" + waited

    # -- periodic telegram (like LOG.SET)
    def data_frame(self, values: dict[int, int], regs=None) -> bytes:
        payload = b""
        for reg in self.push_regs if regs is None else regs:
            b = encode_value(to_map(reg, values[reg]))
            payload += struct.pack("<H", reg) + b[:2]
            if slots(self.size(reg)) == 2:
                payload += struct.pack("<H", reg + 1) + b[2:4]
        return pump_frame(DATA_MSG, payload)

    async def push_loop(self, send) -> None:
        while True:
            try:
                send(self.data_frame(await self.console.read(self.push_regs)), self.push_target)
                self.stats["pushes"] += 1
                self.console_state(True)
            except ConsoleError as exc:
                self.stats["push_errors"] += 1
                self.console_state(False, str(exc), exc.kind)
            await asyncio.sleep(self.push_interval)


class _Udp(asyncio.DatagramProtocol):
    def __init__(self, gw: TelnetGateway, kind: str):
        self.gw, self.kind, self.transport = gw, kind, None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        self.gw.handle(self.kind, data, addr, self.transport.sendto)


# ---------- running ----------

async def serve(gw: TelnetGateway, udp_bind: str, read_port: int, write_port: int, stats_every: float = 300) -> None:
    loop = asyncio.get_running_loop()
    rt, _ = await loop.create_datagram_endpoint(lambda: _Udp(gw, "read"), local_addr=(udp_bind, read_port))
    wt, _ = await loop.create_datagram_endpoint(lambda: _Udp(gw, "write"), local_addr=(udp_bind, write_port))
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, stop.set)
    try:
        version = await gw.console.command("RV")
        gw.log({"event": "console", "rv": version})
        print(f"nibegw-telnet: console {gw.console.host}:{gw.console.port} responds, RV = {version}",
              file=sys.stderr, flush=True)
    except ConsoleError as exc:
        gw.console_state(False, str(exc), exc.kind)
        print("nibegw-telnet: retrying on the next request", file=sys.stderr, flush=True)
    background = []
    if gw.push_target and gw.push_regs:
        background.append(asyncio.ensure_future(gw.push_loop(rt.sendto)))

    async def report():
        while True:
            await asyncio.sleep(stats_every)
            print(f"nibegw-telnet: {dict(gw.stats)}", file=sys.stderr, flush=True)

    background.append(asyncio.ensure_future(report()))
    try:
        await stop.wait()
    finally:
        for t in background:
            t.cancel()
        rt.close()
        wt.close()
        await gw.console.close()
        gw.log({"event": "stop", "stats": dict(gw.stats)})


def run(host: str, port: int = 23, source: str | None = None, udp_bind: str = "0.0.0.0", read_port: int = 9999,
        write_port: int = 10000, allow_from=(), write_allow=(), push_target: str | None = None, push_regs=(),
        push_interval: float = 30.0, min_write_interval: float = 2.0, max_writes_per_hour: int = 30,
        model: str = "F1255", out: str | None = None, audit=None, on_event=None, trace=None) -> None:
    """on_event: function(dict) that also receives every log record; trace: see Console (debug)."""
    from .nibegw import parse_hostport

    coils = nibe.coil_table(model)  # before asyncio.run: coil_table starts an event loop of its own
    if not coils:
        raise SystemExit(f"register map for {model} not found (is the nibe library installed?)")
    logf = open(out, "a") if out else None

    def log(rec):
        if logf:
            logf.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **rec}, ensure_ascii=False) + "\n")
            logf.flush()
        if on_event:
            on_event(rec)

    async def main():
        console = Console(host, port, source, trace=trace)
        gw = TelnetGateway(console, coils, allow_from=allow_from, write_allow=write_allow, log=log, audit=audit,
                           min_write_interval=min_write_interval, max_writes_per_hour=max_writes_per_hour,
                           push_target=parse_hostport(push_target, 9999) if push_target else None,
                           push_regs=push_regs, push_interval=push_interval)
        log({"event": "start", "console": f"{host}:{port}", "udp": f"{udp_bind}:{read_port}/{write_port}",
             "allow_from": sorted(gw.allow_from), "write_allow": sorted(gw.write_allow),
             "push": {"target": push_target, "regs": list(push_regs), "interval": push_interval} if push_regs else None})
        push = (f"{len(gw.push_regs)} registers every {push_interval:g} s to {push_target}"
                if gw.push_target and gw.push_regs else "off")
        print(f"nibegw-telnet: UDP read {udp_bind}:{read_port}, write {udp_bind}:{write_port}, "
              f"requests from {sorted(gw.allow_from)}; writable: {sorted(gw.write_allow) or 'none'}; push: {push}",
              file=sys.stderr, flush=True)
        await serve(gw, udp_bind, read_port, write_port)

    try:
        asyncio.run(main())
    finally:
        if logf:
            logf.close()
