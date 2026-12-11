"""The plugin host core, loaded from ``libvisio_plugin_host`` with ctypes.

The same core the device runs (cpp/src/plugin/), behind its C
API (``visio_schema/plugin/visio_plugin_host.h``). A :class:`Backend` supplies
everything outside the plugin; :mod:`visio_schema.plugin.runner` has the
emulated one the SDK tests with.

The library also carries the package rules and the limit profile reader the
device runs (cpp/src/plugin/package/): :func:`manifest_problems`,
:func:`package_problems`, :func:`package_verdict` and :func:`parse_profile`
are those, so the SDK checks a plugin with the device's own code.

The library is found at ``$VISIO_PLUGIN_HOST_LIB``, next to this module (a
wheel), or in a checkout's ``cpp/build/plugin-host`` (``make plugin-host``).
"""
from __future__ import annotations

import ctypes
import os
import sys
import traceback
from ctypes import (
    CFUNCTYPE,
    POINTER,
    Structure,
    c_char_p,
    c_int,
    c_int32,
    c_int64,
    c_long,
    c_size_t,
    c_uint32,
    c_uint64,
    c_void_p,
)
from functools import cache
from pathlib import Path
from typing import NamedTuple, Protocol

from visio_schema.v1.plugin import manifest_pb2

__all__ = [
    "ABI_UNSUPPORTED",
    "EXCEEDS_LIMITS",
    "INVALID_PACKAGE",
    "LIMIT_FIELDS",
    "STATE_NEW",
    "STATE_RUNNING",
    "STATE_STOPPED",
    "Backend",
    "Digest",
    "Host",
    "HostLibraryError",
    "ParsedProfile",
    "abi_versions",
    "import_allowed",
    "library",
    "manifest_problems",
    "module_imports",
    "package_problems",
    "package_verdict",
    "parse_profile",
    "sound_name_problems",
]

API_VERSION = 2
STATE_NEW, STATE_RUNNING, STATE_STOPPED = 0, 1, 2
#: The error codes a device refuses a package with, as the problem lists and
#: verdicts below carry them (package.hpp's kInvalidPackage, kAbiUnsupported,
#: kExceedsLimits; docs/protocol/plugins.md section 3).
INVALID_PACKAGE = "invalid_package"
ABI_UNSUPPORTED = "abi_unsupported"
EXCEEDS_LIMITS = "exceeds_limits"
_HERE = Path(__file__).resolve().parent
_LIB = "libvisio_plugin_host" + (".dylib" if sys.platform == "darwin" else ".so")


class HostLibraryError(RuntimeError):
    pass


class _Manifest(Structure):
    _fields_ = [("id", c_char_p), ("abi_version", c_uint32),
                ("outputs", POINTER(c_char_p)), ("output_count", c_size_t),
                ("network", c_int32), ("memory_kb", c_uint32), ("storage_kb", c_uint32),
                ("sounds", POINTER(c_char_p)), ("sound_count", c_size_t)]


#: vph_limits, in order: host.hpp's Limits, which a profile's [runtime] sets.
LIMIT_FIELDS = ("stack_kb", "instructions_per_call", "max_http_in_flight",
                "max_digests_in_flight", "max_output_topics", "max_timers", "max_open_files",
                "log_lines_per_second", "publish_messages_per_second",
                "publish_bytes_per_second", "commands_per_second", "queue_bytes")


class _Limits(Structure):
    _fields_ = [(f, c_uint64 if f == "queue_bytes" else c_uint32) for f in LIMIT_FIELDS]


_COUNTERS = ("calls", "instructions", "max_instructions_per_call", "init_instructions",
             "storage_used_bytes", "messages_published", "events_delivered", "events_dropped",
             "log_lines_dropped")


class _Counters(Structure):
    _fields_ = [(f, c_uint64) for f in _COUNTERS] + [("peak_memory_kb", c_uint32),
                                                     ("traps", c_uint32)]


class _Entry(Structure):
    _fields_ = [("name", c_char_p), ("is_dir", c_int32), ("size", c_uint64),
                ("mtime_ns", c_int64)]


_ANNOUNCE = CFUNCTYPE(c_int32, c_void_p, c_char_p, c_char_p)
_PUBLISH = CFUNCTYPE(c_int32, c_void_p, c_int32, c_void_p, c_size_t, c_int64)
_COMMAND = CFUNCTYPE(c_int32, c_void_p, c_uint32, c_void_p, c_size_t)
_HTTP = CFUNCTYPE(c_int32, c_void_p, c_uint32, c_void_p, c_size_t, POINTER(c_int32), c_size_t)
_HTTP_CANCEL = CFUNCTYPE(None, c_void_p, c_uint32)
_PLAY = CFUNCTYPE(c_int32, c_void_p, c_char_p)
_LOG = CFUNCTYPE(None, c_void_p, c_int32, c_void_p, c_size_t)
_CLOCK = CFUNCTYPE(c_int64, c_void_p)
_LIST = CFUNCTYPE(c_int, c_void_p, c_char_p, c_void_p)
_STAT = CFUNCTYPE(c_int, c_void_p, c_char_p, POINTER(_Entry))
_OPEN = CFUNCTYPE(c_int, c_void_p, c_char_p, POINTER(c_int))
_CLOSE = CFUNCTYPE(None, c_void_p, c_int)
_REMOVE = CFUNCTYPE(c_int, c_void_p, c_char_p)


class _Backend(Structure):
    _fields_ = [("ctx", c_void_p), ("device_root", c_char_p),
                ("announce", _ANNOUNCE), ("publish", _PUBLISH), ("command", _COMMAND),
                ("http", _HTTP), ("http_cancel", _HTTP_CANCEL), ("play_sound", _PLAY),
                ("log", _LOG), ("monotonic_ns", _CLOCK), ("realtime_ns", _CLOCK),
                ("list_recordings", _LIST), ("stat_recording", _STAT),
                ("open_recording", _OPEN), ("close_recording", _CLOSE),
                ("remove_session", _REMOVE)]


def _candidates() -> list[Path]:
    env = os.environ.get("VISIO_PLUGIN_HOST_LIB")
    if env:
        return [Path(env)]
    return [_HERE / _LIB, _HERE.parents[2] / "cpp" / "build" / "plugin-host" / _LIB]


@cache
def library() -> ctypes.CDLL:
    for path in _candidates():
        if path.is_file():
            lib = ctypes.CDLL(str(path))
            break
    else:
        raise HostLibraryError(
            f"{_LIB} not found (looked in {', '.join(map(str, _candidates()))}). "
            "In a visio-schema checkout, `make plugin-host` builds it.")
    if lib.vph_api_version() != API_VERSION:
        raise HostLibraryError(f"{path}: C API version {lib.vph_api_version()}, "
                               f"this SDK speaks {API_VERSION}")
    sig = {
        "vph_create": (c_void_p, [POINTER(_Backend), POINTER(_Manifest), POINTER(_Limits),
                                  c_char_p, c_char_p]),
        "vph_destroy": (None, [c_void_p]),
        "vph_start": (c_int, [c_void_p, c_char_p, c_size_t]),
        "vph_post": (None, [c_void_p, c_int32, c_int32, c_char_p, c_size_t, c_int64]),
        "vph_post_topic": (None, [c_void_p, c_int32, c_char_p, c_char_p]),
        "vph_pump": (c_int, [c_void_p, c_size_t]),
        "vph_has_pending": (c_int, [c_void_p]),
        "vph_next_timer_ns": (c_int64, [c_void_p]),
        "vph_revoke": (None, [c_void_p, c_int]),
        "vph_shutdown": (None, [c_void_p, c_int64]),
        "vph_state": (c_int, [c_void_p]),
        "vph_last_error": (c_char_p, [c_void_p]),
        "vph_exit_code": (c_int, [c_void_p]),
        "vph_counters_get": (None, [c_void_p, POINTER(_Counters)]),
        "vph_module_imports": (c_long, [c_char_p, c_size_t, c_char_p, c_size_t]),
        "vph_import_allowed": (c_int, [c_char_p]),
        "vph_abi_versions": (c_size_t, [POINTER(c_uint32), c_size_t]),
        "vph_entries_add": (None, [c_void_p, POINTER(_Entry)]),
        "vph_manifest_problems": (c_long, [c_char_p, c_size_t, c_char_p, c_size_t]),
        "vph_package_problems": (c_long, [c_char_p, c_size_t, c_char_p, c_size_t, c_char_p,
                                          c_size_t]),
        "vph_package_verdict": (c_long, [c_char_p, c_size_t, c_char_p, c_size_t, c_char_p,
                                         c_size_t]),
        "vph_sound_name_problems": (c_long, [c_char_p, c_char_p, c_size_t]),
        "vph_digest_new": (c_void_p, [c_int32]),
        "vph_digest_update": (None, [c_void_p, c_char_p, c_size_t]),
        "vph_digest_final": (c_long, [c_void_p, c_char_p, c_size_t]),
        "vph_digest_free": (None, [c_void_p]),
        "vph_profile_parse": (c_void_p, [c_char_p, c_char_p, c_size_t]),
        "vph_profile_free": (None, [c_void_p]),
        "vph_profile_name": (c_char_p, [c_void_p]),
        "vph_profile_description": (c_char_p, [c_void_p]),
        "vph_profile_limits": (c_long, [c_void_p, c_char_p, c_size_t]),
        "vph_profile_runtime": (None, [c_void_p, POINTER(_Limits)]),
        "vph_profile_instructions_per_ms": (c_uint32, [c_void_p]),
    }
    for name, (res, args) in sig.items():
        fn = getattr(lib, name)
        fn.restype, fn.argtypes = res, args
    return lib


def import_allowed(name: str) -> bool:
    """Whether the core serves the import ``module.name``."""
    return bool(library().vph_import_allowed(name.encode()))


def module_imports(module: bytes) -> list[str]:
    """``module.name`` of each import, as the core's loader sees them. A
    module it cannot load raises ValueError."""
    return _answer("vph_module_imports", module, len(module)).split("\n")[:-1]


def abi_versions() -> list[int]:
    out = (c_uint32 * 16)()
    n = library().vph_abi_versions(out, 16)
    return list(out[:min(n, 16)])


# ---- the package rules and limit profiles ------------------------------------------------

def _answer(name: str, *args) -> str:
    """The text a ``vph_*`` function writes into its buffer, sized to fit.
    Its error (a -1) raises ValueError."""
    fn = getattr(library(), name)
    cap = 4096
    while True:
        buf = ctypes.create_string_buffer(cap)
        n = fn(*args, buf, cap)
        if n < 0:
            raise ValueError(buf.value.decode(errors="replace"))
        if n < cap:
            return buf.raw[:n].decode(errors="replace")
        cap = n + 1


def _problems(text: str) -> list[tuple[str, str]]:
    return [(code, sentence) for code, _, sentence in
            (line.partition("\t") for line in text.splitlines())]


def manifest_problems(manifest: bytes) -> list[str]:
    """The rules an encoded ``PluginManifest`` breaks, as sentences."""
    return [s for _, s in _problems(_answer("vph_manifest_problems", manifest, len(manifest)))]


def package_problems(package: bytes, limits: bytes | None = None) -> list[tuple[str, str]]:
    """Every rule a package breaks, as ``(error code, sentence)``: against an
    encoded ``PluginLimits``, or only the ``invalid_package`` rules when
    ``limits`` is None."""
    return _problems(_answer("vph_package_problems", package, len(package), limits,
                             len(limits or b"")))


def package_verdict(package: bytes, limits: bytes) -> tuple[str, str] | None:
    """What a device reporting ``limits`` answers at install: None when it
    takes the package, else ``(error code, message)``."""
    text = _answer("vph_package_verdict", package, len(package), limits, len(limits))
    if not text:
        return None
    code, _, message = text.partition("\t")
    return code, message


def sound_name_problems(name: str) -> list[str]:
    """The rule a sound's ``name`` breaks, as the sentence a device refuses
    the package with; empty when it may name a sound."""
    return [s for _, s in _problems(_answer("vph_sound_name_problems", name.encode()))]


class Digest:
    """A running ``DigestAlgorithm`` (plugin/abi.proto), computed by the
    device's own implementation: ``update`` as hashlib's, ``digest`` its
    big-endian value. Unknown algorithms raise ValueError."""

    def __init__(self, algorithm: int) -> None:
        self._lib = library()
        self._d = self._lib.vph_digest_new(algorithm)
        if not self._d:
            raise ValueError(f"the host core computes no digest algorithm {algorithm}")
        self._final = False

    def update(self, data: bytes) -> None:
        if self._final:
            raise ValueError("update after digest()")
        self._lib.vph_digest_update(self._d, data, len(data))

    def digest(self) -> bytes:
        self._final = True
        n = self._lib.vph_digest_final(self._d, None, 0)
        buf = ctypes.create_string_buffer(n)
        self._lib.vph_digest_final(self._d, buf, n)
        return buf.raw

    def __del__(self) -> None:
        if getattr(self, "_d", None):
            self._lib.vph_digest_free(self._d)
            self._d = None


class ParsedProfile(NamedTuple):
    name: str
    description: str
    limits: bytes  # an encoded PluginLimits
    runtime: dict  # the host core's limits, by LIMIT_FIELDS name
    instructions_per_ms: int


def parse_profile(text: str) -> ParsedProfile:
    """A limit profile's TOML, read by the reader the device runs."""
    lib = library()
    err = ctypes.create_string_buffer(1024)
    h = lib.vph_profile_parse(text.encode(), err, len(err))
    if not h:
        raise ValueError(err.value.decode(errors="replace"))
    try:
        n = lib.vph_profile_limits(h, None, 0)
        limits = ctypes.create_string_buffer(max(n, 1))
        lib.vph_profile_limits(h, limits, len(limits))
        runtime = _Limits()
        lib.vph_profile_runtime(h, ctypes.byref(runtime))
        return ParsedProfile(lib.vph_profile_name(h).decode(),
                             lib.vph_profile_description(h).decode(), limits.raw[:n],
                             {f: getattr(runtime, f) for f in LIMIT_FIELDS},
                             lib.vph_profile_instructions_per_ms(h))
    finally:
        lib.vph_profile_free(h)


class Backend(Protocol):
    """Everything outside the plugin (host.hpp's Backend). Errors: an
    ErrorCode (negative int) where the method returns one, a POSIX errno for
    the /recordings methods."""

    device_root: str

    def announce(self, topic: str, schema: str) -> int: ...
    def publish(self, id: int, data: bytes, capture_ns: int) -> int: ...
    def command(self, request_id: int, data: bytes) -> int: ...
    def http(self, request_id: int, raw: bytes, segment_fds: list[int]) -> int: ...
    def http_cancel(self, request_id: int) -> None: ...
    def play_sound(self, name: str) -> int: ...
    def log(self, level: int, line: str) -> None: ...
    def monotonic_ns(self) -> int: ...
    def realtime_ns(self) -> int: ...
    def list_recordings(self, dir: str) -> tuple[int, list[tuple[str, bool, int, int]]]: ...
    def stat_recording(self, path: str) -> tuple[int, tuple[bool, int, int] | None]: ...
    def open_recording(self, path: str) -> tuple[int, int]: ...
    def close_recording(self, fd: int) -> None: ...
    def remove_session(self, session: str) -> int: ...


class Host:
    """One plugin in the host core. Not thread-safe, like the core."""

    def __init__(self, backend: Backend, manifest: manifest_pb2.PluginManifest, limits: dict,
                 data_dir: str | Path, config_dir: str | Path,
                 sounds: list[str] | tuple[str, ...] = ()) -> None:
        self._h = None  # until vph_create, so a refused start closes nothing
        self._lib = library()
        self._backend = backend
        #: Tracebacks of backend callbacks that raised (each answered an error).
        self.errors: list[str] = []
        self._keep: list = []  # everything the C side points at

        def strings(values) -> tuple:
            arr = (c_char_p * max(len(values), 1))(*[v.encode() for v in values])
            self._keep.append(arr)
            return arr, len(values)

        outputs, n_out = strings([o.topic for o in manifest.outputs])
        sound_names, n_snd = strings(list(sounds))
        self._manifest = _Manifest(manifest.id.encode(), manifest.abi_version, outputs, n_out,
                                   int(manifest.network), manifest.resources.memory_kb,
                                   manifest.resources.storage_kb, sound_names, n_snd)
        unknown = set(limits) - set(LIMIT_FIELDS)
        if unknown:
            raise ValueError(f"unknown host limits: {', '.join(sorted(unknown))}")
        missing = [f for f in LIMIT_FIELDS if f not in limits]
        if missing:
            raise ValueError(f"host limits missing: {', '.join(missing)}")
        lim = _Limits()
        for f in LIMIT_FIELDS:
            setattr(lim, f, int(limits[f]))
        self._limits = lim

        b = backend
        cb = self._guard
        fns = _Backend(
            None, b.device_root.encode(),
            _ANNOUNCE(cb(lambda _c, t, s: b.announce(t.decode(), s.decode()), -6)),
            _PUBLISH(cb(lambda _c, i, d, n, ns: b.publish(i, ctypes.string_at(d, n), ns), -6)),
            _COMMAND(cb(lambda _c, r, d, n: b.command(r, ctypes.string_at(d, n)), -6)),
            _HTTP(cb(lambda _c, r, d, n, fds, k: b.http(r, ctypes.string_at(d, n),
                                                        [fds[i] for i in range(k)]), -8)),
            _HTTP_CANCEL(cb(lambda _c, r: b.http_cancel(r), None)),
            _PLAY(cb(lambda _c, n: b.play_sound(n.decode()), -6)),
            _LOG(cb(lambda _c, lv, d, n: b.log(lv, ctypes.string_at(d, n).decode(
                errors="replace")), None)),
            _CLOCK(cb(lambda _c: b.monotonic_ns(), 0)),
            _CLOCK(cb(lambda _c: b.realtime_ns(), 0)),
            _LIST(cb(self._list, 5)),
            _STAT(cb(self._stat, 5)),
            _OPEN(cb(self._open, 5)),
            _CLOSE(cb(lambda _c, fd: b.close_recording(fd), None)),
            _REMOVE(cb(lambda _c, s: b.remove_session(s.decode()), 5)),
        )
        self._fns = fns
        self._h = self._lib.vph_create(ctypes.byref(fns), ctypes.byref(self._manifest),
                                       ctypes.byref(lim), str(data_dir).encode(),
                                       str(config_dir).encode())
        if not self._h:
            raise HostLibraryError("vph_create refused its arguments")

    def _guard(self, fn, on_error):
        def call(*args):
            try:
                return fn(*args)
            except Exception:  # a ctypes callback must not raise into C
                self.errors.append(traceback.format_exc())
                return on_error
        return call

    def _list(self, _ctx, d, out) -> int:
        err, entries = self._backend.list_recordings(d.decode())
        for name, is_dir, size, mtime_ns in entries:
            e = _Entry(name.encode(), int(is_dir), size, mtime_ns)
            self._lib.vph_entries_add(out, ctypes.byref(e))
        return err

    def _stat(self, _ctx, path, out) -> int:
        err, st = self._backend.stat_recording(path.decode())
        if st is not None:
            out.contents.is_dir, out.contents.size, out.contents.mtime_ns = int(st[0]), st[1], st[2]
        return err

    def _open(self, _ctx, path, fd_out) -> int:
        err, fd = self._backend.open_recording(path.decode())
        fd_out[0] = fd
        return err

    # ---- the core ----------------------------------------------------------------

    def start(self, module: bytes) -> bool:
        return bool(self._lib.vph_start(self._h, module, len(module)))

    def post(self, kind: int, handle: int, payload: bytes = b"", value: int = 0) -> None:
        self._lib.vph_post(self._h, kind, handle, payload, len(payload), value)

    def post_topic(self, handle: int, topic: str, schema: str) -> None:
        self._lib.vph_post_topic(self._h, handle, topic.encode(), schema.encode())

    def pump(self, max_events: int = -1) -> bool:
        n = max_events if max_events >= 0 else ctypes.c_size_t(-1).value
        return bool(self._lib.vph_pump(self._h, n))

    def has_pending(self) -> bool:
        return bool(self._lib.vph_has_pending(self._h))

    def next_timer_ns(self) -> int:
        return self._lib.vph_next_timer_ns(self._h)

    def revoke(self, host_fd: int) -> None:
        self._lib.vph_revoke(self._h, host_fd)

    def shutdown(self, ms_left: int) -> None:
        self._lib.vph_shutdown(self._h, ms_left)

    @property
    def state(self) -> int:
        return self._lib.vph_state(self._h)

    @property
    def last_error(self) -> str:
        return self._lib.vph_last_error(self._h).decode()

    @property
    def exit_code(self) -> int:
        return self._lib.vph_exit_code(self._h)

    def counters(self) -> dict:
        c = _Counters()
        self._lib.vph_counters_get(self._h, ctypes.byref(c))
        return {f: getattr(c, f) for f, _ in _Counters._fields_}

    def close(self) -> None:
        if self._h:
            self._lib.vph_destroy(self._h)
            self._h = None

    def __del__(self) -> None:
        self.close()
