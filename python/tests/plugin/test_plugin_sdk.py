"""The plugin SDK without a toolchain: the C header against the ABI proto, the
manifest, the module checks, packages, profiles and the device client."""
from __future__ import annotations

import io
import itertools
import os
import re
import threading
import wave

import pytest
from google.protobuf import descriptor_pb2

from visio_schema.plugin import build, cli, toolchain, wasm
from visio_schema.plugin import host as hostlib
from visio_schema.plugin.device import DeviceLink, PluginClient, PluginCommandError, open_link
from visio_schema.plugin.manifest import ManifestError, load_project
from visio_schema.plugin.package import limit_problems, pack, package_problems, unpack
from visio_schema.plugin.profiles import load_profiles
from visio_schema.plugin.runner import core_limits, topic_matches
from visio_schema.v1.control import command_pb2, command_result_pb2, plugin_pb2
from visio_schema.v1.plugin import abi_pb2, manifest_pb2
from visio_schema.v1.service.device_info.device_info_pb2 import Channel, DeviceInfo
from visio_schema.wire.message import Message
from visio_schema.wire.schema import message_class

HEADER = build.sdk_paths().include / "visio_plugin.h"


# ---- the C header is the proto's numbers -------------------------------------------

def _header_enum(prefix: str) -> dict[str, int]:
    text = HEADER.read_text()
    return {m[1]: int(m[2]) for m in re.finditer(rf"\b{prefix}(\w+)\s*=\s*(-?\d+)", text)}


@pytest.mark.parametrize("prefix, enum, proto_prefix", [
    ("VISIO_EVENT_", abi_pb2.EventKind, "EVENT_"),
    ("VISIO_E_", abi_pb2.ErrorCode, "ERROR_"),
    ("VISIO_DIGEST_", abi_pb2.DigestAlgorithm, "DIGEST_"),
])
def test_header_enums_match_the_abi_proto(prefix, enum, proto_prefix) -> None:
    proto = {name.removeprefix(proto_prefix): value for name, value in enum.items()
             if value != 0}
    assert _header_enum(prefix) == proto


def test_header_log_levels_are_foxglove_levels() -> None:
    levels = {n: v for n, v in message_class("foxglove.Log").Level.items() if v}
    assert _header_enum("VISIO_LOG_") == levels


@pytest.mark.usefixtures("host_lib")
def test_header_abi_version_is_one_every_profile_runs() -> None:
    (version,) = re.findall(r"#define VISIO_ABI_VERSION (\d+)", HEADER.read_text())
    for profile in load_profiles():
        assert int(version) in profile.limits.abi_versions, profile.name


# ---- plugin.toml -------------------------------------------------------------------

_TOML = """\
id = "com.example.motion"
name = "Motion"
version = "1.2.3"
network = true

[resources]
memory_kb = 512
storage_kb = 128

[[subscribe]]
topic = "**/imu/*/quat"
max_rate_hz = 50

[[outputs]]
topic = "motion"
schema_name = "foxglove.Log"

[[settings]]
key = "threshold"
type = "number"
default = "0.3"

[sounds]
moving = "moving.wav"

[build]
sources = ["a.c", "b.c"]
defines = ["X=1"]
stack_kb = 16
profiles = ["rv1106-ego"]
"""


@pytest.mark.usefixtures("host_lib")
def test_load_project(tmp_path) -> None:
    (tmp_path / "plugin.toml").write_text(_TOML)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "b.toml").write_text("")
    (tmp_path / "tests" / "a.toml").write_text("")
    p = load_project(tmp_path)
    m = p.manifest
    assert (m.id, m.name, m.version, m.network) == ("com.example.motion", "Motion", "1.2.3", True)
    assert (m.resources.memory_kb, m.resources.storage_kb) == (512, 128)
    assert (m.subscribe[0].topic, m.subscribe[0].max_rate_hz) == ("**/imu/*/quat", 50)
    assert m.settings[0].type == manifest_pb2.PluginManifest.Setting.TYPE_NUMBER
    assert m.settings[0].default_value == "0.3"
    assert p.sounds == {"moving": tmp_path / "moving.wav"}
    assert p.build.sources == [tmp_path / "a.c", tmp_path / "b.c"]
    assert (p.build.defines, p.build.stack_kb, p.build.profiles) == (["X=1"], 16, ["rv1106-ego"])
    assert [t.name for t in p.tests] == ["a.toml", "b.toml"]
    assert p.package_name == "com.example.motion-1.2.3.vplugin"


@pytest.mark.parametrize("edit, complaint", [
    (('id = "com.example.motion"', 'id = "Motion"'), "id 'Motion'"),
    (('version = "1.2.3"', 'version = "1.2"'), "version '1.2'"),
    (('memory_kb = 512', 'memory_kb = 0'), "resources.memory_kb"),
    (('topic = "motion"', 'topic = "Motion!"'), "output 'Motion!'"),
    (('key = "threshold"', 'key = "Threshold"'), "setting 'Threshold'"),
    (('type = "number"', 'type = "float"'), "type must be one of"),
    (('moving = "moving.wav"', '"Moving" = "moving.wav"'), "sound 'Moving'"),
])
@pytest.mark.usefixtures("host_lib")
def test_manifest_rules(tmp_path, edit, complaint) -> None:
    (tmp_path / "plugin.toml").write_text(_TOML.replace(*edit))
    with pytest.raises(ManifestError, match=re.escape(complaint)):
        load_project(tmp_path)


# The proto counts characters, as the device does: a 22-character Chinese name
# is 66 bytes, and the device once refused at COMMIT what this had built.
@pytest.mark.usefixtures("host_lib")
def test_lengths_are_characters(tmp_path) -> None:
    def named(n: int) -> None:
        (tmp_path / "plugin.toml").write_text(
            _TOML.replace('name = "Motion"', f'name = "{"插" * n}"'))

    named(64)
    assert load_project(tmp_path).manifest.name == "插" * 64
    named(65)
    with pytest.raises(ManifestError, match="name: 1 to 64 characters"):
        load_project(tmp_path)


def test_missing_plugin_toml(tmp_path) -> None:
    with pytest.raises(ManifestError, match=r"no plugin\.toml"):
        load_project(tmp_path)


# ---- the module checks, on a hand-assembled module ------------------------------------

def _leb(n: int) -> bytes:
    out = bytearray()
    while True:
        b, n = n & 0x7F, n >> 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _vec(items: list[bytes]) -> bytes:
    return _leb(len(items)) + b"".join(items)


def _name(s: str) -> bytes:
    return _leb(len(s)) + s.encode()


def _section(sid: int, body: bytes) -> bytes:
    return bytes([sid]) + _leb(len(body)) + body


def _module(imports=(("visio", "log"), ("env", "evil")), exports=("visio_init",),
            pages=(2, 4)) -> bytes:
    """Imports of type () -> i32, one function returning 0, exported under
    each name in ``exports``, and a memory of ``pages`` (min, max)."""
    body = b"\x00\x41\x00\x0b"  # no locals; i32.const 0; end
    return (b"\0asm\x01\0\0\0"
            + _section(1, _vec([b"\x60\x00\x01\x7f"]))
            + _section(2, _vec([_name(m) + _name(n) + b"\x00\x00" for m, n in imports]))
            + _section(3, _vec([b"\x00"]))
            + _section(5, _vec([b"\x01" + _leb(pages[0]) + _leb(pages[1])]))
            + _section(7, _vec([_name(e) + b"\x00" + _leb(len(imports)) for e in exports]
                               + [_name("memory") + b"\x02\x00"]))
            + _section(10, _vec([_leb(len(body)) + body])))


def test_wasm_parse() -> None:
    info = wasm.parse(_module())
    assert info.imports == [("visio", "log", "func"), ("env", "evil", "func")]
    assert info.exports == {"visio_init": "func", "memory": "memory"}
    assert (info.memory_min, info.memory_max) == (2, 4)
    with pytest.raises(wasm.WasmError):
        wasm.parse(b"\0asm\x02\0\0\0")


def test_module_problems() -> None:
    allowed = {"visio.log"}.__contains__
    p = build.module_problems(_module(exports=("visio_init", "_start")), 64, allowed)
    assert p == [
        "imports the runtime does not provide: env.evil",
        "does not export the function visio_abi_version",
        "does not export the function visio_event",
        "a command module (exports _start): build with -mexec-model=reactor",
        "starts with 128 KiB of memory, over resources.memory_kb 64",
    ]
    ok = _module(imports=[("visio", "log")],
                 exports=("visio_abi_version", "visio_init", "visio_event"))
    assert build.module_problems(ok, 128, allowed) == []
    assert build.module_problems(b"junk", 128, allowed)


def test_bindings_follow_includes(tmp_path) -> None:
    gen = tmp_path / "gen"
    (gen / "a").mkdir(parents=True)
    for stem, include in (("a/x", '#include "a/y.pb.h"'), ("a/y", ""), ("a/z", "")):
        (gen / f"{stem}.pb.h").write_text(include)
        (gen / f"{stem}.pb.c").write_text("")
    src = tmp_path / "main.c"
    src.write_text('#include "a/x.pb.h"\n#include <stdio.h>\n#include "visio_plugin.h"\n')
    assert sorted(p.name for p in build._bindings_for([src], [gen])) == ["x.pb.c", "y.pb.c"]


# ---- packages ------------------------------------------------------------------------

def _wav(rate=16000, channels=1, width=2) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(b"\0" * 64 * channels * width)
    return buf.getvalue()


def _manifest(**resources) -> manifest_pb2.PluginManifest:
    m = manifest_pb2.PluginManifest(id="com.example.p", name="p", version="1.0.0")
    m.resources.memory_kb = resources.get("memory_kb", 256)
    m.resources.storage_kb = resources.get("storage_kb", 64)
    return m


def test_pack_round_trip_is_deterministic() -> None:
    m = _manifest()
    a = pack(m, b"\0asm", {"b": b"2", "a": b"1"})
    assert a == pack(m, b"\0asm", {"a": b"1", "b": b"2"})
    pkg = unpack(a)
    assert pkg.manifest == m and pkg.module == b"\0asm"
    assert [s.name for s in pkg.sounds] == ["a", "b"]
    bad = manifest_pb2.PluginPackage(format=99).SerializeToString()
    with pytest.raises(ValueError, match="format 99"):
        unpack(bad)


def _sound_problems(name: str, wav: bytes) -> list[str]:
    return package_problems(pack(_manifest(), b"m", {name: wav}))


@pytest.mark.usefixtures("host_lib")
def test_sound_problems() -> None:
    assert _sound_problems("ok", _wav()) == []
    assert "48000 Hz" in _sound_problems("hi", _wav(rate=48000))[0]
    assert "2 channel" in _sound_problems("st", _wav(channels=2))[0]
    assert _sound_problems("x", b"not a wav") == ["sound 'x': not a RIFF/WAVE file"]
    # What the device's parser refuses, the SDK refuses too.
    good = _wav()
    data_at = good.index(b"data")
    fmt_at = good.index(b"fmt ")
    fmt_chunk = good[fmt_at:data_at]
    no_data = good[:data_at] + b"LIST" + (len(good) - data_at - 8).to_bytes(4, "little") + \
        good[data_at + 8:]
    data_first = good[:fmt_at] + good[data_at:] + fmt_chunk
    cut = good[:-2]
    for wav, why in ((no_data, "no data chunk"), (data_first, "data chunk before fmt"),
                     (cut, "truncated chunk")):
        assert _sound_problems("x", wav) == [f"sound 'x': {why}"], why


@pytest.mark.usefixtures("host_lib")
def test_schema_problems() -> None:
    m = _manifest()
    m.outputs.add(topic="a", schema_name="foxglove.Log")
    m.outputs.add(topic="b", schema_name="com.example.MotionEvent")
    (p,) = package_problems(pack(m, b"m", {}))
    assert "com.example.MotionEvent" in p
    fds = descriptor_pb2.FileDescriptorSet()
    f = fds.file.add(name="motion.proto", package="com.example")
    f.message_type.add(name="MotionEvent")
    assert package_problems(pack(m, b"m", {}, fds.SerializeToString())) == []


@pytest.mark.usefixtures("host_lib")
def test_limit_problems() -> None:
    lim = plugin_pb2.PluginLimits(abi_versions=[0], max_package_bytes=10_000,
                                  max_memory_kb=256, max_storage_kb=64, max_output_topics=1,
                                  max_sound_bytes=10, max_config_bytes=100)
    assert limit_problems(pack(_manifest(), b"m", {}), lim) == []
    m = _manifest(memory_kb=512)
    m.abi_version = 3
    m.required_features.append("lidar")
    m.outputs.add(topic="a", schema_name="foxglove.Log")
    m.outputs.add(topic="b", schema_name="foxglove.Log")
    p = limit_problems(pack(m, b"m" * 20_000, {"s": b"x" * 11}), lim)
    assert [x.split(" ")[0] for x in p] == ["ABI", "required", "package", "resources.memory_kb",
                                            "outputs", "sounds"]


# ---- profiles -------------------------------------------------------------------------

@pytest.mark.usefixtures("host_lib")
def test_profiles() -> None:
    profiles = {p.name: p for p in load_profiles()}
    assert set(profiles) == {"rv1106-ego", "rv1126b-head"}
    for p in profiles.values():
        assert set(p.runtime) <= set(hostlib.LIMIT_FIELDS), p.name
        # The host core runs with exactly these; none falls back to a default.
        assert sorted(core_limits(p)) == sorted(hostlib.LIMIT_FIELDS), p.name
        assert p.limits.max_memory_kb and p.limits.cpu_window_ms and p.instructions_per_ms
    # A rig head is never smaller than a standalone ego.
    small, big = profiles["rv1106-ego"].limits, profiles["rv1126b-head"].limits
    for field in ("max_memory_kb", "max_storage_kb", "cpu_budget_percent"):
        assert getattr(big, field) >= getattr(small, field), field
    assert [p.name for p in load_profiles(["rv1126b-head"])] == ["rv1126b-head"]
    with pytest.raises(ValueError, match="unknown limit profile"):
        load_profiles(["nope"])


# ---- the emulated device's helpers --------------------------------------------------------

@pytest.mark.parametrize("pattern, topic, hit", [
    ("**/button", "/head/button", True),
    ("**/button", "/head/gripper_l/button", True),
    ("*/button", "/head/gripper_l/button", False),
    ("**/imu/*/quat", "/head/imu/0/quat", True),
    ("**/imu/*/quat", "/head/imu/0/raw", False),
    ("/head/**", "/head", True),
])
def test_topic_matches(pattern, topic, hit) -> None:
    assert topic_matches(pattern, topic) is hit


@pytest.mark.usefixtures("host_lib")
@pytest.mark.parametrize("algorithm, check", [
    (abi_pb2.DIGEST_CRC32, "cbf43926"),
    (abi_pb2.DIGEST_CRC32C, "e3069283"),
    (abi_pb2.DIGEST_CRC64_ECMA, "995dc9bbdf1939fa"),
    (abi_pb2.DIGEST_MD5, "25f9e794323b453885f5181f1b624d0b"),
])
def test_digests_match_the_device(algorithm, check) -> None:
    """The check values the C++ digest tests use."""
    d = hostlib.Digest(algorithm)
    d.update(b"1234")
    d.update(b"56789")
    assert d.digest().hex() == check
    assert d.digest().hex() == check  # final once, read again
    with pytest.raises(ValueError, match="after digest"):
        d.update(b"0")


@pytest.mark.usefixtures("host_lib")
def test_an_unknown_digest_algorithm_is_refused() -> None:
    with pytest.raises(ValueError, match="no digest algorithm 99"):
        hostlib.Digest(99)


# ---- the device client ---------------------------------------------------------------------

class _FakeDevice:
    """Answers PluginCommands as a device does."""

    def __init__(self, max_chunk: int = 1000) -> None:
        self.staged = bytearray()
        self.sent: list[command_pb2.Command] = []
        self.max_chunk = max_chunk

    def __call__(self, cmd: command_pb2.Command) -> command_result_pb2.CommandResult:
        self.sent.append(cmd)
        r = command_result_pb2.CommandResult(ok=True)
        if cmd.WhichOneof("body") == "get_state":
            r.state.plugin.max_chunk_bytes = self.max_chunk
            r.state.plugin.staged_bytes = len(self.staged)
            return r
        pc = cmd.plugin
        if pc.action == pc.ACTION_BEGIN:
            self.staged.clear()
        elif pc.action == pc.ACTION_WRITE:
            if pc.offset != len(self.staged):
                return command_result_pb2.CommandResult(error_code="bad_offset")
            self.staged += pc.data
        elif pc.action == pc.ACTION_CONFIGURE and len(pc.settings.entries) > 8:
            return command_result_pb2.CommandResult(error_code="too_many")
        return r


def test_install_refuses_a_device_without_a_chunk_size() -> None:
    dev = _FakeDevice(max_chunk=0)
    with pytest.raises(PluginCommandError, match="no max_chunk_bytes"):
        PluginClient(dev).install(b"x" * 10)
    assert all(c.WhichOneof("body") == "get_state" for c in dev.sent)


def test_install_chunks_and_resumes() -> None:
    dev = _FakeDevice(max_chunk=1000)
    package = bytes(range(256)) * 20
    seen = []
    PluginClient(dev).install(package, lambda done, total: seen.append(done))
    assert bytes(dev.staged) == package
    assert seen[-1] == len(package)
    assert all(b - a <= 1000 for a, b in itertools.pairwise([0, *seen]))
    actions = [c.plugin.action for c in dev.sent if c.WhichOneof("body") == "plugin"]
    assert actions[0] == plugin_pb2.PluginCommand.ACTION_BEGIN
    assert actions[-1] == plugin_pb2.PluginCommand.ACTION_COMMIT


def test_configure_batches_of_eight() -> None:
    dev = _FakeDevice()
    PluginClient(dev).configure({f"k{i}": str(i) for i in range(19)})
    sizes = [len(c.plugin.settings.entries) for c in dev.sent]
    assert sizes == [8, 8, 3]


def test_errors_raise() -> None:
    def refuse(_cmd):
        return command_result_pb2.CommandResult(error_code="busy_recording",
                                                error_message="recording")
    with pytest.raises(PluginCommandError, match=r"busy_recording: recording") as e:
        PluginClient(refuse).enable()
    assert e.value.error_code == "busy_recording"

    def no_plugin(_cmd):
        return command_result_pb2.CommandResult(ok=True)
    with pytest.raises(PluginCommandError, match="no plugin support"):
        PluginClient(no_plugin).state()


class _LoopbackDevice:
    """An Endpoint whose far side announces its command_result channel and
    answers every command, out of order when asked."""

    def __init__(self, hold: int = 0) -> None:
        self.hold = hold
        self.held: list = []
        self.on_inbound = None

    def start(self, on_inbound, on_closed=None) -> None:
        self.on_inbound = on_inbound
        ch = Channel(id=40, topic="/head/command_result", encoding="protobuf",
                     schema_name="visio_schema.v1.control.CommandResult",
                     schema_encoding="protobuf")
        on_inbound(Message(stream_id=1, payload=DeviceInfo(channels=[ch]).SerializeToString()),
                   self)

    def send(self, msg: Message) -> None:
        cmd = command_pb2.Command.FromString(msg.payload)
        result = command_result_pb2.CommandResult(command_id=cmd.command_id, ok=True,
                                                  error_message=str(cmd.command_id))
        reply = Message(stream_id=40, payload=result.SerializeToString())
        if len(self.held) < self.hold:
            self.held.append(reply)
            return
        self.on_inbound(reply, self)

    def stop(self) -> None:
        pass


def test_device_link_matches_results_by_command_id() -> None:
    ep = _LoopbackDevice()
    link = DeviceLink(ep, timeout_s=1)
    r = link.request(command_pb2.Command(get_state=command_pb2.GetState()))
    assert r.ok and r.error_message == str(r.command_id)
    ep.hold = 1
    with pytest.raises(TimeoutError, match="get_state"):
        link.request(command_pb2.Command(get_state=command_pb2.GetState()))
    ep.hold = 0
    ep.on_inbound(ep.held.pop(), ep)  # a late answer to the abandoned request is dropped
    assert link.request(command_pb2.Command(get_state=command_pb2.GetState())).ok



class _Rig:
    """A head's link: a limb announces first, the head a moment later, and
    each answers on its own command_result channel. Only the head hosts plugins."""

    def __init__(self) -> None:
        self.on_inbound = None
        self.sent: list[str] = []

    @staticmethod
    def _announce(name: str, sid: int) -> Message:
        ch = Channel(id=sid, topic=f"/{name}/command_result", encoding="protobuf",
                     schema_name="visio_schema.v1.control.CommandResult",
                     schema_encoding="protobuf")
        return Message(stream_id=1, payload=DeviceInfo(device_name=name,
                                                       channels=[ch]).SerializeToString())

    def start(self, on_inbound, on_closed=None) -> None:
        self.on_inbound = on_inbound
        on_inbound(self._announce("limb", 41), self)
        threading.Timer(0.2, lambda: on_inbound(self._announce("head", 40), self)).start()

    def send(self, msg: Message) -> None:
        cmd = command_pb2.Command.FromString(msg.payload)
        self.sent.append(cmd.target_device)
        result = command_result_pb2.CommandResult(command_id=cmd.command_id, ok=True)
        if cmd.target_device == "head":
            result.state.plugin.CopyFrom(plugin_pb2.PluginState(id="com.example.p"))
        sid = 40 if cmd.target_device == "head" else 41
        self.on_inbound(Message(stream_id=sid, payload=result.SerializeToString()), self)

    def stop(self) -> None:
        pass


def test_a_request_waits_for_its_devices_announce() -> None:
    """On a serial port a device's first answer can beat its announce, and an
    answer on a channel not yet mapped is dropped: the first command failed."""
    link = DeviceLink(_Rig(), timeout_s=2)
    cmd = command_pb2.Command(target_device="head", get_state=command_pb2.GetState())
    assert link.request(cmd).state.HasField("plugin")
    with pytest.raises(TimeoutError, match="nobody did not announce itself"):
        DeviceLink(_Rig(), timeout_s=0.3).request(
            command_pb2.Command(target_device="nobody", get_state=command_pb2.GetState()))


def test_the_cli_manages_the_device_that_hosts_plugins() -> None:
    """A rig's head relays an unaddressed command to its limbs, whose
    'unsupported' could answer first; the CLI addresses the head."""
    ep = _Rig()
    assert cli._plugin_host(DeviceLink(ep, timeout_s=2)) == "head"
    assert ep.sent == ["limb", "head"]
    with pytest.raises(cli._Fail, match=r"no device on this link hosts plugins \(limb do not\)"):
        cli._plugin_host(DeviceLink(_Rig(), timeout_s=0.1))


def test_a_serial_port_that_cannot_be_opened_says_so(tmp_path) -> None:
    port = tmp_path / "ttyACM9"
    with pytest.raises(FileNotFoundError):
        open_link(serial=str(port))
    port.touch(mode=0o000)
    if os.access(port, os.R_OK):
        pytest.skip("running as a user who may open anything")
    with pytest.raises(PermissionError):
        open_link(serial=str(port))

# ---- the CLI without a toolchain -------------------------------------------------------------

@pytest.mark.usefixtures("host_lib")
def test_cli_new(tmp_path, capsys) -> None:
    root = tmp_path / "Button Counter"
    assert cli.main(["new", str(root)]) == 0
    p = load_project(root)
    assert p.manifest.id == "com.example.button-counter"
    assert [t.name for t in p.tests] == ["press.toml"]
    assert cli.main(["new", str(root)]) == 1
    assert "not empty" in capsys.readouterr().err


@pytest.mark.usefixtures("host_lib")
def test_cli_inspect(tmp_path, capsys) -> None:
    m = _manifest()
    m.network = True
    m.subscribe.add(topic="**/button", max_rate_hz=10)
    m.outputs.add(topic="motion", schema_name="foxglove.Log")
    m.settings.add(key="token", type=m.Setting.TYPE_STRING, secret=True)
    path = tmp_path / "p.vplugin"
    module = _module(imports=[("visio", "log")],
                     exports=("visio_abi_version", "visio_init", "visio_event"))
    path.write_bytes(pack(m, module, {"beep": _wav()}))
    assert cli.main(["inspect", str(path)]) == 0
    out = capsys.readouterr().out
    for text in ("p 1.0.0  (com.example.p, ABI 0)", "network: yes",
                 "reads  **/button (at most 10 Hz)",
                 "writes /<device>/plugin/motion  foxglove.Log", "setting token: string = (secret)",
                 "sound beep:", "rv1106-ego: accepted", "memory 128..256 KiB"):
        assert text in out


@pytest.mark.usefixtures("host_lib")
def test_a_wasi_sdk_path_that_is_not_one_is_an_error(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("WASI_SDK_PATH", str(tmp_path / "nowhere"))
    with pytest.raises(toolchain.ToolchainError, match="nowhere: not a wasi-sdk"):
        toolchain.find()
    root = tmp_path / "counter"
    cli.main(["new", str(root)])
    assert cli.main(["build", str(root)]) == 1
    assert "WASI_SDK_PATH=" in capsys.readouterr().err


def test_cli_reports_errors(tmp_path, capsys) -> None:
    assert cli.main(["build", str(tmp_path)]) == 1
    assert "no plugin.toml" in capsys.readouterr().err
