"""Test scenarios: a plugin's host tests, run once per board's limit profile.

A scenario (``tests/*.toml``) names its inputs and its expectations::

    description = "refuses to record when still"
    duration_ms = 5000                  # default: the last input + 1 s

    [settings]                          # /config, over the manifest's defaults
    threshold = "0.3"

    [input]
    mcap = "fixtures/desk_still.mcap"   # replayed on its capture clock
    recordings = "fixtures/recordings"  # /recordings: a directory of sessions

    [[input.button]]                    # a ButtonEvent on /<device>/button
    at_ms = 2000
    id = "recording_start"

    [[input.message]]                   # any message, from protobuf JSON
    at_ms = 100
    topic = "/head/capture_state"
    schema = "visio_schema.v1.sensor.CaptureState"
    value = { state = "STATE_RECORDING" }

    [[command]]                         # how the fake device answers
    command = "start_recording"
    ok = false
    error_code = "busy_recording"

    [[http]]                            # HTTP stubs, first match wins
    method = "PUT"
    url = "https://bucket.example.com/*"
    status = 200
    headers = { ETag = '"9e107d9d372bb6826bd81d3542a419d6"' }
    body = ""
    times = 1                           # then the next match answers; 0 = always
    # error = -8                        # fail with an ErrorCode instead

    [expect]
    sounds = ["not_worn"]               # exactly these, in order
    commands = []                       # Command body names, in order
    published = { motion = 1 }          # at least N messages per output name
    logs = ["still"]                    # each a substring of some log line
    logs_absent = ["moving"]            # each a substring of no log line
    http = ["PUT https://bucket.example.com/*"]
    data_files = ["counters.json"]      # left in /data
    removed_sessions = []               # sessions rmdir'd from /recordings
    state = "running"                   # or "stopped"

Beyond its expectations, a scenario fails on any limit crossed on any
profile: a trap, a dropped event, or a CPU window over the board's budget.
"""
from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

from google.protobuf import json_format

from visio_schema.plugin.profiles import Profile
from visio_schema.plugin.runner import CommandRule, HttpStub, Runner
from visio_schema.v1.plugin import manifest_pb2
from visio_schema.v1.sensor import button_pb2
from visio_schema.wire.schema import message_class

__all__ = ["Result", "ScenarioError", "format_report", "run_scenario"]

_NS_PER_MS = 1_000_000
_BUTTON_SCHEMA = "visio_schema.v1.sensor.ButtonEvent"


class ScenarioError(ValueError):
    """A scenario file that cannot be run."""


@dataclass
class Result:
    scenario: str
    profile: Profile
    failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    counters: dict = field(default_factory=dict)
    duration_ms: int = 0
    #: Exact instructions over the run, and in its busiest CPU window, as a
    #: share of one core on this profile's board.
    cpu_average_percent: float = 0.0
    cpu_peak_window_percent: float = 0.0

    @property
    def passed(self) -> bool:
        return not self.failures


def _inputs(doc: dict, root: Path, device_root: str):
    """(at_ns relative to the start, topic, schema, payload) for every input."""
    inp = doc.get("input", {})
    timed = []
    if "mcap" in inp:
        from visio_schema import read_mcap  # the mcap extra, only when a scenario uses it

        first = None
        for msg, ch in read_mcap(str(root / inp["mcap"])):
            ns = msg.timestamp.ToNanoseconds()
            first = ns if first is None else first
            timed.append((ns - first, ch.topic, ch.schema_name, msg.payload))
    for b in inp.get("button", []):
        at = int(b["at_ms"]) * _NS_PER_MS
        ev = button_pb2.ButtonEvent(button_id=str(b["id"]), pressed=bool(b.get("pressed", True)))
        timed.append((at, f"{device_root}/button", _BUTTON_SCHEMA, ev))
    for m in inp.get("message", []):
        try:
            cls = message_class(m["schema"])
        except KeyError:
            raise ScenarioError(f"unknown schema {m['schema']!r}") from None
        payload = json_format.ParseDict(m.get("value", {}), cls()).SerializeToString()
        timed.append((int(m["at_ms"]) * _NS_PER_MS, m["topic"], m["schema"], payload))
    timed.sort(key=lambda t: t[0])
    return timed


def _expectations(doc: dict, runner: Runner, device_root: str, ran: bool) -> list[str]:
    """``ran``: the plugin was still running at the end, before its shutdown."""
    exp = doc.get("expect", {})
    f = []
    state = exp.get("state", "running")
    if state not in ("running", "stopped"):
        raise ScenarioError(f"expect.state {state!r}: running or stopped")
    if ran != (state == "running"):
        f.append(f"the plugin {'ran to the end' if ran else 'stopped'}, expected {state}"
                 + (f": {runner.host.last_error}" if runner.host.last_error else ""))
    if "sounds" in exp and runner.sounds != list(exp["sounds"]):
        f.append(f"sounds {runner.sounds}, expected {list(exp['sounds'])}")
    if "commands" in exp:
        sent = [c.WhichOneof("body") for c in runner.commands]
        if sent != list(exp["commands"]):
            f.append(f"commands {sent}, expected {list(exp['commands'])}")
    prefix = f"{device_root}/plugin/"
    for name, at_least in exp.get("published", {}).items():
        n = sum(1 for p in runner.published if p.topic == prefix + name)
        if n < int(at_least):
            f.append(f"{n} message(s) on {prefix + name}, expected at least {at_least}")
    lines = [line for _, line in runner.logs]
    for text in exp.get("logs", []):
        if not any(text in line for line in lines):
            f.append(f"no log line contains {text!r}")
    for text in exp.get("logs_absent", []):
        hits = [line for line in lines if text in line]
        if hits:
            f.append(f"a log line contains {text!r}: {hits[0]!r}")
    if "http" in exp:
        calls = [f"{c.method} {c.url}" for c in runner.http_calls]
        want = list(exp["http"])
        if len(calls) != len(want) or not all(fnmatch.fnmatchcase(c, w)
                                              for c, w in zip(calls, want, strict=True)):
            f.append(f"HTTP requests {calls}, expected {want}")
    for name in exp.get("data_files", []):
        if not (runner.data_dir / name).exists():
            f.append(f"/data/{name} was not left behind")
    if "removed_sessions" in exp and runner.removed_sessions != list(exp["removed_sessions"]):
        f.append(f"removed sessions {runner.removed_sessions}, "
                 f"expected {list(exp['removed_sessions'])}")
    return f


def run_scenario(path: Path | None, module: bytes, manifest: manifest_pb2.PluginManifest,
                 profile: Profile, sounds: list[str] | tuple[str, ...] = ()) -> Result:
    """Run the scenario at ``path`` on a board of ``profile``. ``None`` is the
    empty scenario, ``start``: the plugin starts, idles a second and stops."""
    if path is None:
        doc, root, name = {}, Path.cwd(), "start"
    else:
        try:
            doc = tomllib.loads(path.read_text())
        except tomllib.TOMLDecodeError as e:
            raise ScenarioError(f"{path}: {e}") from None
        root, name = path.parent, path.stem
    device_root = str(doc.get("device_root", "/head"))
    inputs = _inputs(doc, root, device_root)
    last = inputs[-1][0] if inputs else 0
    duration = int(doc.get("duration_ms", last // _NS_PER_MS + 1000)) * _NS_PER_MS
    recordings = doc.get("input", {}).get("recordings")
    result = Result(scenario=name, profile=profile, duration_ms=duration // _NS_PER_MS)

    runner = Runner(module, manifest, profile, sounds=sounds, device_root=device_root,
                    settings={k: str(v) for k, v in doc.get("settings", {}).items()},
                    recordings=root / recordings if recordings else None,
                    commands=[CommandRule(**c) for c in doc.get("command", [])],
                    http=[HttpStub(**{**h, "body": h.get("body", "").encode()})
                          for h in doc.get("http", [])],
                    speaker=bool(doc.get("speaker", True)))
    with runner:
        ran = False
        if runner.start():
            start = runner.clock_ns
            for at, topic, schema, payload in inputs:
                if not isinstance(payload, bytes):  # a button press: stamp it now
                    payload.timestamp.FromNanoseconds(start + at)
                    payload = payload.SerializeToString()
                runner.at(start + at, lambda t=topic, s=schema, p=payload, a=at:
                          runner.deliver(t, s, p, start + a))
            runner.run_until(start + duration)
            ran = runner.running
            if ran:
                runner.shutdown(1000)
        result.failures += _expectations(doc, runner, device_root, ran)
        if runner.host.errors:
            result.failures += [f"the emulated device failed:\n{e}" for e in runner.host.errors]
        c = result.counters = runner.counters()
        if c["traps"]:
            result.failures.append(runner.host.last_error)
        if c["events_dropped"] > int(doc.get("expect", {}).get("events_dropped", 0)):
            result.failures.append(f"{c['events_dropped']} event(s) dropped: the plugin fell "
                                   "behind its subscriptions")
        if c["log_lines_dropped"]:
            result.warnings.append(f"{c['log_lines_dropped']} log line(s) over the rate limit")
        ipms = profile.instructions_per_ms
        result.cpu_average_percent = 100.0 * c["instructions"] / ipms / max(
            1, result.duration_ms)
        window_ms = profile.limits.cpu_window_ms
        busiest = max(runner.window_instructions.values(), default=0)
        result.cpu_peak_window_percent = 100.0 * busiest / ipms / window_ms
        if result.cpu_peak_window_percent > profile.limits.cpu_budget_percent:
            result.failures.append(
                f"CPU {result.cpu_peak_window_percent:.1f} % of a core in its busiest "
                f"{window_ms} ms window, over the {profile.limits.cpu_budget_percent} % budget")
    return result


def _size(n: int) -> str:
    if n < 1024:
        return f"{n} bytes"
    return f"{n / 1024:.0f} KiB" if n < 10 * 1024 * 1024 else f"{n / 1048576:.1f} MiB"


def format_report(manifest: manifest_pb2.PluginManifest, results: list[Result]) -> str:
    """The per-board table ``visio-plugin build`` and ``test`` print."""
    profiles = list(dict.fromkeys(r.profile.name for r in results))
    worst = {}
    for name in profiles:
        rs = [r for r in results if r.profile.name == name]
        p = rs[0].profile
        worst[name] = {
            "instructions": f"{max(r.counters['max_instructions_per_call'] for r in rs):,}"
                            " max per event",
            "CPU (estimate)": f"{max(r.cpu_peak_window_percent for r in rs):.1f} % of "
                              f"{p.limits.cpu_budget_percent} %",
            "peak memory": f"{max(r.counters['peak_memory_kb'] for r in rs)} KiB of "
                           f"{manifest.resources.memory_kb} KiB",
            "/data": f"{_size(max(r.counters['storage_used_bytes'] for r in rs))} of "
                     f"{manifest.resources.storage_kb} KiB",
            "dropped, traps": f"{sum(r.counters['events_dropped'] for r in rs)}, "
                              f"{sum(r.counters['traps'] for r in rs)}",
        }
    rows = list(next(iter(worst.values())).keys()) if worst else []
    width = max([len(r) for r in rows] + [0]) + 2
    col = max([len(v) for w in worst.values() for v in w.values()] + [len(n) for n in profiles]) + 2
    out = [" " * width + "".join(n.ljust(col) for n in profiles)]
    for row in rows:
        out.append(row.ljust(width) + "".join(worst[n][row].ljust(col) for n in profiles))
    return "\n".join(line.rstrip() for line in out)
