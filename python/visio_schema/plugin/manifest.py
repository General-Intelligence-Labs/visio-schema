"""``plugin.toml`` → ``PluginManifest``, plus the build and test settings.

``plugin.toml`` is the manifest as a developer writes it; ``visio-plugin`` turns
it into the protobuf the package carries. Field rules are the ones in
``plugin/manifest.proto``, checked by the device's own implementation of them
(the host core library's ``vph_manifest_problems``).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

from visio_schema.plugin import host as hostlib
from visio_schema.v1.plugin import manifest_pb2

__all__ = ["Build", "ManifestError", "Project", "load_project", "manifest_problems"]

_SETTING_TYPES = {
    "string": manifest_pb2.PluginManifest.Setting.TYPE_STRING,
    "url": manifest_pb2.PluginManifest.Setting.TYPE_URL,
    "number": manifest_pb2.PluginManifest.Setting.TYPE_NUMBER,
    "bool": manifest_pb2.PluginManifest.Setting.TYPE_BOOL,
}


class ManifestError(ValueError):
    """``plugin.toml`` is malformed or breaks a manifest rule."""


@dataclass
class Build:
    """``[build]``: how ``visio-plugin build`` compiles the module."""

    sources: list[Path]
    include_dirs: list[Path] = field(default_factory=list)
    defines: list[str] = field(default_factory=list)
    cflags: list[str] = field(default_factory=list)
    #: Compile nanopb and visio-schema's bindings in, for decoding topics.
    nanopb: bool = True
    #: The plugin's own .proto files: nanopb bindings, and their descriptors
    #: in the package for outputs that use them.
    protos: list[Path] = field(default_factory=list)
    stack_kb: int = 32
    #: Limit profiles to check against; empty = every profile.
    profiles: list[str] = field(default_factory=list)


@dataclass
class Project:
    root: Path
    manifest: manifest_pb2.PluginManifest
    sounds: dict[str, Path]
    build: Build
    tests: list[Path]

    @property
    def out_dir(self) -> Path:
        return self.root / "build"

    @property
    def package_name(self) -> str:
        return f"{self.manifest.id}-{self.manifest.version}.vplugin"


def _strings(table: dict, key: str) -> list[str]:
    value = table.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ManifestError(f"{key} must be a list of strings")
    return value


def _manifest(doc: dict) -> manifest_pb2.PluginManifest:
    m = manifest_pb2.PluginManifest()
    for key in ("id", "name", "version", "author", "description"):
        if key in doc:
            setattr(m, key, str(doc[key]))
    m.abi_version = int(doc.get("abi_version", 0))
    m.network = bool(doc.get("network", False))
    m.record_switch = bool(doc.get("record_switch", False))
    m.required_features.extend(_strings(doc, "required_features"))
    res = doc.get("resources", {})
    m.resources.memory_kb = int(res.get("memory_kb", 0))
    m.resources.storage_kb = int(res.get("storage_kb", 0))
    for sub in doc.get("subscribe", []):
        m.subscribe.add(topic=str(sub["topic"]), max_rate_hz=int(sub.get("max_rate_hz", 0)))
    for out in doc.get("outputs", []):
        m.outputs.add(topic=str(out["topic"]), schema_name=str(out["schema_name"]))
    for s in doc.get("settings", []):
        kind = str(s.get("type", "string"))
        if kind not in _SETTING_TYPES:
            raise ManifestError(f"setting {s.get('key')!r}: type must be one of "
                                f"{', '.join(_SETTING_TYPES)}")
        m.settings.add(key=str(s["key"]), label=str(s.get("label", s["key"])),
                       type=_SETTING_TYPES[kind], secret=bool(s.get("secret", False)),
                       default_value=str(s.get("default", "")),
                       description=str(s.get("description", "")))
    return m


def manifest_problems(m: manifest_pb2.PluginManifest) -> list[str]:
    """Every rule ``m`` breaks, as sentences; empty when it is valid."""
    return hostlib.manifest_problems(m.SerializeToString(deterministic=True))


def load_project(path: str | Path) -> Project:
    """Read ``plugin.toml`` from ``path`` (the file or its directory)."""
    path = Path(path)
    toml_path = path / "plugin.toml" if path.is_dir() else path
    root = toml_path.parent.resolve()
    try:
        doc = tomllib.loads(toml_path.read_text())
    except FileNotFoundError:
        raise ManifestError(f"no plugin.toml at {toml_path}") from None
    except tomllib.TOMLDecodeError as e:
        raise ManifestError(f"{toml_path}: {e}") from None

    manifest = _manifest(doc)
    problems = manifest_problems(manifest)
    sounds = {}
    for name, file in doc.get("sounds", {}).items():
        problems += hostlib.sound_name_problems(name)
        sounds[name] = root / file
    b = doc.get("build", {})
    build = Build(
        sources=[root / s for s in _strings(b, "sources") or ["main.c"]],
        include_dirs=[root / d for d in _strings(b, "include_dirs")],
        defines=_strings(b, "defines"),
        cflags=_strings(b, "cflags"),
        nanopb=bool(b.get("nanopb", True)),
        protos=[root / s for s in _strings(b, "protos")],
        stack_kb=int(b.get("stack_kb", 32)),
        profiles=_strings(b, "profiles"),
    )
    if problems:
        raise ManifestError(f"{toml_path}:\n  " + "\n  ".join(problems))
    tests = sorted((root / "tests").glob("*.toml"))
    return Project(root=root, manifest=manifest, sounds=sounds, build=build, tests=tests)
