"""Run a plugin on this machine: the device's host core, an emulated device.

:class:`Runner` puts a module in the host core (:mod:`.host`) behind an
emulated device: topics the caller delivers (from an MCAP, injected button
presses, ...), commands a scripted fake device answers, HTTP a stub answers,
``/recordings`` from a directory of sessions, and ``/data`` and ``/config`` in
a temporary directory. Time is virtual: :meth:`Runner.run_until` jumps the
clock from one due thing to the next, so a ten-minute scenario runs in the
time its events take.

What leaves the plugin — published messages, commands, HTTP requests, sounds,
log lines — is captured for the caller. Every number is an exact counter: the
CPU figures are exact instruction counts, turned into time with the board's
measured interpreter speed (its limit profile).
"""
from __future__ import annotations

import errno
import fnmatch
import hashlib
import heapq
import itertools
import os
import shutil
import stat
import tempfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from visio_schema.plugin import host as hostlib
from visio_schema.plugin.profiles import Profile
from visio_schema.v1.control import command_pb2, command_result_pb2
from visio_schema.v1.plugin import abi_pb2, manifest_pb2

__all__ = [
    "CommandRule",
    "HttpCall",
    "HttpStub",
    "Published",
    "Runner",
    "core_limits",
    "topic_matches",
]

_NS_PER_MS = 1_000_000
_BODY_CHUNK = 64 * 1024
_KEEP_BODY = 1 << 20  # request bodies up to this size are kept for inspection
_MAX_EVENTS = 1_000_000  # a runaway plugin <-> device loop ends the run
# The first topic handle. A device's handle is the bus's stream id for the
# topic: 16 and up, and on a rig's head well past 64. Starting here makes a
# plugin that indexes an array by handle fail in its tests, not on a device.
_FIRST_TOPIC_HANDLE = 1000


def core_limits(profile: Profile) -> dict:
    """The host core's limits for a board of ``profile``."""
    limits = dict(profile.runtime)
    limits["max_http_in_flight"] = profile.limits.max_http_in_flight
    limits["max_output_topics"] = profile.limits.max_output_topics
    return limits


def topic_matches(pattern: str, topic: str) -> bool:
    """SetStreamPolicy.Rule's glob: '*' is one segment, '**' zero or more."""
    p, t = pattern.strip("/").split("/"), topic.strip("/").split("/")

    def match(i: int, j: int) -> bool:
        if i == len(p):
            return j == len(t)
        if p[i] == "**":
            return any(match(i + 1, k) for k in range(j, len(t) + 1))
        if j == len(t):
            return False
        return (p[i] == "*" or p[i] == t[j]) and match(i + 1, j + 1)

    return match(0, 0)


# ---- digests the emulated HTTP stack returns in HttpDone -------------------------

def _reflected_table(poly: int, width: int) -> list[int]:
    table = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = (c >> 1) ^ poly if c & 1 else c >> 1
        table.append(c & ((1 << width) - 1))
    return table


_CRC32C = _reflected_table(0x82F63B78, 32)
_CRC64 = _reflected_table(0xC96C5795D7870F42, 64)


class _Crc:
    def __init__(self, table: list[int], width: int) -> None:
        self.table, self.width, self.mask = table, width, (1 << width) - 1
        self.crc = self.mask

    def update(self, data: bytes) -> None:
        crc, table = self.crc, self.table
        for b in data:
            crc = table[(crc ^ b) & 0xFF] ^ (crc >> 8)
        self.crc = crc

    def digest(self) -> bytes:
        return ((self.crc ^ self.mask) & self.mask).to_bytes(self.width // 8, "big")


class _Crc32:
    def __init__(self) -> None:
        self.crc = 0

    def update(self, data: bytes) -> None:
        self.crc = zlib.crc32(data, self.crc)

    def digest(self) -> bytes:
        return self.crc.to_bytes(4, "big")


def _digester(algorithm: int):
    return {
        abi_pb2.DIGEST_SHA256: lambda: hashlib.sha256(),
        abi_pb2.DIGEST_MD5: lambda: hashlib.md5(),
        abi_pb2.DIGEST_CRC32: _Crc32,
        abi_pb2.DIGEST_CRC32C: lambda: _Crc(_CRC32C, 32),
        abi_pb2.DIGEST_CRC64_ECMA: lambda: _Crc(_CRC64, 64),
    }[algorithm]()


# ---- what the emulated device does and records -------------------------------------

@dataclass
class CommandRule:
    """How the fake device answers a command: ``command`` is the Command body's
    field name (``start_recording``) or ``*``."""

    command: str = "*"
    ok: bool = True
    error_code: str = ""
    error_message: str = ""
    latency_ms: int = 1


@dataclass
class HttpStub:
    """An HTTP answer for requests whose method and URL match (globs)."""

    method: str = "*"
    url: str = "*"
    status: int = 200
    headers: dict = field(default_factory=dict)
    body: bytes = b""
    #: An ErrorCode to fail with instead (ERROR_NETWORK, ERROR_TIMEOUT, ...).
    error: int = 0
    error_message: str = ""
    latency_ms: int = 1
    #: Answers this many requests, then no more; 0 = any number.
    times: int = 0
    used: int = field(default=0, init=False)


@dataclass
class HttpCall:
    method: str
    url: str
    headers: dict
    body_size: int
    body_sha256: str
    body: bytes | None  # kept when small
    time_ns: int


@dataclass
class Published:
    topic: str
    schema: str
    payload: bytes
    capture_ns: int


class Runner:
    """One plugin on an emulated device. Not thread-safe."""

    def __init__(self, module: bytes, manifest: manifest_pb2.PluginManifest, profile: Profile,
                 *, sounds: list[str] | tuple[str, ...] = (), device_root: str = "/head",
                 settings: dict[str, str] | None = None, recordings: Path | None = None,
                 commands: list[CommandRule] | None = None,
                 http: list[HttpStub] | None = None, speaker: bool = True,
                 start_ns: int = 1_000_000_000, realtime_base_ns: int = 1_764_921_600 * 10**9,
                 workdir: Path | None = None) -> None:
        self.module, self.manifest, self.profile = module, manifest, profile
        self.device_root = device_root
        self.speaker = speaker
        self.command_rules = list(commands or [])
        self.http_stubs = list(http or [])
        self.clock_ns = start_ns
        self.start_ns = start_ns
        self._realtime_base = realtime_base_ns - start_ns

        self._tmp = None
        if workdir is None:
            self._tmp = tempfile.TemporaryDirectory(prefix="visio-plugin-")
            workdir = Path(self._tmp.name)
        self.workdir = Path(workdir)
        self.data_dir = self.workdir / "data"
        self.config_dir = self.workdir / "config"
        self.recordings_dir = self.workdir / "recordings"
        for d in (self.data_dir, self.config_dir):
            d.mkdir(parents=True, exist_ok=True)
        if recordings is not None:
            shutil.copytree(recordings, self.recordings_dir, dirs_exist_ok=True)
        else:
            self.recordings_dir.mkdir(exist_ok=True)
        values = {s.key: s.default_value for s in manifest.settings}
        values.update(settings or {})
        for key, value in values.items():
            (self.config_dir / key).write_text(str(value))

        # Captured output.
        self.published: list[Published] = []
        self.commands: list[command_pb2.Command] = []
        self.http_calls: list[HttpCall] = []
        self.sounds: list[str] = []
        self.logs: list[tuple[int, str]] = []
        self.removed_sessions: list[str] = []

        self._outputs: dict[int, tuple[str, str]] = {}
        self._topics: dict[str, int] = {}
        self._last_delivered: dict[str, int] = {}
        self._schedule: list = []
        self._seq = itertools.count()
        self._command_id = itertools.count(1)
        self._events = 0
        self._open_recordings: set[int] = set()
        # Exact CPU accounting: instructions per cpu window, by when they ran.
        self.window_instructions: dict[int, int] = {}
        self._counted = 0

        self.host = hostlib.Host(self, manifest, core_limits(profile), self.data_dir,
                                 self.config_dir, sounds)

    # ---- driving -----------------------------------------------------------------------

    def start(self) -> bool:
        ok = self.host.start(self.module)
        self._account()
        return ok

    @property
    def running(self) -> bool:
        return self.host.state == hostlib.STATE_RUNNING

    def deliver(self, topic: str, schema: str, payload: bytes, capture_ns: int) -> bool:
        """A message on the bus now: delivered if a subscription matches and its
        rate limit allows, as the device's plugin link does."""
        sub = next((s for s in self.manifest.subscribe if topic_matches(s.topic, topic)), None)
        if sub is None:
            return False
        if sub.max_rate_hz:
            last = self._last_delivered.get(topic)
            if last is not None and capture_ns - last < 10**9 // sub.max_rate_hz:
                return False
        self._last_delivered[topic] = capture_ns
        handle = self._topics.get(topic)
        if handle is None:
            handle = self._topics[topic] = _FIRST_TOPIC_HANDLE + len(self._topics)
            self.host.post_topic(handle, topic, schema)
        self.host.post(abi_pb2.EVENT_MESSAGE, handle, payload, capture_ns)
        return True

    def at(self, time_ns: int, fn, tag=None) -> None:
        """Run ``fn()`` when the clock reaches ``time_ns``."""
        heapq.heappush(self._schedule, (time_ns, next(self._seq), fn, tag))

    def configure(self, settings: dict[str, str]) -> None:
        """A client changed settings: /config is rewritten, the plugin told."""
        for key, value in settings.items():
            (self.config_dir / key).write_text(str(value))
        self.host.post(abi_pb2.EVENT_CONFIG_CHANGED, 0)

    def pump(self) -> None:
        while self.running:
            self.host.pump(256)
            self._account()
            if not self.host.has_pending():
                break
            self._events += 256
            if self._events > _MAX_EVENTS:
                raise RuntimeError("over a million events without the clock moving: "
                                   "the plugin and the emulated device are in a loop")

    def run_until(self, time_ns: int) -> None:
        """Advance the clock to ``time_ns``, running everything due on the way."""
        self.pump()
        while self.running:
            due = [t for t in (self._schedule[0][0] if self._schedule else None,
                               self.host.next_timer_ns()) if t is not None and t >= 0]
            nxt = min(due) if due else None
            if nxt is None or nxt > time_ns:
                break
            self.clock_ns = max(self.clock_ns, nxt)
            self._events = 0
            while self._schedule and self._schedule[0][0] <= self.clock_ns:
                _, _, fn, _ = heapq.heappop(self._schedule)
                fn()
            self.pump()
        self.clock_ns = max(self.clock_ns, time_ns)
        self.pump()

    def shutdown(self, ms_left: int = 1000) -> None:
        self.host.shutdown(ms_left)
        self._account()

    def counters(self) -> dict:
        return self.host.counters()

    def close(self) -> None:
        self.host.close()
        for fd in list(self._open_recordings):
            os.close(fd)
        self._open_recordings.clear()
        if self._tmp is not None:
            self._tmp.cleanup()
            self._tmp = None

    def __enter__(self) -> Runner:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _account(self) -> None:
        total = self.host.counters()["instructions"]
        window_ns = self.profile.limits.cpu_window_ms * _NS_PER_MS
        window = (self.clock_ns - self.start_ns) // window_ns if window_ns else 0
        self.window_instructions[window] = (self.window_instructions.get(window, 0)
                                            + total - self._counted)
        self._counted = total

    # ---- the Backend the core calls ------------------------------------------------------

    def announce(self, topic: str, schema: str) -> int:
        out_id = len(self._outputs)
        self._outputs[out_id] = (topic, schema)
        return out_id

    def publish(self, out_id: int, data: bytes, capture_ns: int) -> int:
        topic, schema = self._outputs[out_id]
        self.published.append(Published(topic, schema, data, capture_ns))
        return 0

    def command(self, request_id: int, data: bytes) -> int:
        cmd = command_pb2.Command.FromString(data)
        if not cmd.command_id:
            cmd.command_id = next(self._command_id)
        if not cmd.target_device:
            cmd.target_device = self.device_root.strip("/")
        self.commands.append(cmd)
        name = cmd.WhichOneof("body") or ""
        rule = next((r for r in self.command_rules if r.command in ("*", name)), CommandRule())
        result = command_result_pb2.CommandResult(
            command_id=cmd.command_id, ok=rule.ok, error_code=rule.error_code,
            error_message=rule.error_message).SerializeToString()
        self.at(self.clock_ns + rule.latency_ms * _NS_PER_MS,
                lambda: self.host.post(abi_pb2.EVENT_COMMAND_RESULT, request_id, result))
        return 0

    def http(self, request_id: int, raw: bytes, segment_fds: list[int]) -> int:
        req = abi_pb2.HttpRequest.FromString(raw)
        digests = [_digester(a) for a in req.body_digests]
        whole = hashlib.sha256()
        kept = bytearray()
        size = 0
        read_error = None
        try:
            for seg, fd in zip(req.body, segment_fds, strict=True):
                pieces = [seg.data] if seg.WhichOneof("source") == "data" else self._read_range(
                    fd, seg.file.offset, seg.file.length)
                for piece in pieces:
                    for d in digests:
                        d.update(piece)
                    whole.update(piece)
                    if size + len(piece) <= _KEEP_BODY:
                        kept += piece
                    size += len(piece)
        except OSError as e:  # the device ends the request the same way
            read_error = f"reading the body: {e.strerror or e}"
        headers = {h.name: h.value for h in req.headers}
        self.http_calls.append(HttpCall(req.method, req.url, headers, size, whole.hexdigest(),
                                        bytes(kept) if size <= _KEEP_BODY else None,
                                        self.clock_ns))
        stub = next((s for s in self.http_stubs
                     if fnmatch.fnmatchcase(req.method, s.method)
                     and fnmatch.fnmatchcase(req.url, s.url)
                     and not (s.times and s.used >= s.times)), None)
        if stub is not None:
            stub.used += 1
        when = self.clock_ns + (stub.latency_ms if stub else 1) * _NS_PER_MS
        done = abi_pb2.HttpDone(bytes_sent=size)
        if read_error is not None:
            done.error, done.error_message = abi_pb2.ERROR_IO, read_error
        elif stub is None:
            done.error = abi_pb2.ERROR_NETWORK
            done.error_message = f"no HTTP stub for {req.method} {req.url}"
        elif stub.error:
            done.error, done.error_message = stub.error, stub.error_message
        else:
            head = abi_pb2.HttpResponseHead(status=stub.status)
            for k, v in stub.headers.items():
                head.headers.add(name=k, value=str(v))
            self.at(when, lambda: self.host.post(abi_pb2.EVENT_HTTP_HEAD, request_id,
                                                 head.SerializeToString()), request_id)
            for i in range(0, len(stub.body), _BODY_CHUNK):
                piece = stub.body[i:i + _BODY_CHUNK]
                self.at(when, lambda p=piece: self.host.post(abi_pb2.EVENT_HTTP_BODY,
                                                             request_id, p), request_id)
            done.status = stub.status
            done.bytes_received = len(stub.body)
            for a, d in zip(req.body_digests, digests, strict=True):
                done.body_digests.add(algorithm=a, value=d.digest())
        payload = done.SerializeToString()
        self.at(when, lambda: self.host.post(abi_pb2.EVENT_HTTP_DONE, request_id, payload),
                request_id)
        return 0

    @staticmethod
    def _read_range(fd: int, offset: int, length: int):
        while length:
            piece = os.pread(fd, min(length, _BODY_CHUNK), offset)
            if not piece:
                raise OSError(errno.EIO, "file shorter than its range")
            yield piece
            offset += len(piece)
            length -= len(piece)

    def http_cancel(self, request_id: int) -> None:
        self._schedule = [e for e in self._schedule if e[3] != request_id]
        heapq.heapify(self._schedule)

    def play_sound(self, name: str) -> int:
        if not self.speaker:
            return abi_pb2.ERROR_UNSUPPORTED
        self.sounds.append(name)
        return 0

    def log(self, level: int, line: str) -> None:
        self.logs.append((level, line))

    def monotonic_ns(self) -> int:
        return self.clock_ns

    def realtime_ns(self) -> int:
        return self._realtime_base + self.clock_ns

    def _rec_path(self, path: str) -> Path:
        p = (self.recordings_dir / path).resolve()
        if p != self.recordings_dir.resolve() and self.recordings_dir.resolve() not in p.parents:
            raise PermissionError(path)
        return p

    def list_recordings(self, d: str):
        try:
            entries = sorted(os.scandir(self._rec_path(d)), key=lambda e: e.name)
        except OSError as e:
            return e.errno or errno.EIO, []
        out = []
        for e in entries:
            st = e.stat(follow_symlinks=False)
            out.append((e.name, e.is_dir(follow_symlinks=False), st.st_size, st.st_mtime_ns))
        return 0, out

    def stat_recording(self, path: str):
        try:
            st = os.stat(self._rec_path(path), follow_symlinks=False)
        except OSError as e:
            return e.errno or errno.EIO, None
        return 0, (stat.S_ISDIR(st.st_mode), st.st_size, st.st_mtime_ns)

    def open_recording(self, path: str):
        try:
            fd = os.open(self._rec_path(path), os.O_RDONLY | os.O_CLOEXEC)
        except OSError as e:
            return e.errno or errno.EIO, -1
        self._open_recordings.add(fd)
        return 0, fd

    def close_recording(self, fd: int) -> None:
        self._open_recordings.discard(fd)
        os.close(fd)

    def remove_session(self, session: str) -> int:
        try:
            shutil.rmtree(self._rec_path(session))
        except FileNotFoundError:
            return errno.ENOENT
        self.removed_sessions.append(session)
        return 0
