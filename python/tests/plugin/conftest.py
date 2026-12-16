"""Fixtures for the plugin SDK tests.

Tests that run a plugin need two things a bare checkout lacks: the host core
(`make plugin-host` builds ``libvisio_plugin_host``) and wasi-sdk to compile
the plugin (`visio-plugin toolchain`, or ``WASI_SDK_PATH``). Those tests skip,
saying which is missing; the rest of the SDK is tested without either. CI sets
``VISIO_PLUGIN_TESTS=require``, which makes a missing one a failure instead.
"""
from __future__ import annotations

import os

import pytest

from visio_schema.plugin import host as hostlib
from visio_schema.plugin import toolchain
from visio_schema.plugin.build import compile_plugin
from visio_schema.plugin.manifest import load_project
from visio_schema.plugin.profiles import Profile, load_profiles


def _missing(why: str) -> None:
    if os.environ.get("VISIO_PLUGIN_TESTS") == "require":
        pytest.fail(why)
    pytest.skip(why)


@pytest.fixture(scope="session")
def host_lib() -> None:
    try:
        hostlib.library()
    except hostlib.HostLibraryError as e:
        _missing(f"the plugin host core is not built (`make plugin-host`): {e}")


@pytest.fixture(scope="session")
def ego(host_lib) -> Profile:
    """The rv1106-ego profile; parsing a profile needs the host core."""
    return load_profiles(["rv1106-ego"])[0]


@pytest.fixture(scope="session")
def wasi_sdk(host_lib):
    try:
        sdk = toolchain.find()
    except toolchain.ToolchainError as e:
        _missing(str(e))
    if sdk is None:
        _missing("no wasi-sdk: `visio-plugin toolchain`, or set WASI_SDK_PATH")
    return sdk


@pytest.fixture
def make_plugin(tmp_path, wasi_sdk):
    """``make(main_c, top="", tables="", memory_kb=256, storage_kb=64, tests={})``
    writes a project, compiles it and returns ``(project, module)``.
    ``top`` holds top-level plugin.toml keys, ``tables`` its tables."""
    count = 0

    def make(main_c: str, *, top: str = "", tables: str = "", memory_kb: int = 256,
             storage_kb: int = 64, tests: dict[str, str] | None = None):
        nonlocal count
        count += 1
        root = tmp_path / f"p{count}"
        (root / "tests").mkdir(parents=True)
        (root / "main.c").write_text(main_c)
        (root / "plugin.toml").write_text(
            f'id = "com.example.p{count}"\nname = "p{count}"\nversion = "1.0.0"\n'
            f"abi_version = 0\n{top}\n"
            f"[resources]\nmemory_kb = {memory_kb}\nstorage_kb = {storage_kb}\n{tables}\n")
        for name, text in (tests or {}).items():
            (root / "tests" / f"{name}.toml").write_text(text)
        project = load_project(root)
        return project, compile_plugin(project, wasi_sdk).read_bytes()

    return make
