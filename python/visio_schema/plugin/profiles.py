"""Limit profiles: each board class's plugin limits, defined once.

``sdk/limits/<profile>.toml`` holds a profile: ``[limits]`` is the
``PluginLimits`` the device reports, ``[runtime]`` the host core's own limits,
``[measured]`` the board's interpreter speed. The SDK checks every plugin
against every profile (or those ``[build] profiles`` names); a device runs the
profile of its class and reports its ``[limits]`` as ``PluginState.limits``.

The files are read by the device's own reader (visio_schema/plugin/profile.hpp,
through the host core library), so a profile the SDK takes is one a device
takes, and a limit added to the files is added in one place.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from visio_schema.plugin import host as hostlib
from visio_schema.v1.control import plugin_pb2

__all__ = ["LIMITS_DIR", "Profile", "load_profiles"]

LIMITS_DIR = Path(__file__).resolve().parent / "sdk" / "limits"


@dataclass(frozen=True)
class Profile:
    name: str
    description: str
    limits: plugin_pb2.PluginLimits
    #: The host core's Limits on this board (visio_schema/plugin/host.hpp), by
    #: field name: ``[runtime]`` plus the two ``[limits]`` the core applies.
    runtime: dict
    instructions_per_ms: int


def _load(path: Path) -> Profile:
    try:
        p = hostlib.parse_profile(path.read_text())
    except ValueError as e:
        raise ValueError(f"{path}: {e}") from None
    if p.name != path.stem:
        raise ValueError(f"{path}: names profile {p.name}")
    return Profile(name=p.name, description=p.description,
                   limits=plugin_pb2.PluginLimits.FromString(p.limits), runtime=p.runtime,
                   instructions_per_ms=p.instructions_per_ms)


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
