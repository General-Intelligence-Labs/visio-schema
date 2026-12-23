"""Install and manage a device's plugin over the bus (docs/protocol/plugins.md).

:class:`PluginClient` is the protocol: BEGIN / WRITE / COMMIT, the actions,
CONFIGURE and DESCRIBE, as ``Command.plugin``. It owns no connection — it
takes a ``request(Command) -> CommandResult`` — so the same client drives a
serial port, a TCP link or a test double. :class:`DeviceLink` is the plain one
the ``visio-plugin`` command uses: an endpoint plus a ``ChannelRegistry``,
matching each ``CommandResult`` (on ``/<device>/command_result``) to its
command by ``command_id``.
"""
from __future__ import annotations

import hashlib
import itertools
import os
import queue
import socket
import threading
from collections.abc import Callable, Iterator

from google.protobuf.message import DecodeError

from visio_schema.plugin.runner import topic_matches
from visio_schema.routing import ChannelRegistry
from visio_schema.transport import Endpoint, FramedFdEndpoint, serial_endpoint
from visio_schema.v1.control import command_pb2, command_result_pb2, plugin_pb2
from visio_schema.v1.service.device_info.device_info_pb2 import DeviceInfo
from visio_schema.wire.control import DEVICE_INFO, command_message
from visio_schema.wire.nanopb_bounds import NANOPB_MAX_COUNT, NANOPB_MAX_SIZE

__all__ = ["DEFAULT_TCP_PORT", "DeviceLink", "PluginClient", "PluginCommandError", "open_link"]

# The bus port a device listens on (display.discovery.DEFAULT_BUS_PORT; not
# imported, as visio_schema.display pulls in the viewer).
DEFAULT_TCP_PORT = 50001
_RESULT_SCHEMA = "visio_schema.v1.control.CommandResult"
# The device's decode buffers (proto/nanopb.options): a larger chunk or more
# settings per CONFIGURE fails pb_decode and the whole command is dropped.
_MAX_CHUNK = NANOPB_MAX_SIZE["visio_schema.v1.control.PluginCommand.data"]
_MAX_SETTINGS = NANOPB_MAX_COUNT["visio_schema.v1.control.PluginSettings.entries"]

Action = plugin_pb2.PluginCommand


class PluginCommandError(RuntimeError):
    def __init__(self, result: command_result_pb2.CommandResult) -> None:
        super().__init__(f"{result.error_code}: {result.error_message}".rstrip(": "))
        self.error_code = result.error_code
        self.result = result


class PluginClient:
    def __init__(self, request: Callable[[command_pb2.Command], command_result_pb2.CommandResult],
                 target_device: str = "") -> None:
        self._request = request
        self._target = target_device

    def _send(self, pc: plugin_pb2.PluginCommand) -> command_result_pb2.CommandResult:
        cmd = command_pb2.Command(target_device=self._target)
        cmd.plugin.CopyFrom(pc)
        result = self._request(cmd)
        if not result.ok:
            raise PluginCommandError(result)
        return result

    def state(self) -> plugin_pb2.PluginState:
        cmd = command_pb2.Command(target_device=self._target, get_state=command_pb2.GetState())
        result = self._request(cmd)
        if not result.ok:
            raise PluginCommandError(result)
        if not result.state.HasField("plugin"):
            raise PluginCommandError(command_result_pb2.CommandResult(
                error_code="unsupported", error_message="the device has no plugin support"))
        return result.state.plugin

    def install(self, package: bytes, progress: Callable[[int, int], None] | None = None
                ) -> command_result_pb2.CommandResult:
        """BEGIN, WRITE the package in order, COMMIT. Any failure ends the
        install; the next one's BEGIN discards what was staged."""
        chunk = min(self.state().max_chunk_bytes, _MAX_CHUNK)
        if chunk == 0:
            raise PluginCommandError(command_result_pb2.CommandResult(
                error_code="unsupported", error_message="the device reports no max_chunk_bytes"))
        self._send(Action(action=Action.ACTION_BEGIN, total_bytes=len(package),
                          sha256=hashlib.sha256(package).digest()))
        for offset in range(0, len(package), chunk):
            data = package[offset:offset + chunk]
            self._send(Action(action=Action.ACTION_WRITE, offset=offset, data=data))
            if progress is not None:
                progress(offset + len(data), len(package))
        return self._send(Action(action=Action.ACTION_COMMIT))

    def remove(self) -> command_result_pb2.CommandResult:
        return self._send(Action(action=Action.ACTION_REMOVE))

    def enable(self) -> command_result_pb2.CommandResult:
        return self._send(Action(action=Action.ACTION_ENABLE))

    def disable(self) -> command_result_pb2.CommandResult:
        return self._send(Action(action=Action.ACTION_DISABLE))

    def cancel(self) -> command_result_pb2.CommandResult:
        return self._send(Action(action=Action.ACTION_CANCEL))

    def configure(self, settings: dict[str, str]) -> command_result_pb2.CommandResult:
        items = list(settings.items())
        result = None
        for i in range(0, len(items), _MAX_SETTINGS):
            pc = Action(action=Action.ACTION_CONFIGURE)
            for key, value in items[i:i + _MAX_SETTINGS]:
                pc.settings.entries.add(key=key, value=value)
            result = self._send(pc)
        return result

    def describe(self) -> plugin_pb2.PluginDescription:
        return self._send(Action(action=Action.ACTION_DESCRIBE)).plugin_description


class DeviceLink:
    """One endpoint to one device, or to a rig's head and the limbs behind
    it: commands out, results and topics in."""

    def __init__(self, endpoint: Endpoint, timeout_s: float = 10.0) -> None:
        self._ep = endpoint
        self._timeout = timeout_s
        self._registry = ChannelRegistry()
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._announced = threading.Condition(self._lock)
        self._devices: list[str] = []  # by their first announce
        self._pending: dict[int, queue.Queue] = {}
        self._watchers: list[tuple[str, queue.Queue]] = []
        self._closed = threading.Event()
        endpoint.start(self._inbound, lambda *_: self._closed.set())

    def _inbound(self, msg, _ep) -> None:
        message, channel = self._registry.accept(msg)
        if msg.stream_id == DEVICE_INFO:
            self._note_device(msg.payload)
        if channel is None:
            return
        if channel.schema_name == _RESULT_SCHEMA:
            result = command_result_pb2.CommandResult.FromString(message.payload)
            with self._lock:
                waiter = self._pending.pop(result.command_id, None)
            if waiter is not None:
                waiter.put(result)
        with self._lock:
            watchers = list(self._watchers)
        for pattern, q in watchers:
            if topic_matches(pattern, channel.topic):
                q.put((message, channel))

    def _note_device(self, payload: bytes) -> None:
        try:
            name = DeviceInfo.FromString(payload).device_name
        except DecodeError:  # the registry has already logged a malformed announce
            return
        with self._announced:
            if name not in self._devices:
                self._devices.append(name)
                self._announced.notify_all()

    def device(self, index: int) -> str:
        """The ``index``-th device to announce itself on this link, waiting for
        it up to the link's timeout. On a rig's head the head and each limb
        announce; on a serial port in no particular order."""
        with self._announced:
            if not self._announced.wait_for(lambda: len(self._devices) > index, self._timeout):
                raise TimeoutError(f"{index} device(s) announced in {self._timeout} s, "
                                   f"no more: {', '.join(self._devices) or 'none'}")
            return self._devices[index]

    def request(self, cmd: command_pb2.Command) -> command_result_pb2.CommandResult:
        """Send ``cmd`` once the device it names (any device, when it names
        none) has announced itself: its answer comes on a channel that
        announce maps, and an answer on an unmapped channel is dropped."""
        target = cmd.target_device
        with self._announced:
            known = self._announced.wait_for(
                lambda: target in self._devices if target else bool(self._devices),
                self._timeout)
        if not known:
            who = f"{target} did not announce itself" if target else "no device announced itself"
            seen = ", ".join(self._devices) or "none"
            raise TimeoutError(f"{who} within {self._timeout} s (seen: {seen})")
        cmd.command_id = next(self._ids)
        waiter: queue.Queue = queue.Queue(maxsize=1)
        with self._lock:
            self._pending[cmd.command_id] = waiter
        self._ep.send(command_message(cmd))
        try:
            return waiter.get(timeout=self._timeout)
        except queue.Empty:
            with self._lock:
                self._pending.pop(cmd.command_id, None)
            raise TimeoutError(f"no answer to {cmd.WhichOneof('body')} "
                               f"in {self._timeout} s") from None

    def follow(self, pattern: str) -> Iterator:
        """(message, channel) for every topic matching ``pattern`` ('*' one
        segment, '**' any number), until the link closes."""
        q: queue.Queue = queue.Queue()
        with self._lock:
            self._watchers.append((pattern, q))
        while not self._closed.is_set():
            try:
                yield q.get(timeout=0.5)
            except queue.Empty:
                continue

    def close(self) -> None:
        self._ep.stop()


def open_link(serial: str | None = None, tcp: str | None = None) -> DeviceLink:
    """A link over a serial port, or TCP ``host[:port]``."""
    if serial:
        # The serial reader retries a port it cannot open, silently: a port
        # this user may not open would read as a device that never answers.
        os.close(os.open(serial, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK))
        return DeviceLink(serial_endpoint(serial))
    if tcp:
        host, _, port = tcp.partition(":")
        sock = socket.create_connection((host, int(port or DEFAULT_TCP_PORT)), timeout=5)
        sock.settimeout(None)
        return DeviceLink(FramedFdEndpoint(sock.detach()))
    raise ValueError("give a serial port or a TCP address")
