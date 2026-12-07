"""The ``.vplugin`` file: a serialized ``PluginPackage``.

``pack`` assembles one; ``sound_problems``, ``schema_problems`` and
``limit_problems`` are the checks a device repeats at install.
"""
from __future__ import annotations

import struct

from google.protobuf import descriptor_pb2

from visio_schema.v1.control import plugin_pb2
from visio_schema.v1.plugin import manifest_pb2
from visio_schema.wire.schema import message_class

__all__ = [
    "FORMAT",
    "config_bytes",
    "limit_problems",
    "pack",
    "schema_problems",
    "sound_problems",
    "unpack",
]

FORMAT = 1


def pack(manifest: manifest_pb2.PluginManifest, module: bytes, sounds: dict[str, bytes],
         descriptors: bytes = b"") -> bytes:
    pkg = manifest_pb2.PluginPackage(format=FORMAT, module=module, descriptors=descriptors)
    pkg.manifest.CopyFrom(manifest)
    for name in sorted(sounds):
        pkg.sounds.add(name=name, wav=sounds[name])
    return pkg.SerializeToString(deterministic=True)


def unpack(data: bytes) -> manifest_pb2.PluginPackage:
    pkg = manifest_pb2.PluginPackage()
    pkg.ParseFromString(data)
    if pkg.format != FORMAT:
        raise ValueError(f"package format {pkg.format}; this SDK reads {FORMAT}")
    return pkg


def _wav_format(data: bytes) -> tuple[int, int, int, int]:
    """(audio format, channels, sample rate, bits per sample) of a WAV, read as
    the device reads it: a ``fmt `` chunk, then a ``data`` chunk, none cut
    short. Raises ValueError naming what is wrong."""
    if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise ValueError("not a RIFF/WAVE file")
    fmt = None
    pos = 12
    while pos + 8 <= len(data):
        cid, size = data[pos:pos + 4], struct.unpack_from("<I", data, pos + 4)[0]
        body = pos + 8
        if size > len(data) - body:
            raise ValueError("truncated chunk")
        if cid == b"fmt ":
            if size < 16:
                raise ValueError("unsupported format (need PCM S16LE)")
            audio, channels, rate = struct.unpack_from("<HHI", data, body)
            fmt = (audio, channels, rate, struct.unpack_from("<H", data, body + 14)[0])
        elif cid == b"data":
            if fmt is None:
                raise ValueError("data chunk before fmt")
            return fmt
        pos = body + size + (size & 1)
    raise ValueError("no data chunk" if fmt else "no fmt chunk")


def sound_problems(name: str, wav: bytes) -> list[str]:
    try:
        fmt = _wav_format(wav)
    except ValueError as e:
        return [f"sound {name!r}: {e}"]
    if fmt != (1, 1, 16000, 16):
        return [f"sound {name!r}: format {fmt[0]}, {fmt[1]} channel(s), {fmt[2]} Hz, "
                f"{fmt[3]}-bit; it must be PCM, mono, 16000 Hz, 16-bit"]
    return []


def schema_problems(manifest: manifest_pb2.PluginManifest, descriptors: bytes) -> list[str]:
    """Outputs whose schema neither visio-schema, foxglove nor ``descriptors``
    defines."""
    own: set[str] = set()
    if descriptors:
        fds = descriptor_pb2.FileDescriptorSet.FromString(descriptors)
        for f in fds.file:
            prefix = f"{f.package}." if f.package else ""
            own.update(prefix + m.name for m in f.message_type)
    p = []
    for out in manifest.outputs:
        if out.schema_name in own:
            continue
        try:
            message_class(out.schema_name)
        except KeyError:
            p.append(f"output {out.topic!r}: schema {out.schema_name!r} is not a visio-schema "
                     "or foxglove type, nor one of the plugin's protos")
    return p


def config_bytes(manifest: manifest_pb2.PluginManifest) -> int:
    """The settings' keys and default values together, as PluginLimits
    counts them."""
    return sum(len(s.key.encode()) + len(s.default_value.encode()) for s in manifest.settings)


def limit_problems(data: bytes, lim: plugin_pb2.PluginLimits) -> list[str]:
    """What a device reporting ``lim`` would refuse of the package ``data`` at
    install (exceeds_limits, abi_unsupported), as sentences."""
    pkg = unpack(data)
    manifest = pkg.manifest
    sound_bytes = sum(len(s.wav) for s in pkg.sounds)
    p = []
    if manifest.abi_version not in lim.abi_versions:
        p.append(f"ABI {manifest.abi_version} is not one it runs ({list(lim.abi_versions)})")
    missing = [f for f in manifest.required_features if f not in lim.features]
    if missing:
        p.append(f"required features it lacks: {', '.join(missing)}")
    checks = [
        ("package", len(data), lim.max_package_bytes, "bytes"),
        ("resources.memory_kb", manifest.resources.memory_kb, lim.max_memory_kb, "KiB"),
        ("resources.storage_kb", manifest.resources.storage_kb, lim.max_storage_kb, "KiB"),
        ("outputs", len(manifest.outputs), lim.max_output_topics, ""),
        ("sounds", sound_bytes, lim.max_sound_bytes, "bytes"),
        ("settings", config_bytes(manifest), lim.max_config_bytes, "bytes"),
    ]
    for what, value, ceiling, unit in checks:
        if value > ceiling:
            p.append(f"{what} {value} {unit} is over its {ceiling} {unit}".replace("  ", " "))
    return p
