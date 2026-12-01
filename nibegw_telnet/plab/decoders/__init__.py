"""Protocol decoders. Every decoder is a module with:

    NAME: str
    DESCRIPTION: str
    find_frames(buf: bytes) -> list[dict]   # dict with at least offset, length, hex, valid
    describe(frame: dict) -> str            # one line for humans

New decoder: create plab/decoders/<name>.py and add it to REGISTRY.
"""
from __future__ import annotations

import importlib

REGISTRY = {
    "modbus-rtu": "plab.decoders.modbus_rtu",
    "modbus-tcp": "plab.decoders.modbus_tcp",
    "nibe": "plab.decoders.nibe",
}


def get(name: str):
    if name not in REGISTRY:
        # also allow a full module path, for example projects.x.decoder
        try:
            return importlib.import_module(name)
        except ImportError:
            raise SystemExit(f"Unknown decoder '{name}'. Available: {', '.join(REGISTRY)}")
    return importlib.import_module(REGISTRY[name])


def all_decoders():
    return {n: importlib.import_module(m) for n, m in REGISTRY.items()}
