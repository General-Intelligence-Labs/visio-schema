# Testing and debugging

A plugin is tested on the host before it reaches a device, then watched on
the device through its log, its state and its counters.

## On the host

`visio-plugin build` runs the plugin in the SDK's emulated device, once per
board limit profile, and writes the package only when every check and
scenario passes. `visio-plugin test` runs the same scenarios without writing
a package.

The emulated device is the device's own runtime core (the same WAMR
interpreter, instruction meter, ABI and WASI layer, in
`libvisio_plugin_host`), with the device's services faked:

| | On a device | On the host |
|---|---|---|
| The module, imports, WASI, limits | the runtime | the same runtime core |
| Topics in | the bus | the scenario's MCAP, buttons and messages, on a simulated capture clock |
| Commands | the device | answered `ok`, or as the scenario's `[[command]]` rules say |
| `/data`, `/config` | the device's flash | a temporary directory with the same quota; the manifest's defaults, then the scenario's `[settings]` |
| `/recordings` | the card, through the storage manager | the scenario's directory of sessions, copied |
| HTTP | the network | the scenario's `[[http]]` stubs; never the network |
| Topics out, sounds, log | the bus, the speaker | captured for the expectations and the report |

Time is simulated: a scenario of a minute runs in milliseconds, and the
same scenario gives the same result every run.

### Test scenarios

`tests/*.toml` in the project. With none, the build checks only that the
plugin starts, idles a second and stops cleanly.

```toml
description = "refuses to record when still"
duration_ms = 5000                  # default: the last input + 1 s
device_root = "/head"               # the device's topic root (default)
speaker = true                      # false: play_sound is ERROR_UNSUPPORTED

[settings]                          # /config, over the manifest's defaults
worn_window_s = "3"

[input]
mcap = "fixtures/desk_still.mcap"   # replayed on its capture clock
recordings = "fixtures/recordings"  # /recordings: a directory of sessions

[[input.button]]                    # a ButtonEvent on /<device>/button
at_ms = 2000
id = "recording_start"
pressed = true                      # default

[[input.message]]                   # any message, from protobuf JSON
at_ms = 100
topic = "/head/capture_state"
schema = "visio_schema.v1.sensor.CaptureState"
value = { state = "STATE_RECORDING" }

[[command]]                         # how the fake device answers; first match wins
command = "start_recording"         # the Command body's field name, or "*"
ok = false
error_code = "busy_recording"
error_message = ""
latency_ms = 1

[[http]]                            # HTTP stubs; first match wins
method = "PUT"                      # globs
url = "https://bucket.example.com/*"
status = 200
headers = { ETag = '"9e107d9d372bb6826bd81d3542a419d6"' }
body = ""
latency_ms = 1
times = 1                           # answers this many, then the next match; 0 = always
# error = -8                        # fail with an ErrorCode instead
# error_message = "tls: certificate verify failed"

[expect]
sounds = ["not_worn"]               # exactly these, in order
commands = []                       # Command body names, exactly, in order
published = { motion = 1 }          # at least N messages per output name
logs = ["still"]                    # each a substring of some log line
logs_absent = ["moving"]            # each a substring of no log line
http = ["PUT https://bucket.example.com/*"]   # exactly these requests, globs
data_files = ["counters.json"]      # left in /data
removed_sessions = []               # sessions rmdir'd from /recordings
state = "running"                   # at the end; or "stopped"
events_dropped = 0                  # how many dropped messages are fine
```

An expectation left out is not checked. A request that no stub matches fails
with `ERROR_NETWORK` ("no HTTP stub for …"), as an unreachable server would.
A stub's `body` is the response body; its `headers`, the response headers.
Each request the plugin made is recorded with its headers and body, so the
Python API can check a signature (the uploader example's tests do).

Beyond its expectations, a scenario fails on any limit crossed on any
profile: a trap, a dropped message beyond `events_dropped`, or a CPU window
over the board's budget. Log lines over the rate limit are a warning.

Fixtures are ordinary files: an MCAP recorded on a device, or one written
with `visio_schema.McapWriter` (the `imu_motion` example generates its own);
a recordings directory is sessions of parts, as on a card.

### The report

```
ok   rv1106-ego    not_worn
ok   rv1106-ego    worn
...
                rv1106-ego           rv1126b-head
instructions    2,571 max per event  2,571 max per event
CPU (estimate)  0.0 % of 10 %        0.0 % of 75 %
peak memory     64 KiB of 256 KiB    64 KiB of 256 KiB
/data           0 bytes of 4 KiB     0 bytes of 4 KiB
dropped, traps  0, 0                 0, 0
```

Every number is an exact counter, never a sample. The CPU line is an
estimate: the exact instructions in the busiest window, at each board's
measured interpreter speed ([`limits.md`](limits.md#cpu-measured-exactly)).
The worst of all scenarios is shown.

### From Python

`visio_schema.plugin.runner.Runner` is the emulated device, and
`visio_schema.plugin.scenario.run_scenario` runs one scenario file; pytest
can drive either for what a scenario cannot say. Both are internal
submodules: useful, but outside the package's stability guarantee.

## On a device

```bash
visio-plugin status --host 10.23.50.2      # or --serial /dev/ttyACM0
visio-plugin logs --host 10.23.50.2
```

`status` prints the plugin's state, its last error, its counters and its
settings (secrets as `(set)`). `logs` follows `/<device>/plugin/log`: the
plugin's `visio_log` lines, with stdout at `INFO` and stderr at `WARNING`.
Foxglove shows the same topic, and a recording holds it. Why a plugin last
stopped (a trap, an exit code, a refused start) is `status`'s last error.

| State | Means |
|---|---|
| `none` | No plugin installed |
| `disabled` | Installed, not running; `enable` starts it |
| `starting` | `visio_init` has not returned yet |
| `running` | |
| `backoff` | It stopped unexpectedly; it restarts after a delay that grows with each restart |
| `failed` | It will not run again as it is: `last_error` says why. Install a fixed version |
| `incompatible` | This firmware cannot run it, e.g. after an update dropped its ABI |

The counters ([`PluginCounters`](../protocol/plugins.md#4-state)) count since
install or boot: CPU time, peak memory, `/data` used, messages published,
HTTP bytes, dropped messages, traps and CPU pauses.

## Common traps

| Symptom | Cause |
|---|---|
| `trap: instruction limit exceeded` | One call ran past the board's instructions per call: a loop that never ends, or work that belongs in pieces across timer events |
| `trap: out of bounds memory access` | A bad pointer, or reading past a buffer |
| `trap: unreachable` | `abort()`, a failed `assert`, or `__builtin_trap` |
| `malloc` returns NULL | `memory_kb` is too small for what it holds, or it leaks |
| `N event(s) dropped` | It falls behind its subscriptions: lower `max_rate_hz`, subscribe to less, or do less per message |
| CPU over budget | Too much work per message; on an RV1106 the budget is 10 % of a core |
| Nothing arrives | No subscription matches the topic (`**` matches across segments, `*` one), or the topic's message is decoded as the wrong schema |
| Timestamps disagree with the recording | `publish` was given 0 (now) instead of the input's capture time |
| A request fails only on the device | A refused address (the device itself), TLS against a device without network time, or no network (`ERROR_OFFLINE`) ([`network.md`](network.md#on-a-device)) |
| `EBUSY` from `/recordings` | A recording holds the card; retry after it stops ([`recordings.md`](recordings.md#errors)) |
