"""NIBE RS485 accessory bus (F series, MODBUS 40 / RMU 40 / NibeGW).

Based on the public implementations (openHAB nibeheatpump binding/NibeGW, NibeGW-RasPi,
esphome-nibe and the Python library yozik04/nibe).

Heat pump -> accessory:  5C 00 <addr> <cmd> <len> <data…> <chk>
    chk = XOR of addr..data (the 00 does not count); if chk == 0x5C, 0xC5 is sent.
    0x5C in the data is doubled (5C 5C) on the wire; LEN and chk count the wire bytes.
    The address is 16 bit big endian (MODBUS 40 = 00 20).
Accessory -> heat pump:  C0 <cmd> <len> <data…> <chk>     chk = XOR of C0..data (0x5C -> 0xC5)
Acknowledgement: 06 (ACK) or 15 (NAK), one byte.
Serial: 9600 baud, 8N1.
"""
from __future__ import annotations

import struct

NAME = "nibe"
DESCRIPTION = "NIBE RS485 accessory bus (MODBUS 40/RMU 40, NibeGW), F series"

ADDRESSES = {0x16: "SMS40", 0x19: "RMU40-S1", 0x1A: "RMU40-S2", 0x1B: "RMU40-S3", 0x1C: "RMU40-S4", 0x20: "MODBUS40"}
COMMANDS = {
    0x68: "MODBUS_DATA_MSG",   # LOG: up to 20 registers per message (reg u16le + value u16le)
    0x69: "MODBUS_READ_REQ",
    0x6A: "MODBUS_READ_RESP",
    0x6B: "MODBUS_WRITE_REQ",
    0x6C: "MODBUS_WRITE_RESP",
    0x6D: "PRODUCT_INFO_MSG",  # 1 byte ?, version u16 BE, model name ASCII; about every 15 s
    0x6E: "MODBUS_ADDRESS_MSG",
    0xEE: "ACCESSORY_VERSION_REQ",
    0x60: "RMU_WRITE_REQ",
    0x62: "RMU_DATA_MSG",
    0x63: "RMU_DATA_REQ",
    0xB1: "STRING_MSG",
}
ACK, NAK = 0x06, 0x15


def xor(data: bytes) -> int:
    r = 0
    for b in data:
        r ^= b
    return r


def pump_checksum(addr: int, cmd: int, data: bytes) -> int:
    c = xor(bytes([0x00, addr, cmd, len(data)]) + data)
    return 0xC5 if c == 0x5C else c


def acc_checksum(body: bytes) -> int:
    c = xor(body)
    return 0xC5 if c == 0x5C else c


def build_accessory(cmd: int, data: bytes) -> bytes:
    body = bytes([0xC0, cmd, len(data)]) + data
    return body + bytes([acc_checksum(body)])


def _read_pump_frame(buf: bytes, i: int):
    """Try to read a 5C frame starting at i. Returns (frame dict, next index) or None."""
    n = len(buf)
    if i + 5 >= n or buf[i + 1] != 0x00:
        return None
    addr, cmd, ln = buf[i + 2], buf[i + 3], buf[i + 4]
    # variant A (as in openHAB/NibeGW): LEN and checksum over the bytes as on the wire,
    # so with doubled 5C; the data is unescaped afterwards.
    j = i + 5 + ln
    if j < n and buf[j] == pump_checksum(addr, cmd, buf[i + 5 : j]):
        wire = buf[i + 5 : j]
        data = wire.replace(b"\x5c\x5c", b"\x5c")
        return _decode_pump(addr, cmd, data, buf[i : j + 1], i, escaped=data != wire), j + 1
    # variant B: LEN counts unescaped bytes (fallback, in case an implementation differs)
    j, data = i + 5, bytearray()
    while len(data) < ln and j < n:
        if buf[j] == 0x5C and j + 1 < n and buf[j + 1] == 0x5C:
            data.append(0x5C)
            j += 2
        else:
            data.append(buf[j])
            j += 1
    if len(data) == ln and j < n and buf[j] == pump_checksum(addr, cmd, bytes(data)):
        return _decode_pump(addr, cmd, bytes(data), buf[i : j + 1], i, escaped=j - i - 5 != ln), j + 1
    return None


def _read_acc_frame(buf: bytes, i: int):
    n = len(buf)
    if i + 3 >= n:
        return None
    cmd, ln = buf[i + 1], buf[i + 2]
    j = i + 3 + ln
    if j < n and buf[j] == acc_checksum(buf[i:j]):
        data = buf[i + 3 : j]
        f = {"offset": i, "length": j + 1 - i, "hex": buf[i : j + 1].hex(), "valid": True,
             "direction": "accessory->pump", "cmd": cmd, "command": COMMANDS.get(cmd, f"0x{cmd:02x}"), "data": data.hex()}
        if cmd == 0x69 and ln >= 2:
            f["register"] = struct.unpack_from("<H", data, 0)[0]
        elif cmd == 0x6B and ln >= 6:
            f["register"] = struct.unpack_from("<H", data, 0)[0]
            f["value_raw"] = struct.unpack_from("<I", data, 2)[0]
        return f, j + 1
    return None


def _decode_pump(addr, cmd, data: bytes, raw: bytes, offset: int, escaped: bool) -> dict:
    f = {"offset": offset, "length": len(raw), "hex": raw.hex(), "valid": True, "direction": "pump->accessory",
         "address": addr, "address_name": ADDRESSES.get(addr, f"0x{addr:02x}"), "cmd": cmd,
         "command": COMMANDS.get(cmd, f"0x{cmd:02x}"), "data": data.hex(), "escaped": escaped}
    if cmd == 0x68:
        pairs = []
        for k in range(0, len(data) - 3, 4):
            reg, val = struct.unpack_from("<HH", data, k)
            if reg != 0xFFFF:
                pairs.append([reg, val])
        f["registers"] = pairs
    elif cmd == 0x6A and len(data) >= 6:
        f["register"] = struct.unpack_from("<H", data, 0)[0]
        f["value_raw"] = struct.unpack_from("<I", data, 2)[0]
    elif cmd == 0x6C and data:
        f["result"] = data[0]
    elif cmd == 0x6D and len(data) >= 3:
        f["version"] = int.from_bytes(data[1:3], "big")
        f["text"] = "".join(chr(b) if 32 <= b < 127 else "." for b in data[3:])
    elif cmd == 0x6E and data:
        f["modbus_address"] = data[0]
    return f


def find_frames(buf: bytes) -> list[dict]:
    frames, i, n = [], 0, len(buf)
    prev_end = -1
    while i < n:
        b = buf[i]
        res = None
        if b == 0x5C:
            res = _read_pump_frame(buf, i)
        elif b == 0xC0:
            res = _read_acc_frame(buf, i)
        elif b in (ACK, NAK) and i == prev_end:
            frames.append({"offset": i, "length": 1, "hex": f"{b:02x}", "valid": True,
                           "direction": "accessory->pump", "command": "ACK" if b == ACK else "NAK"})
            prev_end = i + 1
            i += 1
            continue
        if res:
            f, nxt = res
            frames.append(f)
            prev_end = nxt
            i = nxt
        else:
            i += 1
    return frames


def describe(f: dict) -> str:
    s = f"{f['direction']:15s} {f['command']:<22s}"
    if "address_name" in f:
        s += f" to {f['address_name']:<9s}"
    if "registers" in f:
        s += " " + " ".join(f"{r}={v}" for r, v in f["registers"][:20])
    if "register" in f:
        s += f" reg={f['register']}"
    if "value_raw" in f:
        s += f" value={f['value_raw']}"
    if "version" in f:
        s += f" version={f['version']}"
    if "text" in f:
        s += f" {f['text']!r}"
    return s


_COILS = {}


def coil_table(model: str = "F1255"):
    """Register definitions from the nibe library (yozik04/nibe), if installed."""
    if model in _COILS:
        return _COILS[model]
    table = {}
    try:
        import asyncio

        from nibe.heatpump import HeatPump, Model

        hp = HeatPump(getattr(Model, model))
        asyncio.run(hp.initialize())
        for coil in hp.get_coils():
            table[coil.address] = coil
    except Exception:  # library missing or model unknown
        table = {}
    _COILS[model] = table
    return table


def annotate(reg: int, raw: int, model: str = "F1255") -> str:
    coil = coil_table(model).get(reg)
    if not coil:
        return f"{reg}={raw}"
    size = getattr(coil, "size", None)
    val = raw
    name = getattr(size, "name", str(size)) if size is not None else ""
    if name.startswith("s") or "INT" in name and not name.startswith("U"):
        bits = 8 if "8" in name else 16 if "16" in name else 32
        if val >= 1 << (bits - 1):
            val -= 1 << bits
    factor = getattr(coil, "factor", 1) or 1
    unit = getattr(coil, "unit", "") or ""
    return f"{reg} {coil.name}={val / factor:g}{unit}"
