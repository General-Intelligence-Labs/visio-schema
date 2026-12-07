"""Compile a plugin with wasi-sdk, and check the module against the ABI.

``compile_plugin`` turns a :class:`~visio_schema.plugin.manifest.Project` into
``build/plugin.wasm``: a reactor module with the manifest's memory ceiling and
the project's stack size baked in. Only the nanopb bindings the sources
include are compiled in. ``module_problems`` is the build's check of what
the module imports, exports and asks of memory.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from visio_schema.plugin import wasm
from visio_schema.plugin.manifest import Project

__all__ = [
    "BuildError",
    "SdkPaths",
    "compile_plugin",
    "custom_descriptors",
    "module_problems",
    "sdk_paths",
]

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[2]  # python/visio_schema/plugin -> the repo, in a checkout
_INCLUDE = re.compile(r'^\s*#\s*include\s+"([^"]+\.pb\.h)"', re.M)
_CXX = {".cc", ".cpp", ".cxx"}


class BuildError(RuntimeError):
    pass


@dataclass(frozen=True)
class SdkPaths:
    include: Path                # visio_plugin.h and the helpers' headers
    runtime: tuple[Path, ...]    # the SDK's C sources; unused ones are dropped at link
    nanopb: Path | None    # the nanopb runtime (pb_*.c) and generator
    bindings: Path | None  # visio-schema's nanopb bindings (*.pb.c / *.pb.h)
    protos: Path | None    # visio-schema's .proto files, for custom protos importing them


def sdk_paths() -> SdkPaths:
    """The SDK's files: shipped in the package, or in this checkout."""
    sdk = _HERE / "sdk"

    def first(*candidates: Path) -> Path | None:
        return next((c for c in candidates if c.exists()), None)

    return SdkPaths(
        include=sdk / "include",
        runtime=tuple(sorted((sdk / "src").glob("*.c"))),
        nanopb=first(sdk / "nanopb", _REPO / "third_party" / "nanopb"),
        bindings=first(sdk / "generated_nanopb", _REPO / "cpp" / "generated_nanopb"),
        protos=first(sdk / "proto", _REPO / "proto"),
    )


def _bindings_for(sources: list[Path], search: list[Path]) -> list[Path]:
    """The .pb.c files behind every .pb.h the sources include, transitively."""
    seen: dict[str, Path] = {}
    pending = [s for s in sources if s.exists()]
    while pending:
        text = pending.pop().read_text(errors="replace")
        for header in _INCLUDE.findall(text):
            if header in seen:
                continue
            path = next((d / header for d in search if (d / header).is_file()), None)
            if path is None:
                continue  # a system header, or one the compiler will report
            seen[header] = path
            pending.append(path)
    return [p.with_suffix("").with_suffix(".pb.c") for p in seen.values()
            if p.with_suffix("").with_suffix(".pb.c").is_file()]


def _protoc() -> list[str]:
    try:
        import grpc_tools.protoc  # noqa: F401
        return [sys.executable, "-m", "grpc_tools.protoc"]
    except ImportError:
        exe = shutil.which("protoc")
        if exe is None:
            raise BuildError("custom protos need protoc: install it, or "
                             "`pip install grpcio-tools`") from None
        return [exe]


def _run(cmd: list[str], what: str) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise BuildError(f"{what} failed:\n{proc.stdout}{proc.stderr}".rstrip())


def _generate_protos(project: Project, paths: SdkPaths, out: Path) -> None:
    """nanopb bindings for the plugin's own protos, into ``out``; compiled in
    like visio-schema's, when the sources include them."""
    if not project.build.protos:
        return
    if paths.nanopb is None or paths.protos is None:
        raise BuildError("custom protos need the nanopb generator and visio-schema's protos")
    out.mkdir(parents=True, exist_ok=True)
    dirs = sorted({p.parent for p in project.build.protos})
    cmd = [sys.executable, str(paths.nanopb / "generator" / "nanopb_generator.py"),
           "-D", str(out), "-I", str(paths.protos),
           "-I", str(paths.nanopb / "generator" / "proto")]
    for d in dirs:
        cmd += ["-I", str(d)]
    _run(cmd + [str(p) for p in project.build.protos], "nanopb generator")


def custom_descriptors(project: Project) -> bytes:
    """A FileDescriptorSet of the plugin's own protos and what they import,
    for PluginPackage.descriptors; empty without custom protos."""
    if not project.build.protos:
        return b""
    paths = sdk_paths()
    out = project.out_dir / "descriptors.pb"
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [*_protoc(), "--include_imports", f"--descriptor_set_out={out}"]
    if paths.protos is not None:
        cmd.append(f"-I{paths.protos}")
    if paths.nanopb is not None:
        cmd.append(f"-I{paths.nanopb / 'generator' / 'proto'}")
    for d in sorted({p.parent for p in project.build.protos}):
        cmd.append(f"-I{d}")
    _run(cmd + [str(p) for p in project.build.protos], "protoc")
    return out.read_bytes()


def compile_plugin(project: Project, sdk_root: Path) -> Path:
    """Compile ``project`` with the wasi-sdk at ``sdk_root``; returns the module."""
    paths = sdk_paths()
    out_dir = project.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    missing = [s for s in project.build.sources if not s.is_file()]
    if missing:
        raise BuildError(f"missing sources: {', '.join(map(str, missing))}")

    gen_dir = out_dir / "gen"
    sources = list(project.build.sources) + list(paths.runtime)
    includes = [paths.include, *project.build.include_dirs]
    if project.build.nanopb:
        if paths.nanopb is None or paths.bindings is None:
            raise BuildError("nanopb bindings not found: run `make gen` in visio-schema, "
                             "or set [build] nanopb = false")
        _generate_protos(project, paths, gen_dir)
        includes += [paths.nanopb, paths.bindings, gen_dir]
        sources += _bindings_for(sources, [paths.bindings, gen_dir])
        sources += [paths.nanopb / f for f in ("pb_common.c", "pb_decode.c", "pb_encode.c")]

    memory_kb = project.manifest.resources.memory_kb
    max_memory = memory_kb * 1024 // wasm.PAGE * wasm.PAGE
    if max_memory == 0:
        raise BuildError(f"resources.memory_kb {memory_kb} is under one 64 KiB page")
    cxx = any(s.suffix in _CXX for s in sources)
    driver = sdk_root / "bin" / ("clang++" if cxx else "clang")
    module = out_dir / "plugin.wasm"
    cmd = [str(driver), "--target=wasm32-wasip1", "-mexec-model=reactor", "-O2",
           "-DPB_ENABLE_MALLOC", "-DNDEBUG",
           *(f"-I{d}" for d in includes),
           *(f"-D{d}" for d in project.build.defines),
           *(["-fno-exceptions"] if cxx else []),
           *project.build.cflags,
           "-Wl,--gc-sections", "-Wl,--strip-all",
           f"-Wl,-z,stack-size={project.build.stack_kb * 1024}",
           f"-Wl,--max-memory={max_memory}",
           "-o", str(module), *map(str, sources)]
    _run(cmd, "compile")
    return module


_REQUIRED_EXPORTS = ("visio_abi_version", "visio_init", "visio_event")


def module_problems(module: bytes, memory_kb: int, import_allowed) -> list[str]:
    """What the device would refuse in ``module``, as sentences.

    ``import_allowed(\"module.name\") -> bool`` is the host core's own list
    (``host.import_allowed``), so the build and the device agree."""
    try:
        info = wasm.parse(module)
    except wasm.WasmError as e:
        return [str(e)]
    p = []
    refused = [f"{m}.{n}" for m, n, kind in info.imports
               if kind != "func" or not import_allowed(f"{m}.{n}")]
    if refused:
        p.append("imports the runtime does not provide: " + ", ".join(refused))
    for name in _REQUIRED_EXPORTS:
        if info.exports.get(name) != "func":
            p.append(f"does not export the function {name}")
    if "_start" in info.exports:
        p.append("a command module (exports _start): build with -mexec-model=reactor")
    if info.memory_min * wasm.PAGE > memory_kb * 1024:
        p.append(f"starts with {info.memory_min * 64} KiB of memory, over resources.memory_kb "
                 f"{memory_kb}")
    return p
