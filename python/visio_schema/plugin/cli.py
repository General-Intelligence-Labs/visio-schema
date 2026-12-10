"""``visio-plugin`` — build, test and manage Visio device plugins.

    visio-plugin new my_plugin                  # plugin.toml, main.c and a test
    visio-plugin toolchain                      # fetch the pinned wasi-sdk
    visio-plugin build [dir]                    # compile, check, test, package
    visio-plugin test [dir]                     # the host scenarios alone
    visio-plugin inspect pkg.vplugin            # manifest, permissions, sizes

    visio-plugin status  --serial /dev/ttyACM0  # the device's PluginState
    visio-plugin install --host 10.23.50.1 pkg.vplugin
    visio-plugin remove | enable | disable | logs           --serial/--host ...
    visio-plugin configure --serial ... key=value [key=value ...]

``build`` refuses what a device would refuse, on every board's limit profile,
then runs ``tests/*.toml`` on the device's own host core; the package is
written only when all of it passes. Same shape as ``visio-diag``: ``main``
returns the exit status, ``run`` is the console entry.
"""
from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

from visio_schema.plugin import host as hostlib
from visio_schema.plugin import toolchain, wasm
from visio_schema.plugin.build import (
    BuildError,
    compile_plugin,
    custom_descriptors,
    module_problems,
)
from visio_schema.plugin.device import PluginClient, PluginCommandError, open_link
from visio_schema.plugin.manifest import ManifestError, Project, load_project
from visio_schema.plugin.package import (
    limit_problems,
    pack,
    schema_problems,
    sound_problems,
    unpack,
)
from visio_schema.plugin.profiles import Profile, load_profiles
from visio_schema.plugin.scenario import Result, ScenarioError, format_report, run_scenario
from visio_schema.v1.control import plugin_pb2
from visio_schema.v1.plugin import manifest_pb2
from visio_schema.wire.schema import message_class

_PROG = "visio-plugin"


class _Fail(Exception):
    """A failure already worded for the user."""


# ---- new ---------------------------------------------------------------------------

_TOML = '''\
id = "com.example.{slug}"
name = "{name}"
version = "0.1.0"
description = "Logs every button press and counts them in /data."
abi_version = 0

[resources]
memory_kb = 256
storage_kb = 64

[[subscribe]]
topic = "**/button"

[build]
sources = ["main.c"]
'''

_MAIN_C = '''\
/* {name}: logs every button press and keeps a count in /data. */
#include <stdio.h>

#include <pb_decode.h>

#include "visio_plugin.h"
#include "visio_schema/v1/sensor/button.pb.h"

static unsigned presses;

static void save(void) {{
    FILE *f = fopen("/data/presses", "w");
    if (f) {{
        fprintf(f, "%u\\n", presses);
        fclose(f);
    }}
}}

int32_t visio_init(void) {{
    FILE *f = fopen("/data/presses", "r");
    if (f) {{
        if (fscanf(f, "%u", &presses) != 1) presses = 0;
        fclose(f);
    }}
    visio_logf(VISIO_LOG_INFO, "started, %u presses so far", presses);
    return 0;
}}

void visio_event(int32_t kind, int32_t handle, int32_t size, int64_t value) {{
    (void)handle;
    (void)size;
    (void)value;
    if (kind == VISIO_EVENT_MESSAGE) {{
        uint8_t buf[128];
        int32_t n = visio_event_read_all(buf, sizeof buf);
        if (n < 0) return;
        visio_schema_v1_sensor_ButtonEvent ev = visio_schema_v1_sensor_ButtonEvent_init_zero;
        pb_istream_t in = pb_istream_from_buffer(buf, (size_t)n);
        if (!pb_decode(&in, visio_schema_v1_sensor_ButtonEvent_fields, &ev) || !ev.pressed) return;
        presses++;
        visio_logf(VISIO_LOG_INFO, "%s pressed (%u)", ev.button_id, presses);
    }} else if (kind == VISIO_EVENT_SHUTDOWN) {{
        save();
    }}
}}
'''

_TEST = '''\
description = "a press is logged and counted"

[[input.button]]
at_ms = 500
id = "recording_start"

[expect]
logs = ["recording_start pressed (1)"]
data_files = ["presses"]
'''


def cmd_new(args: argparse.Namespace) -> int:
    root = Path(args.dir)
    if root.exists() and any(root.iterdir()):
        raise _Fail(f"{root} exists and is not empty")
    name = root.resolve().name
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "plugin"
    (root / "tests").mkdir(parents=True, exist_ok=True)
    (root / "plugin.toml").write_text(_TOML.format(slug=slug, name=name))
    (root / "main.c").write_text(_MAIN_C.format(name=name))
    (root / "tests" / "press.toml").write_text(_TEST)
    (root / ".gitignore").write_text("build/\n")
    print(f"created {root}/: plugin.toml, main.c, tests/press.toml")
    print(f"next: {_PROG} build {root}")
    return 0


# ---- toolchain, build, test ------------------------------------------------------------

def cmd_toolchain(_args: argparse.Namespace) -> int:
    print(toolchain.fetch())
    return 0


def _compile(project: Project) -> bytes:
    sdk = toolchain.find()
    if sdk is None:
        raise _Fail(f"no wasi-sdk {toolchain.VERSION}: run `{_PROG} toolchain`, "
                    "or set WASI_SDK_PATH")
    return compile_plugin(project, sdk).read_bytes()


def _run_tests(project: Project, module: bytes, profiles: list[Profile]) -> bool:
    """Every scenario on every profile, reported; True when all pass. A plugin
    without scenarios is still started on each."""
    if not project.tests:
        print("no tests/*.toml: only checking that the plugin starts")
    results: list[Result] = [
        run_scenario(path, module, project.manifest, profile, sorted(project.sounds))
        for profile in profiles for path in project.tests or [None]]
    width = max(len(p.name) for p in profiles)
    for r in results:
        print(f"{'ok  ' if r.passed else 'FAIL'} {r.profile.name:<{width}}  {r.scenario}")
        for line in r.failures + [f"warning: {w}" for w in r.warnings]:
            print("       " + line.replace("\n", "\n       "))
    print()
    print(format_report(project.manifest, results))
    return all(r.passed for r in results)


def cmd_build(args: argparse.Namespace) -> int:
    project = load_project(args.dir)
    profiles = load_profiles(args.profile or project.build.profiles)
    manifest = project.manifest
    module = _compile(project)

    problems = module_problems(module, manifest.resources.memory_kb, hostlib.import_allowed)
    sounds = {}
    for name, path in project.sounds.items():
        try:
            sounds[name] = path.read_bytes()
        except OSError as e:
            problems.append(f"sound {name!r}: {e.strerror}: {path}")
            continue
        problems += sound_problems(name, sounds[name])
    descriptors = custom_descriptors(project)
    problems += schema_problems(manifest, descriptors)
    package = pack(manifest, module, sounds, descriptors)
    for profile in profiles:
        problems += [f"{profile.name}: {p}" for p in limit_problems(package, profile.limits)]
    if problems:
        raise _Fail("a device would refuse this plugin:\n  " + "\n  ".join(problems))

    if not args.no_test and not _run_tests(project, module, profiles):
        return 1
    out = project.out_dir / project.package_name
    out.write_bytes(package)
    print(f"\n{out}: {len(package):,} bytes, module {len(module):,}")
    return 0


def cmd_test(args: argparse.Namespace) -> int:
    project = load_project(args.dir)
    profiles = load_profiles(args.profile or project.build.profiles)
    return 0 if _run_tests(project, _compile(project), profiles) else 1


# ---- inspect -----------------------------------------------------------------------------

_SETTING_TYPE = {v: k for k, v in manifest_pb2.PluginManifest.Setting.Type.items()}


def cmd_inspect(args: argparse.Namespace) -> int:
    data = Path(args.package).read_bytes()
    pkg = unpack(data)
    m = pkg.manifest
    print(f"{m.name} {m.version}  ({m.id}, ABI {m.abi_version})")
    for label, value in (("author", m.author), ("description", m.description)):
        if value:
            print(f"  {label}: {value}")
    print(f"  network: {'yes' if m.network else 'no'}   "
          f"record switch: {'taken over' if m.record_switch else 'untouched'}")
    if m.required_features:
        print(f"  requires: {', '.join(m.required_features)}")
    print(f"  memory {m.resources.memory_kb} KiB, /data {m.resources.storage_kb} KiB")
    for sub in m.subscribe:
        rate = f" (at most {sub.max_rate_hz} Hz)" if sub.max_rate_hz else ""
        print(f"  reads  {sub.topic}{rate}")
    for out in m.outputs:
        print(f"  writes /<device>/plugin/{out.topic}  {out.schema_name}")
    for s in m.settings:
        kind = _SETTING_TYPE[s.type].removeprefix("TYPE_").lower()
        default = "(secret)" if s.secret else repr(s.default_value)
        print(f"  setting {s.key}: {kind} = {default}")
    for s in pkg.sounds:
        print(f"  sound {s.name}: {len(s.wav):,} bytes")
    info = wasm.parse(pkg.module)
    print(f"  module {len(pkg.module):,} bytes, {len(info.imports)} imports, "
          f"memory {info.memory_min * 64}..{(info.memory_max or 0) * 64} KiB")
    print(f"  package {len(data):,} bytes")
    for profile in load_profiles():
        problems = limit_problems(data, profile.limits)
        print(f"  {profile.name}: " + ("accepted" if not problems else
                                       "refused: " + "; ".join(problems)))
    return 0


# ---- the device ------------------------------------------------------------------------

def _status_name(status: int) -> str:
    return plugin_pb2.PluginState.Status.Name(status).removeprefix("STATUS_").lower()


def _print_state(state: plugin_pb2.PluginState) -> None:
    head = _status_name(state.status)
    if state.id:
        head += f": {state.name} {state.version} ({state.id}, ABI {state.abi_version})"
    print(head)
    if state.last_error:
        print(f"  last error: {state.last_error}")
    if state.staged_bytes:
        print(f"  a transfer is in progress: {state.staged_bytes:,} bytes staged")
    if state.id:
        c = state.counters
        print(f"  restarts {state.restarts}, cpu {c.cpu_ms} ms, peak memory "
              f"{c.peak_memory_kb} KiB, /data {c.storage_used_kb} KiB")
        print(f"  published {c.messages_published}, http sent {c.http_bytes_sent:,} / "
              f"received {c.http_bytes_received:,} bytes")
        print(f"  dropped events {c.events_dropped}, traps {c.traps}, "
              f"cpu pauses {c.cpu_pauses}")


def _device(args: argparse.Namespace) -> int:
    with closing(open_link(serial=args.serial, tcp=args.host)) as link:
        if args.cmd == "logs":
            return _follow_logs(link)
        client = PluginClient(link.request, args.target or _plugin_host(link))
        return _DEVICE_VERBS[args.cmd](client, args)


def _plugin_host(link) -> str:
    """The device on the link that hosts plugins. Commands are addressed to
    it: a rig's head relays an unaddressed one to every limb, and a limb's
    'unsupported' can answer first."""
    seen: list[str] = []
    while True:
        try:
            name = link.device(len(seen))
        except TimeoutError:
            raise _Fail("no device on this link hosts plugins"
                        + (f" ({', '.join(seen)} do not)" if seen else "")) from None
        try:
            PluginClient(link.request, name).state()
            return name
        except PluginCommandError as e:
            if e.error_code != "unsupported":
                raise
        seen.append(name)


def _status(client: PluginClient, _args) -> int:
    state = client.state()
    _print_state(state)
    if state.id:
        for s in client.describe().settings:
            value = ("(set)" if s.secret_set else "(unset)") if not s.value else repr(s.value)
            print(f"  setting {s.key} = {value}")
    return 0


def _install(client: PluginClient, args) -> int:
    data = Path(args.package).read_bytes()
    problems = limit_problems(data, client.state().limits)
    if problems:
        raise _Fail("the device would refuse it:\n  " + "\n  ".join(problems))

    def progress(done: int, total: int) -> None:
        print(f"\r  {done:,} / {total:,} bytes", end="", file=sys.stderr, flush=True)

    result = client.install(data, progress)
    print(file=sys.stderr)
    _print_state(result.state.plugin)
    return 0


def _action(name: str):
    def act(client: PluginClient, _args) -> int:
        _print_state(getattr(client, name)().state.plugin)
        return 0
    return act


def _configure(client: PluginClient, args) -> int:
    settings = {}
    for item in args.settings:
        key, sep, value = item.partition("=")
        if not sep:
            raise _Fail(f"{item!r}: settings are key=value")
        settings[key] = value
    _print_state(client.configure(settings).state.plugin)
    return 0


def _follow_logs(link) -> int:
    log = message_class("foxglove.Log")
    try:
        for message, channel in link.follow("**/plugin/log"):
            line = log.FromString(message.payload)
            device = channel.topic.removesuffix("/plugin/log")
            print(f"{device} {log.Level.Name(line.level):<7} {line.message}", flush=True)
    except KeyboardInterrupt:
        pass
    return 0


_DEVICE_VERBS = {
    "status": _status,
    "install": _install,
    "remove": _action("remove"),
    "enable": _action("enable"),
    "disable": _action("disable"),
    "configure": _configure,
}


# ---- parser ----------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=_PROG, description="Build, test and manage Visio "
                                "device plugins.")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("new", help="scaffold a plugin project")
    s.add_argument("dir")
    s.set_defaults(fn=cmd_new)
    s = sub.add_parser("toolchain", help=f"fetch the pinned wasi-sdk {toolchain.VERSION}")
    s.set_defaults(fn=cmd_toolchain)

    project = argparse.ArgumentParser(add_help=False)
    project.add_argument("dir", nargs="?", default=".", help="the project (default: .)")
    project.add_argument("--profile", action="append", default=[],
                         help="a board limit profile to check (repeatable; default: "
                              "[build] profiles, else every profile)")
    s = sub.add_parser("build", parents=[project],
                       help="compile, check against every board, run the tests, package")
    s.add_argument("--no-test", action="store_true", help="skip the host test scenarios")
    s.set_defaults(fn=cmd_build)
    s = sub.add_parser("test", parents=[project], help="run the host test scenarios")
    s.set_defaults(fn=cmd_test)

    s = sub.add_parser("inspect", help="show a .vplugin package")
    s.add_argument("package")
    s.set_defaults(fn=cmd_inspect)

    device = argparse.ArgumentParser(add_help=False)
    link = device.add_mutually_exclusive_group(required=True)
    link.add_argument("--serial", metavar="PORT", help="the device's serial port")
    link.add_argument("--host", metavar="HOST[:PORT]", help="the device over TCP")
    device.add_argument("--target", metavar="DEVICE",
                        help="the device to manage, by its name (default: the one on the "
                             "link that hosts plugins)")
    for name, help_ in (("status", "the device's plugin state and settings"),
                        ("remove", "remove the plugin, its /data and settings"),
                        ("enable", "enable the plugin"),
                        ("disable", "disable the plugin"),
                        ("logs", "follow the plugin's log")):
        sub.add_parser(name, parents=[device], help=help_).set_defaults(fn=_device)
    s = sub.add_parser("install", parents=[device], help="install a .vplugin package")
    s.add_argument("package")
    s.set_defaults(fn=_device)
    s = sub.add_parser("configure", parents=[device], help="set plugin settings")
    s.add_argument("settings", nargs="+", metavar="key=value")
    s.set_defaults(fn=_device)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except (_Fail, ManifestError, BuildError, ScenarioError, toolchain.ToolchainError,
            hostlib.HostLibraryError, PluginCommandError, TimeoutError, ValueError,
            OSError) as exc:
        print(f"{_PROG}: {exc}", file=sys.stderr)
        return 1


def run() -> None:
    """Console entry point."""
    raise SystemExit(main())


if __name__ == "__main__":  # python -m visio_schema.plugin.cli
    run()
