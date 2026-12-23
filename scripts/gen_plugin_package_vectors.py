#!/usr/bin/env python3
"""Generate tests/golden/plugin_package_vectors.txt — the plugin package rules.

What a device answers at COMMIT for each package (docs/plugin/package.md),
pinned for everyone who decides it: the rules' one implementation
(cpp/src/plugin/package, which the firmware and the SDK both run), and every
client that checks a package before sending it (the companion app's
PluginPackage.limitProblems). Each replays this file, so none can drift.

The verdicts below are written by hand: they are the specification, not the
output of the code under test.

  limits            the encoded PluginLimits every case is checked against
  <case>.package    the .vplugin bytes
  <case>.verdict    "ok", or the error code a device refuses it with
  <case>.message    the device's error message (every sentence of that code,
                    joined by "; "); empty for "ok"
  <case>.kinds      the abi_unsupported and exceeds_limits problems the package
                    has, whatever its verdict, as comma-separated kinds: abi,
                    features, package, memory, storage, outputs, sounds,
                    settings. A client that checks limits finds exactly these.

Every value is hex (the golden grammar); each case has a readable comment.
"""
from __future__ import annotations

import pathlib
import struct
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "python"))

from google.protobuf import descriptor_pb2

from visio_schema.plugin.host import ABI_UNSUPPORTED, EXCEEDS_LIMITS, INVALID_PACKAGE
from visio_schema.plugin.package import pack
from visio_schema.v1.control import plugin_pb2
from visio_schema.v1.plugin import manifest_pb2

OUT = (pathlib.Path(__file__).resolve().parents[1] / "tests" / "golden"
       / "plugin_package_vectors.txt")

LIMITS = plugin_pb2.PluginLimits(
    abi_versions=[0], features=["http"], max_package_bytes=4096, max_memory_kb=1024,
    max_storage_kb=2048, cpu_budget_percent=10, cpu_window_ms=10000, max_http_in_flight=2,
    max_config_bytes=64, max_output_topics=2, max_sound_bytes=200)

MODULE = b"\0asm\x01\0\0\0"
CJK = "插件名称测试一二三四五六七八九十甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉戌亥"
EMOJI = "\U0001F600"
INVALID = INVALID_PACKAGE
ABI = ABI_UNSUPPORTED
LIMIT = EXCEEDS_LIMITS
SCHEMA_NOTE = "is not a visio-schema or foxglove type, nor one of the plugin's protos"


def cjk(n: int) -> str:
    return (CJK * (n // len(CJK) + 1))[:n]


def wav(samples: int, channels: int = 1, rate: int = 16000) -> bytes:
    data = b"\0\0" * samples * channels
    fmt = struct.pack("<HHIIHH", 1, channels, rate, rate * channels * 2, channels * 2, 16)
    return (b"RIFF" + struct.pack("<I", 4 + 8 + len(fmt) + 8 + len(data)) + b"WAVE"
            + b"fmt " + struct.pack("<I", len(fmt)) + fmt
            + b"data" + struct.pack("<I", len(data)) + data)


def manifest(**fields) -> manifest_pb2.PluginManifest:
    m = manifest_pb2.PluginManifest(id="com.example.golden", name="Golden", version="1.0.0",
                                    abi_version=0)
    m.resources.memory_kb = 256
    m.resources.storage_kb = 64
    for key, value in fields.items():
        if key in ("memory_kb", "storage_kb"):
            setattr(m.resources, key, value)
        elif isinstance(value, list):
            getattr(m, key).extend(value)
        else:
            setattr(m, key, value)
    return m


def package(m: manifest_pb2.PluginManifest | None = None, *, module: bytes = MODULE,
            sounds: dict[str, bytes] | None = None, descriptors: bytes = b"") -> bytes:
    return pack(m if m is not None else manifest(), module, sounds or {}, descriptors)


def wrong_format(fmt: int) -> bytes:
    pkg = manifest_pb2.PluginPackage.FromString(package())
    pkg.format = fmt
    return pkg.SerializeToString(deterministic=True)


def out(topic: str, schema: str = "foxglove.Log") -> manifest_pb2.PluginManifest.Output:
    return manifest_pb2.PluginManifest.Output(topic=topic, schema_name=schema)


def setting(key: str, **fields) -> manifest_pb2.PluginManifest.Setting:
    return manifest_pb2.PluginManifest.Setting(key=key, label=fields.pop("label", key), **fields)


def own_descriptors() -> bytes:
    fds = descriptor_pb2.FileDescriptorSet()
    f = fds.file.add(name="tick.proto", package="com.example.golden", syntax="proto3")
    f.message_type.add(name="Tick")
    return fds.SerializeToString(deterministic=True)


def garbled_descriptors() -> bytes:
    """A set that defines the output's type, then bytes that are no field: the
    whole set is refused, not read as far as it goes."""
    return own_descriptors() + b"\xff\xff\xff\xff"


def padded_package() -> bytes:
    return package(module=MODULE + b"\0" * 4200)


# (name, package bytes, verdict, message, kinds)
CASES: list[tuple[str, bytes, str, str, str]] = [
    ("minimal", package(), "ok", "", ""),
    # Lengths are characters (code points), not bytes: the drift this file
    # was written for. A 22-character Chinese name is 66 bytes.
    ("cjk_name_22", package(manifest(name=cjk(22))), "ok", "", ""),
    ("cjk_name_64", package(manifest(name=cjk(64))), "ok", "", ""),
    ("cjk_name_65", package(manifest(name=cjk(65))), INVALID, "name: 1 to 64 characters", ""),
    ("emoji_author_64", package(manifest(author=EMOJI * 64)), "ok", "", ""),
    ("emoji_author_65", package(manifest(author=EMOJI * 65)), INVALID,
     "author: at most 64 characters", ""),
    ("cjk_description_512", package(manifest(description=cjk(512))), "ok", "", ""),
    ("cjk_description_513", package(manifest(description=cjk(513))), INVALID,
     "description: at most 512 characters", ""),
    ("cjk_setting_label_64", package(manifest(settings=[setting("mode", label=cjk(64))])),
     "ok", "", ""),
    ("cjk_setting_label_65", package(manifest(settings=[setting("mode", label=cjk(65))])),
     INVALID, "setting 'mode': label at most 64 characters", ""),
    ("cjk_setting_description_256",
     package(manifest(settings=[setting("mode", description=cjk(256))])), "ok", "", ""),
    ("cjk_setting_description_257",
     package(manifest(settings=[setting("mode", description=cjk(257))])), INVALID,
     "setting 'mode': description at most 256 characters", ""),
    # The manifest's rules.
    ("name_empty", package(manifest(name="")), INVALID, "name: 1 to 64 characters", ""),
    ("bad_id", package(manifest(id="Com.Example")), INVALID,
     "id 'Com.Example': reverse-DNS, lowercase, at most 64 characters (e.g. com.example.motion)",
     ""),
    ("one_label_id", package(manifest(id="golden")), INVALID,
     "id 'golden': reverse-DNS, lowercase, at most 64 characters (e.g. com.example.motion)", ""),
    ("bad_version", package(manifest(version="1.0")), INVALID,
     "version '1.0': a semantic version, e.g. 1.0.0", ""),
    ("prerelease_version", package(manifest(version="1.0.0-rc.1+build.5")), "ok", "", ""),
    ("no_memory", package(manifest(memory_kb=0)), INVALID,
     "resources.memory_kb: say how much memory the plugin may grow to", ""),
    ("empty_subscription",
     package(manifest(subscribe=[manifest_pb2.PluginManifest.Subscription(topic="")])),
     INVALID, "subscribe: an empty topic", ""),
    ("wildcard_output", package(manifest(outputs=[out("rate/*")])), "ok", "", ""),
    ("bad_output_topic", package(manifest(outputs=[out("Rate/x")])), INVALID,
     "output 'Rate/x': segments of [a-z0-9_] or '*', at most 64 characters", ""),
    ("output_no_schema", package(manifest(outputs=[out("tick", "")])), INVALID,
     "output 'tick': no schema_name", ""),
    ("output_twice", package(manifest(outputs=[out("tick"), out("tick")])), INVALID,
     "output 'tick': listed twice", ""),
    ("unknown_schema", package(manifest(outputs=[out("tick", "com.example.Nowhere")])), INVALID,
     f"output 'tick': schema 'com.example.Nowhere' {SCHEMA_NOTE}", ""),
    ("visio_schema_output",
     package(manifest(outputs=[out("button", "visio_schema.v1.sensor.ButtonEvent")])),
     "ok", "", ""),
    ("own_schema", package(manifest(outputs=[out("tick", "com.example.golden.Tick")]),
                           descriptors=own_descriptors()), "ok", "", ""),
    ("garbled_descriptors",
     package(manifest(outputs=[out("tick", "com.example.golden.Tick")]),
             descriptors=garbled_descriptors()), INVALID, "descriptors cannot be decoded", ""),
    ("bad_setting_key", package(manifest(settings=[setting("Bad-Key")])), INVALID,
     "setting 'Bad-Key': [a-z0-9_], at most 32 characters", ""),
    ("setting_twice", package(manifest(settings=[setting("mode"), setting("mode")])), INVALID,
     "setting 'mode': listed twice", ""),
    ("several_invalid", package(manifest(name="", version="x")), INVALID,
     "name: 1 to 64 characters; version 'x': a semantic version, e.g. 1.0.0", ""),
    # Sounds.
    ("sound", package(sounds={"beep": wav(20)}), "ok", "", ""),
    ("bad_sound_name", package(sounds={"Beep": wav(20)}), INVALID,
     "sound 'Beep': [a-z0-9_], at most 32 characters", ""),
    ("stereo_sound", package(sounds={"beep": wav(10, channels=2)}), INVALID,
     ("sound 'beep': format 1, 2 channel(s), 16000 Hz, 16-bit; "
      "it must be PCM, mono, 16000 Hz, 16-bit"), ""),
    ("sound_not_wav", package(sounds={"beep": b"not a wav at all"}), INVALID,
     "sound 'beep': not a RIFF/WAVE file", ""),
    # The package itself.
    ("wrong_format", wrong_format(2), INVALID, "package format 2; this reads 1", ""),
    ("no_module", package(module=b""), INVALID, "no manifest or no module", ""),
    ("not_a_package", b"\xff\xff\xff\xff\xff\xff", INVALID, "not a plugin package", ""),
    ("truncated", package()[:-1], INVALID, "truncated", ""),
    # The device: its ABI and features (abi_unsupported).
    ("abi_unknown", package(manifest(abi_version=7)), ABI, "ABI 7 is not one it runs (0)",
     "abi"),
    ("missing_feature", package(manifest(required_features=["teleport"])), ABI,
     "required features it lacks: teleport", "features"),
    ("feature_present", package(manifest(required_features=["http"])), "ok", "", ""),
    ("abi_and_feature", package(manifest(abi_version=7, required_features=["teleport"])), ABI,
     "ABI 7 is not one it runs (0); required features it lacks: teleport", "abi,features"),
    # Its limits (exceeds_limits).
    ("too_much_memory", package(manifest(memory_kb=2048)), LIMIT,
     "resources.memory_kb 2048 KiB is over its 1024 KiB", "memory"),
    ("too_much_storage", package(manifest(storage_kb=4096)), LIMIT,
     "resources.storage_kb 4096 KiB is over its 2048 KiB", "storage"),
    ("too_many_outputs", package(manifest(outputs=[out("a"), out("b"), out("c")])), LIMIT,
     "outputs 3 is over its 2", "outputs"),
    ("sounds_over", package(sounds={"beep": wav(100)}), LIMIT,
     "sounds 244 bytes is over its 200 bytes", "sounds"),
    ("settings_over", package(manifest(settings=[setting("token", default_value="x" * 60)])),
     LIMIT, "settings 65 bytes is over its 64 bytes", "settings"),
    # Settings are counted in bytes (PluginSettings values are bytes on the
    # wire): 21 Chinese characters are 63.
    ("cjk_settings_64_bytes",
     package(manifest(settings=[setting("k", default_value=cjk(21))])), "ok", "", ""),
    ("cjk_settings_67_bytes",
     package(manifest(settings=[setting("k", default_value=cjk(22))])), LIMIT,
     "settings 67 bytes is over its 64 bytes", "settings"),
    ("memory_and_storage_over", package(manifest(memory_kb=2048, storage_kb=4096)), LIMIT,
     ("resources.memory_kb 2048 KiB is over its 1024 KiB; "
      "resources.storage_kb 4096 KiB is over its 2048 KiB"), "memory,storage"),
    # The size alone refuses a package, before it is read.
    ("package_over", padded_package(), LIMIT,
     f"package {len(padded_package())} bytes is over its 4096 bytes", "package"),
    # One code per answer, weighed in this order.
    ("invalid_before_limits", package(manifest(version="x", memory_kb=2048)), INVALID,
     "version 'x': a semantic version, e.g. 1.0.0", "memory"),
    ("abi_before_limits", package(manifest(abi_version=7, memory_kb=2048)), ABI,
     "ABI 7 is not one it runs (0)", "abi,memory"),
]


def render() -> str:
    lines = [
        "# plugin_package_vectors.txt — what a device answers at COMMIT, per package.",
        "#",
        "# Generated by scripts/gen_plugin_package_vectors.py; see its docstring for the",
        "# grammar. Replayed by the package rules (cpp/tests/plugin/test_package.cc),",
        "# the SDK (python/tests/plugin/test_plugin_package_vectors.py), the firmware",
        "# (visio-embedded tests/unit/plugin/test_package.cpp) and the companion app",
        "# (tests/unit/types/plugin-vectors.test.ts).",
        "",
        "limits=" + LIMITS.SerializeToString(deterministic=True).hex(),
    ]
    for name, data, verdict, message, kinds in CASES:
        note = verdict + (f" [{kinds}]" if kinds else "") + (f": {message}" if message else "")
        lines += ["", f"# {name}: {note}",
                  f"{name}.package={data.hex()}",
                  f"{name}.verdict={verdict.encode().hex()}",
                  f"{name}.message={message.encode().hex()}",
                  f"{name}.kinds={kinds.encode().hex()}"]
    return "\n".join(lines) + "\n"


def main() -> int:
    OUT.write_text(render(), encoding="utf-8")
    print(f"wrote {OUT} ({len(CASES)} cases)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
