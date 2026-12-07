# Visio device plugins

A plugin is a small program a user installs on a Visio device. It reads the
device's topics, publishes its own, sends the commands the phone app can send,
reads the card's recordings, makes HTTP requests, keeps files of its own, plays
its own sounds and, if it asks to, decides what the recording switch does.

It is one WebAssembly module in a `.vplugin` package. The device runs it in a
supervised process, interpreted, with the phone app's rights and nothing more.
A device holds at most one plugin. In a rig it runs on the head, never on a
limb; the head already sees the whole rig.

**What it is not.** A plugin is not firmware: it cannot reach hardware, the
card's file system, sockets or other processes, and it cannot do anything the
bus does not let the phone do. It is not real-time: the cameras, IMU and
recording never wait for it, and a plugin that falls behind loses messages, not
the device's data.

## Five minutes

Everything here is in this repository. A plugin is built from a visio-schema
checkout; you need `git`, Python 3.10+, CMake, a C/C++ compiler and
[`buf`](https://buf.build) (`npm install -g @bufbuild/buf`). The WebAssembly
toolchain is downloaded for you.

```bash
git submodule update --init third_party/nanopb third_party/foxglove-sdk \
    third_party/mcap third_party/wamr
make gen plugin-host                # in a visio-schema checkout: bindings and the host core
pip install -e python               # the SDK: visio-plugin, the C headers, the host runner
visio-plugin toolchain              # the pinned wasi-sdk, from its GitHub release, SHA-256 checked
visio-plugin new button_counter     # plugin.toml, main.c, tests/press.toml
visio-plugin build button_counter   # compile, check on every board, run the tests, package
visio-plugin install --serial /dev/ttyACM0 button_counter/build/*.vplugin
visio-plugin logs --serial /dev/ttyACM0
```

`build` compiles the plugin, checks it against every board's limits and runs
its test scenarios on the host, with the device's own plugin host core (the
same WebAssembly interpreter, ABI, event queue, files and meter). Anything a
device would refuse, any trap and any limit crossed fails the build, and the
package is written only when it passes. The report gives exact counters per
board:

```
                rv1106-ego           rv1126b-head
instructions    3,235 max per event  3,235 max per event
CPU (estimate)  0.0 % of 10 %        0.0 % of 75 %
peak memory     64 KiB of 256 KiB    64 KiB of 256 KiB
/data           2 bytes of 64 KiB    2 bytes of 64 KiB
dropped, traps  0, 0                 0, 0
```

## Lifecycle

```
NONE ──install──▶ STARTING ──visio_init() == 0──▶ RUNNING
                     ▲                              │ trap, exit, crash
                     └──────── BACKOFF ◀────────────┘
                                  │ crash loop
                                  ▼
                                FAILED        DISABLED     (by a client; kept across reboots)
                                              INCOMPATIBLE (a firmware that cannot run its ABI)
```

- **Install** sends the package in chunks and commits it ([`../protocol/plugins.md`](../protocol/plugins.md)).
  The device checks it against its limits and swaps it in. A package with the
  same id keeps the plugin's `/data` and settings; another id starts without
  them.
- **Run.** The plugin starts late in boot, after the capture pipeline.
  `visio_init()` runs once, then `visio_event()` once per event, one at a time.
- **Stop.** At shutdown, before an OTA reboot, and when disabled, removed or
  replaced: an `EVENT_SHUTDOWN` with the milliseconds left, then the process
  ends.

## The documents

| | |
|---|---|
| [`abi.md`](abi.md) | The exports, events, imports and error codes; the rules that keep plugins working across firmware |
| [`environment.md`](environment.md) | The WASI subset: `/data`, `/config`, stdout, clocks, what is absent |
| [`manifest.md`](manifest.md) | `plugin.toml`, field by field |
| [`package.md`](package.md) | The `.vplugin` file, sounds and custom schemas |
| [`limits.md`](limits.md) | Each board's budgets, and what happens at each limit |
| [`streams.md`](streams.md) | Reading and publishing topics, capture time, rigs |
| [`network.md`](network.md) | HTTP requests, file-range bodies, digests, TLS |
| [`recordings.md`](recordings.md) | `/recordings`: reading parts, uploading them, deleting a session |
| [`debugging.md`](debugging.md) | Tests, logs, counters, and the common traps |
| [`../protocol/plugins.md`](../protocol/plugins.md) | Installing and managing a plugin over the bus, for client authors |

## Examples

[`examples/plugin/`](../../examples/plugin/), each with host test scenarios
`visio-plugin build` runs:

- **`imu_motion`**: every IMU's angular rate and its still/moving
  transitions, in a custom proto carried in the package; daily counters in
  `/data`. nanopb, settings, custom schemas.
- **`record_gate`**: takes over the recording switch and records only when the
  device is worn; its own sounds say why not. Commands, sounds, `record_switch`.
- **`recording_uploader`**: every recording part to an S3-compatible bucket or
  a plain receiver, one whole-file PUT each, checked against the store's own
  checksum; SigV4 in the plugin, yields to recording, resumes from a ledger.
  HTTP, file-range bodies, digests, `/recordings`.

## The SDK

The SDK is part of the `visio-schema` package. In this preview it runs from a
checkout: the plugin host core (`libvisio_plugin_host`, `make plugin-host`)
and the nanopb bindings (`make gen`) are not in the published wheels yet.
`VISIO_PLUGIN_HOST_LIB` points at a core built elsewhere.

| | |
|---|---|
| `visio-plugin` | `new`, `toolchain`, `build`, `test`, `inspect`; `install`, `remove`, `enable`, `disable`, `configure`, `status`, `logs` over `--serial` or `--host` |
| `visio_plugin.h` | The ABI for C and C++: imports, the two exports, constants |
| `visio_pb.h` | A small protobuf writer and reader for the ABI's messages |
| `visio_sha256.h` | SHA-256 and HMAC-SHA256, for request signing |
| nanopb + bindings | visio-schema's messages, compiled in only where included |
| `visio_schema.plugin` | The host runner, scenarios, manifest and package tools, the device client, from Python |
