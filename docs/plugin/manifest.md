# plugin.toml

A plugin project is a directory with a `plugin.toml`. `visio-plugin build`
turns it into the package's `PluginManifest`
([`plugin/manifest.proto`](../../proto/visio_schema/v1/plugin/manifest.proto))
and compiles the module from its `[build]` table. The device enforces every
manifest field, and a client shows them to the user before install.

```toml
id = "com.example.record-gate"
name = "Record gate"
version = "1.0.0"
author = "Example Robotics"
description = "Starts recording only while the device is worn."
abi_version = 0
network = false
record_switch = true
required_features = []

[resources]
memory_kb = 256
storage_kb = 64

[[subscribe]]
topic = "**/button"

[[subscribe]]
topic = "**/imu/*/quat"
max_rate_hz = 25

[[outputs]]
topic = "gate/events"
schema_name = "com.example.GateEvent"   # one of the plugin's own protos

[[settings]]
key = "worn_window_s"
label = "Worn if it moved within (s)"
type = "number"
default = "5"
description = "How recently the IMU must have moved."

[sounds]
not_worn = "sounds/not_worn.wav"

[build]
sources = ["main.c"]
protos = ["gate.proto"]
```

## The manifest

A length in characters counts Unicode code points, not bytes: a name of 64
Chinese characters fits as one of 64 Latin ones does. Text must be UTF-8.
(Setting keys and values are still counted in bytes against
`max_config_bytes`, which sizes what the device stores.)

| Key | Rules | Means |
|---|---|---|
| `id` | reverse-DNS: two or more labels of `[a-z0-9-]` joined by `.`, at most 64 characters | Packages with the same id are versions of one plugin: replacing one keeps its `/data` and settings |
| `name` | 1 to 64 characters | Shown to users |
| `version` | a semantic version | |
| `author` | at most 64 characters | |
| `description` | at most 512 characters | |
| `abi_version` | one the device runs | The ABI the module was built against; equal to its `visio_abi_version` export |
| `network` | | It makes HTTP(S) requests; without it `http_request` is `ERROR_PERMISSION` |
| `record_switch` | | It decides what the recording switch does ([`streams.md`](streams.md#the-recording-switch)) |
| `required_features` | each one the device lists in `PluginLimits.features` | What it cannot run without beyond its ABI; a device lacking one refuses the package |
| `resources.memory_kb` | at least 64; at most the board's limit | The linear memory it may grow to. The build sets the module's maximum memory from it |
| `resources.storage_kb` | at most the board's limit | Its `/data` quota |

### `[[subscribe]]`

| Key | |
|---|---|
| `topic` | A glob over the fully qualified topic: `*` is one segment, `**` zero or more. `**/button` matches `/head/button` and a limb's `/gripper_l/button` |
| `max_rate_hz` | At most this many messages per second per topic; 0 = every message. Ignored for camera video |

### `[[outputs]]`

| Key | |
|---|---|
| `topic` | A path below `/<device>/plugin/`: segments of `[a-z0-9_]`, at most 64 characters. A `*` segment stands for one segment the plugin names at run time: `*/angular_rate` allows `head/angular_rate` and `gripper_l/angular_rate` |
| `schema_name` | The payload's type: from visio-schema, foxglove, or one of the plugin's own `protos` |

### `[[settings]]`

A form a client builds for the user. Each setting is a file under `/config`.

| Key | |
|---|---|
| `key` | `[a-z0-9_]`, at most 32 characters |
| `label` | at most 64 characters; defaults to the key |
| `type` | `string` (default), `url`, `number` or `bool` (`"true"` / `"false"`) |
| `secret` | write-only: the device never sends the value back |
| `default` | the value until a client sets one |
| `description` | at most 256 characters |

All keys and default values together count against the board's
`max_config_bytes`.

### `[sounds]`

`name = "path.wav"`: names of `[a-z0-9_]`, at most 32 characters; each a WAV of
16 kHz mono 16-bit PCM ([`package.md`](package.md#sounds)).

## `[build]`

How `visio-plugin build` compiles the module, with the pinned wasi-sdk's clang
called directly: no CMake, no Makefile.

| Key | Default | |
|---|---|---|
| `sources` | `["main.c"]` | C or C++ sources (`.cc`, `.cpp`, `.cxx` switch to `clang++`, without exceptions) |
| `include_dirs` | `[]` | |
| `defines` | `[]` | `NAME` or `NAME=value` |
| `cflags` | `[]` | Extra compiler flags, after the SDK's |
| `nanopb` | `true` | Compile nanopb and visio-schema's bindings in. Only the bindings the sources include, directly or through other bindings, are compiled |
| `protos` | `[]` | The plugin's own `.proto` files: nanopb bindings (when `nanopb`) and their descriptors in the package. A `<name>.options` file beside one is nanopb's options for it |
| `stack_kb` | 32 | The module's stack |
| `profiles` | every profile | The board limit profiles to check and test against |

The SDK's flags: `--target=wasm32-wasip1 -mexec-model=reactor -O2
-DPB_ENABLE_MALLOC -DNDEBUG`, linked with `--gc-sections --strip-all`, the
stack size and `--max-memory` from `memory_kb`. The SDK's own C sources are
always linked; what the plugin does not call is dropped.

Test scenarios are `tests/*.toml` ([`debugging.md`](debugging.md#test-scenarios)).
