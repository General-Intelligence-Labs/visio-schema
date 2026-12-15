"""wasi-sdk: the pinned C/C++ toolchain for plugins.

``visio-plugin toolchain`` downloads the pinned release from its official
GitHub release page, checks its SHA-256 and unpacks it under the user's cache.
``WASI_SDK_PATH`` points at any other copy.
"""
from __future__ import annotations

import hashlib
import os
import platform
import shutil
import tarfile
import tempfile
import urllib.request
from pathlib import Path

__all__ = ["VERSION", "ToolchainError", "cache_dir", "fetch", "find"]

VERSION = "34"
_RELEASE = f"https://github.com/WebAssembly/wasi-sdk/releases/download/wasi-sdk-{VERSION}"
# Each host's archive and its SHA-256, as the release publishes them.
_ARCHIVES = {
    ("Linux", "x86_64"): ("wasi-sdk-34.0-x86_64-linux.tar.gz",
                          "b761e3a0721dbae9c09a0059e5fdb2bf917d1b4a8a7b430fb3b5aafb0984b2c4"),
    ("Linux", "aarch64"): ("wasi-sdk-34.0-arm64-linux.tar.gz",
                           "f7e243dff54d60bcc576e94d6166b69f410f2500ae4a9ceef34315be10e77971"),
    ("Darwin", "arm64"): ("wasi-sdk-34.0-arm64-macos.tar.gz",
                          "9c59398106b417f8f14913380fdf0097a8cc0ff4af9eb3ce0065a859e88d49e9"),
    ("Darwin", "x86_64"): ("wasi-sdk-34.0-x86_64-macos.tar.gz",
                           "87d27fa8adc68dee59bfbf2e22a6d34ef717c34d6bf1d8af2a56fc929d9ce0eb"),
}


class ToolchainError(RuntimeError):
    pass


def cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(base) / "visio-plugin"


def _usable(root: Path) -> bool:
    return (root / "bin" / "clang").is_file() and (root / "share" / "wasi-sysroot").is_dir()


def find() -> Path | None:
    """The wasi-sdk to use: ``$WASI_SDK_PATH``, else the cached one. A
    ``$WASI_SDK_PATH`` that is not a wasi-sdk is an error, not a fall-through."""
    env = os.environ.get("WASI_SDK_PATH")
    if env:
        if not _usable(Path(env)):
            raise ToolchainError(f"WASI_SDK_PATH={env}: not a wasi-sdk "
                                 "(no bin/clang or share/wasi-sysroot)")
        return Path(env)
    root = cache_dir() / f"wasi-sdk-{VERSION}"
    return root if _usable(root) else None


def fetch() -> Path:
    """Download and unpack the pinned wasi-sdk for this host; returns its root."""
    found = find()
    if found:
        return found
    key = (platform.system(), platform.machine())
    if key not in _ARCHIVES:
        raise ToolchainError(f"no wasi-sdk {VERSION} build for {key[0]} {key[1]}")
    archive, want = _ARCHIVES[key]
    dest = cache_dir() / f"wasi-sdk-{VERSION}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        path = Path(tmp) / archive
        with urllib.request.urlopen(f"{_RELEASE}/{archive}") as resp, open(path, "wb") as f:
            shutil.copyfileobj(resp, f)
        got = hashlib.sha256(path.read_bytes()).hexdigest()
        if got != want:
            raise ToolchainError(f"{archive}: SHA-256 {got}, expected {want}")
        unpacked = Path(tmp) / "x"
        with tarfile.open(path) as tar:
            tar.extractall(unpacked, filter="data")
        (top,) = list(unpacked.iterdir())
        top.rename(dest)
    if not _usable(dest):
        raise ToolchainError(f"{dest}: not a wasi-sdk")
    return dest
