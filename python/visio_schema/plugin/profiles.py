"""Limit profiles: each board class's plugin limits, defined once.

``sdk/limits/<profile>.toml`` holds a profile: ``[limits]`` is the
``PluginLimits`` the device reports, ``[runtime]`` the host core's own limits,
``[measured]`` the board's interpreter speed. The SDK checks every plugin
against every profile (or those ``[build] profiles`` names); a device runs the
profile of its class and reports its ``[limits]`` as ``PluginState.limits``.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

from visio_schema.v1.control import plugin_pb2

__all__ = ["LIMITS_DIR", "Profile", "load_profiles"]

LIMITS_DIR = Path(__file__).resolve().parent / "sdk" / "limits"


@dataclass(frozen=True)
class Profile:
    name: str
    description: str
    limits: plugin_pb2.PluginLimits
    #: visio_schema/plugin/host.hpp Limits, by field name.
    runtime: dict
    instructions_per_ms: int


def _load(path: Path) -> Profile:
    doc = tomllib.loads(path.read_text())
    limits = plugin_pb2.PluginLimits()
    for key, value in doc["limits"].items():
        field = getattr(limits, key)
        if isinstance(value, list):
            field.extend(value)
        else:
            setattr(limits, key, value)
    return Profile(name=doc["name"], description=doc.get("description", ""), limits=limits,
                   runtime=dict(doc["runtime"]),
                   instructions_per_ms=int(doc["measured"]["instructions_per_ms"]))


def load_profiles(names: list[str] | None = None, directory: Path = LIMITS_DIR) -> list[Profile]:
    """The named profiles (all of them when ``names`` is empty), by name."""
    found = {p.name: p for p in map(_load, sorted(directory.glob("*.toml")))}
    if not names:
        return list(found.values())
    unknown = [n for n in names if n not in found]
    if unknown:
        raise ValueError(f"unknown limit profile(s): {', '.join(unknown)}; "
                         f"known: {', '.join(found)}")
    return [found[n] for n in names]
