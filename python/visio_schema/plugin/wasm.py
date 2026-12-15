"""What a WebAssembly module imports, exports and asks of memory.

Just enough of the binary format for the build's checks; the host core
(``host``) is what actually loads and validates a module.
"""
from __future__ import annotations

from dataclasses import dataclass, field

__all__ = ["ModuleInfo", "WasmError", "parse"]

PAGE = 65536
_KINDS = {0: "func", 1: "table", 2: "memory", 3: "global"}


class WasmError(ValueError):
    """Not a WebAssembly module, or a malformed one."""


@dataclass
class ModuleInfo:
    #: (module, name, kind), in the module's order.
    imports: list[tuple[str, str, str]] = field(default_factory=list)
    #: name -> kind
    exports: dict[str, str] = field(default_factory=dict)
    #: The linear memory's initial and maximum size in pages; max is None when
    #: the module sets none (the device then caps it at memory_kb).
    memory_min: int = 0
    memory_max: int | None = None


class _Reader:
    def __init__(self, data: bytes, pos: int = 0, end: int | None = None) -> None:
        self.data, self.pos = data, pos
        self.end = len(data) if end is None else end

    def byte(self) -> int:
        if self.pos >= self.end:
            raise WasmError("truncated module")
        b = self.data[self.pos]
        self.pos += 1
        return b

    def uleb(self) -> int:
        result = shift = 0
        while True:
            b = self.byte()
            result |= (b & 0x7F) << shift
            if not b & 0x80:
                return result
            shift += 7
            if shift > 63:
                raise WasmError("LEB128 too long")

    def name(self) -> str:
        n = self.uleb()
        if self.pos + n > self.end:
            raise WasmError("truncated name")
        s = self.data[self.pos:self.pos + n]
        self.pos += n
        try:
            return s.decode()
        except UnicodeDecodeError:
            raise WasmError("a name is not UTF-8") from None

    def limits(self) -> tuple[int, int | None]:
        flags = self.byte()
        lo = self.uleb()
        hi = self.uleb() if flags & 1 else None
        return lo, hi


def parse(module: bytes) -> ModuleInfo:
    if module[:4] != b"\0asm":
        raise WasmError("not a WebAssembly module (no \\0asm magic)")
    if module[4:8] != b"\x01\0\0\0":
        raise WasmError("not a version 1 WebAssembly module (a component?)")
    info = ModuleInfo()
    r = _Reader(module, 8)
    while r.pos < r.end:
        section = r.byte()
        size = r.uleb()
        body = _Reader(module, r.pos, r.pos + size)
        if body.end > len(module):
            raise WasmError("truncated section")
        if section == 2:  # imports
            for _ in range(body.uleb()):
                mod, name, kind = body.name(), body.name(), body.byte()
                if kind == 0:
                    body.uleb()
                elif kind == 1:
                    body.byte()
                    body.limits()
                elif kind == 2:
                    info.memory_min, info.memory_max = body.limits()
                elif kind == 3:
                    body.byte()
                    body.byte()
                else:
                    raise WasmError(f"unknown import kind {kind}")
                info.imports.append((mod, name, _KINDS[kind]))
        elif section == 5:  # memories
            if body.uleb():
                info.memory_min, info.memory_max = body.limits()
        elif section == 7:  # exports
            for _ in range(body.uleb()):
                name, kind = body.name(), body.byte()
                body.uleb()
                info.exports[name] = _KINDS.get(kind, "unknown")
        r.pos = body.end
    return info
