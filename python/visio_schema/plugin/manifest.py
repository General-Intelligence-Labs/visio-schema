"""``plugin.toml`` → ``PluginManifest``, plus the build and test settings.

``plugin.toml`` is the manifest as a developer writes it; ``visio-plugin`` turns
it into the protobuf the package carries. Field rules are the ones in
``plugin/manifest.proto``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

from visio_schema.v1.plugin import manifest_pb2

__all__ = ["Build", "ManifestError", "Project", "load_project", "manifest_problems"]

_ID = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")
_SEGMENT = re.compile(r"^[a-z0-9_]+$")
_SEMVER = re.compile(r"^\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?$")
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
    p: list[str] = []
    if not (_ID.match(m.id) and len(m.id) <= 64):
        p.append(f"id {m.id!r}: reverse-DNS, lowercase, at most 64 characters "
                 "(e.g. com.example.motion)")
    if not m.name or len(m.name) > 64:
        p.append("name: 1 to 64 characters")
    if not _SEMVER.match(m.version):
        p.append(f"version {m.version!r}: a semantic version, e.g. 1.0.0")
    if len(m.author) > 64:
        p.append("author: at most 64 characters")
    if len(m.description) > 512:
        p.append("description: at most 512 characters")
    if m.resources.memory_kb == 0:
        p.append("resources.memory_kb: say how much memory the plugin may grow to")
    for sub in m.subscribe:
        if not sub.topic:
            p.append("subscribe: an empty topic")
    names = set()
    for out in m.outputs:
        segs = out.topic.split("/")
        if len(out.topic) > 64 or not all(s == "*" or _SEGMENT.match(s) for s in segs):
            p.append(f"output {out.topic!r}: segments of [a-z0-9_] or '*', at most 64 characters")
        if not out.schema_name:
            p.append(f"output {out.topic!r}: no schema_name")
        if out.topic in names:
            p.append(f"output {out.topic!r}: listed twice")
        names.add(out.topic)
    keys = set()
    for s in m.settings:
        if not (_SEGMENT.match(s.key) and len(s.key) <= 32):
            p.append(f"setting {s.key!r}: [a-z0-9_], at most 32 characters")
        if len(s.label) > 64:
            p.append(f"setting {s.key!r}: label at most 64 characters")
        if len(s.description) > 256:
            p.append(f"setting {s.key!r}: description at most 256 characters")
        if s.key in keys:
            p.append(f"setting {s.key!r}: listed twice")
        keys.add(s.key)
    return p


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
        if not (_SEGMENT.match(name) and len(name) <= 32):
            problems.append(f"sound {name!r}: [a-z0-9_], at most 32 characters")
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
