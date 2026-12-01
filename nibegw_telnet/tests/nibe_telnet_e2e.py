"""End-to-end test without a heat pump: simulated service console <-> nibegw-telnet <-> nibe library.

The nibe library is the same code Home Assistant `nibe_heatpump` (NibeGW) uses, including the
connectivity check from the config flow (read alarm reset and write 0, which the gateway refuses).
Everything runs on 127.0.0.1; nothing is sent to a device.

  python tests/nibe_telnet_e2e.py
"""
from __future__ import annotations

import asyncio
import contextlib
import struct
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from plab import nibegw, nibegw_telnet as gwt  # noqa: E402
from plab.decoders import nibe  # noqa: E402

# Values from a register sweep of a real F1255, plus 40004 = 92 (9.2 °C) to hit the 0x5C doubling.
REGS = {40004: 92, 40008: 263, 40033: 210, 43005: -800, 40940: -816, 43420: 503151, 47041: 1, 47398: 200,
        47011: 0, 48132: 0, 47007: 5, 48043: 0, 47019: 450, 45171: 0, 48852: 1, 40005: -32768}
ALLOW = (47398, 47011, 47041, 48132, 47007, 48043)

failures: list[str] = []


def check(name: str, ok: bool, detail="") -> None:
    print(f"  {'OK  ' if ok else 'FAIL'} {name}{'' if ok else f'  ({detail})'}")
    if not ok:
        failures.append(name)


class FakeConsole:
    """Behaves like the service console: RV, RI (max. 10), WI -> '1'. Disconnects after `drop_after` commands."""

    def __init__(self, values: dict[int, int], drop_after: int | None = None):
        self.values = dict(values)
        self.log: list[str] = []
        self.drop_after = drop_after
        self.connections = 0

    async def handle(self, reader, writer):
        self.connections += 1
        n = 0
        try:
            while line := await reader.readuntil(b"\n"):
                cmd = line.decode().strip()
                self.log.append(cmd)
                parts = cmd.split()
                if parts[0] == "RV":
                    reply = "9240, 35, 36"
                elif parts[0] == "RI":
                    reply = " ".join(str(self.values.get(int(r), -32768)) for r in parts[1:11]) + " "
                elif parts[0] == "WI":
                    reg, v = int(parts[1]), int(parts[2])
                    self.values[reg] = 10 if (reg, v) == (48043, 1) else v  # like F1255 9240R2
                    reply = "1"
                else:
                    reply = "?"
                writer.write(reply.encode() + b"\r\n")
                await writer.drain()
                n += 1
                if self.drop_after and n >= self.drop_after:
                    break
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        writer.close()

    def writes(self, reg: int | None = None) -> list[str]:
        return [c for c in self.log if c.startswith("WI") and (reg is None or c.split()[1] == str(reg))]


def write_request(reg: int, raw4: bytes) -> bytes:
    body = bytes([0xC0, 0x6B, 0x06]) + struct.pack("<H", reg) + raw4
    return body + bytes([nibe.acc_checksum(body)])


async def raw_write(port: int, reg: int, value: int) -> int | None:
    """Hand-made write request (without the library's validation); returns the result bit."""
    loop = asyncio.get_running_loop()
    fut = loop.create_future()

    class P(asyncio.DatagramProtocol):
        def datagram_received(self, data, addr):
            if not fut.done():
                fut.set_result(data)

    tr, _ = await loop.create_datagram_endpoint(P, local_addr=("127.0.0.1", 0))
    tr.sendto(write_request(reg, (value & 0xFFFFFFFF).to_bytes(4, "little")), ("127.0.0.1", port))
    try:
        data = await asyncio.wait_for(fut, 3)
        return data[5] if data[3] == 0x6C else None
    except asyncio.TimeoutError:
        return None
    finally:
        tr.close()


async def scenario(coils) -> None:
    from nibe.connection.nibegw import NibeGW
    from nibe.exceptions import WriteException
    from nibe.heatpump import HeatPump, Model

    fake = FakeConsole(REGS, drop_after=25)
    server = await asyncio.start_server(fake.handle, "127.0.0.1", 0)
    cport = server.sockets[0].getsockname()[1]
    console = gwt.Console("127.0.0.1", cport, timeout=2)
    gw = gwt.TelnetGateway(console, coils, write_allow=ALLOW, min_write_interval=1.0, max_writes_per_hour=5,
                           push_target=("127.0.0.1", 19899), push_regs=[40004, 40940, 40033], push_interval=0.5)
    serve_task = asyncio.ensure_future(gwt.serve(gw, "127.0.0.1", 19901, 19902))
    await asyncio.sleep(0.2)

    hp = HeatPump(Model.F1255)
    await hp.initialize()
    pushed = {}
    hp.subscribe(HeatPump.COIL_UPDATE_EVENT, lambda cd: pushed.__setitem__(cd.coil.address, cd.value))
    conn = NibeGW(hp, "127.0.0.1", remote_read_port=19901, remote_write_port=19902,
                  listening_ip="127.0.0.1", listening_port=19899)
    await conn.start()  # reads 48852 for the word order
    check("word order detected (48852 = ON)", hp.word_swap is True, hp.word_swap)

    async def value(reg):
        return (await conn.read_coil(hp.get_coil_by_address(reg))).value

    check("40004 = 9.2 °C (0x5C in the value)", await value(40004) == 9.2)
    check("43005 negative s16 = -80.0", await value(43005) == -80.0)
    check("40940 negative s32 = -81.6", await value(40940) == -81.6)
    check("43420 large 32 bit = 503151", await value(43420) == 503151)  # 43420 exists in nibe 2.25 and 2.26
    check("47041 enum = NORMAL", await value(47041) == "NORMAL")

    # Home Assistant config flow: read alarm reset and write 0; the gateway must refuse, the check pass.
    from nibe.connection import verify_connectivity_read_write_alarm
    try:
        await verify_connectivity_read_write_alarm(conn, hp)
        check("Home Assistant connectivity check passes", True)
    except Exception as e:  # noqa: BLE001
        check("Home Assistant connectivity check passes", False, repr(e))
    check("alarm reset 45171 never sent to the pump", not fake.writes(45171), fake.writes(45171))

    coil = hp.get_coil_by_address(47398)
    cd = await conn.read_coil(coil)
    cd.value = 20.5
    await conn.write_coil(cd)
    check("47398 write 20.5 -> WI 47398 205", fake.values[47398] == 205 and fake.writes(47398) == ["WI 47398 205"],
          fake.writes(47398))
    await asyncio.sleep(0.8)
    check("after the write a telegram with the new value (HA seed correct)", pushed.get(47398) == 20.5,
          pushed.get(47398))
    await conn.write_coil(cd)
    check("same value again: nothing sent to the pump", len(fake.writes(47398)) == 1, fake.writes(47398))
    cd.value = 21.0
    await conn.write_coil(cd)  # may fall within the interval of 1 s: then it waits instead of being refused
    check("next write is not refused", fake.values[47398] == 210, fake.values[47398])

    c = hp.get_coil_by_address(47041)
    cd = await conn.read_coil(c)
    cd.value = "LUXURY"
    await conn.write_coil(cd)
    check("47041 enum write LUXURY -> 2", fake.values[47041] == 2)

    try:
        c = hp.get_coil_by_address(47019)
        cd = await conn.read_coil(c)
        cd.value = 50.0
        await conn.write_coil(cd)
        check("47019 (Max Supply) refused", False, "accepted")
    except WriteException:
        check("47019 (Max Supply) refused", not fake.writes(47019))
    await asyncio.sleep(0.8)
    check("after the refusal a telegram with the real value (45.0)", pushed.get(47019) == 45.0, pushed.get(47019))

    check("47019 with the current value (450): 'success', nothing written",
          await raw_write(19902, 47019, 450) == 1 and not fake.writes(47019))
    check("47011 out of range (+50) refused", await raw_write(19902, 47011, 50) == 0 and not fake.writes(47011))
    check("48132 invalid choice (9) refused", await raw_write(19902, 48132, 9) == 0 and not fake.writes(48132))
    check("read-only register 40004 refused", await raw_write(19902, 40004, 100) == 0)

    # Hourly limit: there are 3 real writes so far; limit 5 -> 2 more, then refuse.
    results = []
    for v in (1, 2, 3):
        results.append(await raw_write(19902, 47011, v))
        await asyncio.sleep(1.05)
    check("limit of 5 writes per hour", results == [1, 1, 0], results)

    await asyncio.sleep(1.2)
    check("periodic telegram arrives (40004, 40940, 40033)",
          pushed.get(40004) == 9.2 and pushed.get(40940) == -81.6 and pushed.get(40033) == 21.0, pushed)
    check("console reconnects (disconnects after 25 commands)", fake.connections > 1, fake.connections)
    allowed_cmds = all(c.split()[0] in ("RV", "RI", "WI") for c in fake.log)
    check("only RV/RI/WI sent to the console", allowed_cmds)
    check("RI never more than 10 registers", all(len(c.split()) <= 11 for c in fake.log if c.startswith("RI")))

    # Source not on the list: no answer, nothing sent to the pump.
    sent = []
    before = len(fake.log)
    gw.handle("write", write_request(47398, (150).to_bytes(4, "little")), ("192.0.2.9", 9999),
              lambda d, a: sent.append(d))
    await asyncio.sleep(0.2)
    new_cmds = fake.log[before:]  # the periodic telegram may read in the meantime; 47398 must not be touched
    check("request from unknown IP ignored", not sent and not any("47398" in c for c in new_cmds), new_cmds)

    await conn.stop()
    serve_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await serve_task
    server.close()


async def holiday_scenario(coils) -> None:
    """48043 Holiday - Activated: the pump stores 10 for "on"; Home Assistant must see ACTIVE."""
    from nibe.connection.nibegw import NibeGW
    from nibe.heatpump import HeatPump, Model

    fake = FakeConsole(REGS)
    server = await asyncio.start_server(fake.handle, "127.0.0.1", 0)
    console = gwt.Console("127.0.0.1", server.sockets[0].getsockname()[1], timeout=2)
    gw = gwt.TelnetGateway(console, coils, write_allow=ALLOW, min_write_interval=0.5)
    serve_task = asyncio.ensure_future(gwt.serve(gw, "127.0.0.1", 19911, 19912))
    await asyncio.sleep(0.2)
    hp = HeatPump(Model.F1255)
    await hp.initialize()
    pushed = {}
    hp.subscribe(HeatPump.COIL_UPDATE_EVENT, lambda cd: pushed.__setitem__(cd.coil.address, cd.value))
    conn = NibeGW(hp, "127.0.0.1", remote_read_port=19911, remote_write_port=19912,
                  listening_ip="127.0.0.1", listening_port=19909)
    await conn.start()
    coil = hp.get_coil_by_address(48043)
    cd = await conn.read_coil(coil)
    check("holiday: off reads INACTIVE", cd.value == "INACTIVE", cd.value)
    cd.value = "ACTIVE"
    try:
        await conn.write_coil(cd)
        ok = True
    except Exception as e:  # noqa: BLE001
        ok = repr(e)
    check("holiday: write ACTIVE succeeds although the pump reads back 10", ok is True and fake.values[48043] == 10,
          (ok, fake.values[48043]))
    await asyncio.sleep(0.8)
    check("holiday: telegram after the write says ACTIVE", pushed.get(48043) == "ACTIVE", pushed.get(48043))
    check("holiday: read gives ACTIVE (not 10)", (await conn.read_coil(coil)).value == "ACTIVE")
    check("holiday: ACTIVE again sends nothing", await raw_write(19912, 48043, 1) == 1
          and fake.writes(48043) == ["WI 48043 1"], fake.writes(48043))
    await asyncio.sleep(0.6)
    cd = await conn.read_coil(coil)
    cd.value = "INACTIVE"
    await conn.write_coil(cd)
    check("holiday: write INACTIVE -> 0", fake.values[48043] == 0 and fake.writes(48043)[-1] == "WI 48043 0",
          fake.writes(48043))
    check("holiday: raw 10 is never sent to the pump", "WI 48043 10" not in fake.log)
    await conn.stop()
    serve_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await serve_task
    server.close()


async def interval_scenario(coils) -> None:
    """Thermostat clicked up quickly: writes wait for the interval instead of being refused."""
    fake = FakeConsole(REGS)
    server = await asyncio.start_server(fake.handle, "127.0.0.1", 0)
    console = gwt.Console("127.0.0.1", server.sockets[0].getsockname()[1], timeout=2)
    gw = gwt.TelnetGateway(console, coils, write_allow=ALLOW, min_write_interval=1.0)
    serve_task = asyncio.ensure_future(gwt.serve(gw, "127.0.0.1", 19921, 19922))
    await asyncio.sleep(0.2)
    stamps = []
    orig = console.write

    async def stamped(reg, value):
        stamps.append(time.monotonic())
        return await orig(reg, value)
    console.write = stamped
    t0 = time.monotonic()
    first = await raw_write(19922, 47398, 210)
    results = await asyncio.gather(raw_write(19922, 47398, 215), raw_write(19922, 47398, 220))
    took = time.monotonic() - t0
    check("quick steps 21 -> 21.5 -> 22: all succeed", [first, *results] == [1, 1, 1], [first, *results])
    check("quick steps: the last value is set", fake.values[47398] == 220, fake.values[47398])
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    check("quick steps: at least the interval between writes to the pump", all(g >= 0.95 for g in gaps),
          [round(g, 2) for g in gaps])
    check("quick steps: each answer within Home Assistant's 5 s", took < 4.5, round(took, 2))
    gw.min_write_interval = 10.0  # longer than MAX_WRITE_WAIT: refused, as before
    check("interval longer than the maximum wait: refused", await raw_write(19922, 47398, 225) == 0
          and fake.values[47398] == 220)
    serve_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await serve_task
    server.close()


async def failure_scenario(coils) -> None:
    """Why the console cannot be used: no connection, closed without an answer (no USB key), silent."""
    import socket

    async def kind_of(port: int) -> str | None:
        console = gwt.Console("127.0.0.1", port, timeout=0.5, connect_timeout=0.5)
        try:
            await console.command("RV")
            return None
        except gwt.ConsoleError as exc:
            return exc.kind
        finally:
            await console.close()

    async def no_key(reader, writer):  # like a NIBE without TELNET.KEY: accept, then close
        writer.close()

    async def silent(reader, writer):
        await asyncio.sleep(5)
        writer.close()

    with socket.socket() as s:  # a port where nothing listens: connection refused
        s.bind(("127.0.0.1", 0))
        closed_port = s.getsockname()[1]
    check("nothing listening: kind unreachable", await kind_of(closed_port) == "unreachable")
    srv = await asyncio.start_server(no_key, "127.0.0.1", 0)
    check("accepted and closed without an answer: kind no_key",
          await kind_of(srv.sockets[0].getsockname()[1]) == "no_key")
    srv.close()
    srv = await asyncio.start_server(silent, "127.0.0.1", 0)
    check("accepted, no answer: kind no_reply", await kind_of(srv.sockets[0].getsockname()[1]) == "no_reply")
    srv.close()

    # An established session that the pump closes (inactivity) is not a missing key: reconnect and go on.
    fake = FakeConsole(REGS, drop_after=1)
    srv = await asyncio.start_server(fake.handle, "127.0.0.1", 0)
    console = gwt.Console("127.0.0.1", srv.sockets[0].getsockname()[1], timeout=1)
    try:
        ok = [await console.command("RV") for _ in range(3)]
        check("session closed after each command: reconnects without an error", len(ok) == 3, ok)
    except gwt.ConsoleError as exc:
        check("session closed after each command: reconnects without an error", False, exc)
    await console.close()
    srv.close()

    # The gateway logs transitions only: lost, a different cause, back.
    events = []
    console = gwt.Console("127.0.0.1", closed_port, timeout=0.5, connect_timeout=0.5)
    gw = gwt.TelnetGateway(console, coils, log=events.append)
    sent = []
    for _ in range(2):
        await gw._read(40004, ("127.0.0.1", 1), lambda d, a: sent.append(d))
    srv = await asyncio.start_server(no_key, "127.0.0.1", 0)
    console.port = srv.sockets[0].getsockname()[1]
    await gw._read(40004, ("127.0.0.1", 1), lambda d, a: sent.append(d))
    srv.close()
    fake = FakeConsole(REGS)
    srv = await asyncio.start_server(fake.handle, "127.0.0.1", 0)
    console.port = srv.sockets[0].getsockname()[1]
    await gw._read(40004, ("127.0.0.1", 1), lambda d, a: sent.append(d))
    await console.close()
    srv.close()
    seq = [(e["event"], e.get("kind")) for e in events]
    check("transitions: unreachable (once), no_key, up",
          seq == [("console_down", "unreachable"), ("console_down", "no_key"), ("console_up", None)], seq)
    check("no answer to Home Assistant while the console is down, one when it is back", len(sent) == 1, len(sent))


def unit_checks(coils) -> None:
    # Allowlist loader: safety settings and read-only registers are dropped.
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
        f.write("47398\n47019  # Max Supply System 1\n40004\n47370 # Allow Additive Heating\n")
    allowed, notes = nibegw.load_write_allowlist(f.name)
    check("allowlist only lets 47398 through", allowed == {47398}, (allowed, notes))
    real = Path(__file__).resolve().parent.parent / "projects/nibe-f1255/homeassistant/write-allow.txt"
    if real.exists():  # only in the development repository
        allowed, notes = nibegw.load_write_allowlist(str(real))
        check("project write-allow.txt = the approved six", allowed == set(ALLOW), notes)
    frame = gwt.pump_frame(0x6A, struct.pack("<H", 40004) + gwt.encode_value(92))
    check("0x5C doubled in the frame", b"\x5c\x5c" in frame[5:-1], frame.hex())
    check("alias: 48043 raw 10 -> 1, other values and registers unchanged",
          (gwt.to_map(48043, 10), gwt.to_map(48043, 0), gwt.to_map(47340, 10)) == (1, 0, 10))


def main():
    coils = nibe.coil_table("F1255")
    if not coils:
        raise SystemExit("nibe library missing")
    unit_checks(coils)
    asyncio.run(asyncio.wait_for(scenario(coils), 60))
    asyncio.run(asyncio.wait_for(holiday_scenario(coils), 30))
    asyncio.run(asyncio.wait_for(interval_scenario(coils), 30))
    asyncio.run(asyncio.wait_for(failure_scenario(coils), 30))
    print("E2E", "PASSED" if not failures else f"FAILED ({len(failures)}: {', '.join(failures)})")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
