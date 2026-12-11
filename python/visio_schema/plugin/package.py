"""The ``.vplugin`` file: a serialized ``PluginPackage``.

``pack`` assembles one. ``package_problems`` and ``limit_problems`` are the
checks a device runs at install, run by the device's own implementation of
them (visio_schema/plugin/package.hpp, in the host core library), so a package
that built is not refused for any of them.
"""
from __future__ import annotations

from visio_schema.plugin import host as hostlib
from visio_schema.v1.control import plugin_pb2
from visio_schema.v1.plugin import manifest_pb2

__all__ = [
    "FORMAT",
    "limit_problems",
    "pack",
    "package_problems",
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


def package_problems(data: bytes) -> list[str]:
    """What any device refuses of the package ``data`` as invalid_package: its
    manifest, its sounds (a 16 kHz mono 16-bit PCM WAV each) and its outputs'
    schemas, as sentences."""
    return [s for _, s in hostlib.package_problems(data)]


def limit_problems(data: bytes, lim: plugin_pb2.PluginLimits) -> list[str]:
    """What a device reporting ``lim`` would refuse of the package ``data`` at
    install (exceeds_limits, abi_unsupported), as sentences."""
    problems = hostlib.package_problems(data, lim.SerializeToString(deterministic=True))
    return [s for code, s in problems if code != hostlib.INVALID_PACKAGE]
