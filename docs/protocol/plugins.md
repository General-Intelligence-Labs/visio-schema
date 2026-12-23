# Plugins — the install and management contract

How a client installs, configures and watches a device's plugin: the
`PluginCommand` actions on the Command stream, their errors, and the
`PluginState` a device reports. What a plugin is and what it may do is
[`../plugin/`](../plugin/README.md); the package it installs is
[`../plugin/package.md`](../plugin/package.md).
`visio_schema.plugin.device.PluginClient` is the reference client, and the
`visio-plugin` command drives it.

Messages: [`control/plugin.proto`](../../proto/visio_schema/v1/control/plugin.proto).

## 1. Where it rides

```
client → device   Command.plugin = 58               PluginCommand
device → client   /<device>/command_result          CommandResult (ok, error_code, payload)
                  GetState → DeviceState.plugin = 60  PluginState
```

`PluginCommand` is an ordinary `Command` body: it travels the Command stream,
carries a `command_id` its `CommandResult` echoes, and reaches a device behind
a head by `target_device`, as every command does. Any client that may send
commands may send it, the plugin itself included.

**One plugin per device, on the head.** A device holds at most one plugin. On
a rig it runs on the head, never on a limb; a device without plugin support
answers every `PluginCommand` with `unsupported` and leaves
`DeviceState.plugin` unset.

## 2. Actions

| Action | Fields | Answer | While recording |
|---|---|---|---|
| `BEGIN` (1) | `total_bytes` ≤ `max_package_bytes`; `sha256` (32 bytes) | ack | refused |
| `WRITE` (2) | `offset` = bytes accepted so far; `data` ≤ `max_chunk_bytes`, never above 4096 | ack | refused; staged bytes kept |
| `COMMIT` (3) | | `state` | refused |
| `CANCEL` (4) | | ack | accepted |
| `REMOVE` (5) | | `state` | refused |
| `ENABLE` (6) | | `state` | refused |
| `DISABLE` (7) | | `state` | accepted |
| `CONFIGURE` (8) | `settings` | `state` | accepted |
| `DESCRIBE` (9) | | `plugin_description` | accepted |

"ack" is a `CommandResult` with `ok` and no payload; `state` is a fresh
`DeviceState` in `CommandResult.state`; `plugin_description` is
`CommandResult.plugin_description = 17`.

### Install

1. `GetState`; read `PluginState.limits` and `max_chunk_bytes`. A client
   SHOULD check the package against the limits before sending it
   (`visio_schema.plugin.package.limit_problems` does).
2. `BEGIN` with the package's size and SHA-256. It discards any transfer
   staged before.
3. `WRITE`s covering the package in order. `offset` MUST equal the bytes
   accepted so far (`bad_offset` otherwise); `data` is at most
   `max_chunk_bytes`, which the device sets for the link the answer travels
   on, and never more than 4096.
4. `COMMIT`. The device verifies the digest, validates the package against
   its limits (the checks of [`../plugin/package.md`](../plugin/package.md#what-a-device-checks-at-install)),
   replaces any installed plugin and starts it unless it is disabled.

A package with the **same manifest id** as the installed one keeps the
plugin's `/data` and settings (a setting the new manifest no longer declares
is dropped; a new one starts at its default). A different id starts without
either. A package that installs but fails to start stays installed, in
`STATUS_FAILED`, with the reason in `last_error`.

**Recording.** `BEGIN`, `WRITE`, `COMMIT`, `REMOVE` and `ENABLE` are refused
while the device records, with `busy_recording`. A transfer's staged bytes are
kept, so a client resumes at `PluginState.staged_bytes` once the device is
idle.

**One transfer at a time.** A transfer belongs to the link whose `BEGIN` or
`WRITE` it last accepted. For 5 s after that, `BEGIN` and `CANCEL` from any
other link are refused with `busy`, so two clients cannot discard each other's
bytes; retry once it ends. A `WRITE` at `staged_bytes` is never refused for
this, which is how a client that reconnected resumes, and its link then owns
the transfer.

### Configure

`CONFIGURE` sets values for settings the manifest declares: at most 8 entries
per command, a key of at most 32 bytes, a value of at most 512. The listed keys
change together; the others keep their values. All keys and values together
are at most `max_config_bytes` (`exceeds_limits`). The plugin sees the new
files under `/config` and gets `EVENT_CONFIG_CHANGED`.

A secret's value is never sent back: `DESCRIBE` returns it empty, with
`secret_set` when it has one.

### Remove, enable, disable

`REMOVE` stops the plugin and deletes it, its `/data` and its settings.
`DISABLE` stops it and keeps it stopped across reboots; `ENABLE` starts it
again. Disabling a plugin that owns the recording switch hands the switch back
to the device at once.

## 3. Errors

`CommandResult.ok` is false and `error_code` is one of:

| `error_code` | |
|---|---|
| `unsupported` | The device has no plugin support |
| `busy_recording` | Refused while recording (§2) |
| `busy` | `BEGIN` or `CANCEL` while another link's transfer is in progress (§2) |
| `no_transfer` | `WRITE` or `COMMIT` without a `BEGIN` |
| `bad_offset` | `WRITE`'s offset is not the bytes accepted so far; `staged_bytes` says where to continue |
| `digest_mismatch` | `COMMIT`: the staged bytes do not match `BEGIN`'s SHA-256; the transfer is discarded |
| `invalid_package` | Not a package, or its manifest or module breaks a rule; `error_message` says which |
| `abi_unsupported` | Its `abi_version` or a `required_features` entry is one this firmware does not run |
| `exceeds_limits` | It does not fit `PluginLimits`, or `CONFIGURE` would pass `max_config_bytes`; `error_message` says which |
| `no_plugin` | `REMOVE`, `ENABLE`, `DISABLE`, `CONFIGURE` or `DESCRIBE` with nothing installed |
| `unknown_setting` | `CONFIGURE` names a key the manifest does not declare; nothing changes |

## 4. State

`DeviceState.plugin` (`GetState`, and every `state` answer). Absent: no plugin
support.

| `PluginState` | |
|---|---|
| `status` | `NONE`, `DISABLED`, `STARTING`, `RUNNING`, `BACKOFF` (stopped unexpectedly; restarts after a delay), `FAILED` (will not run again as it is), `INCOMPATIBLE` (installed, but this firmware cannot run it) |
| `id`, `name`, `version`, `abi_version` | From the installed manifest; empty under `NONE` |
| `last_error` | Why it last stopped or was refused |
| `restarts` | Since install or boot |
| `max_chunk_bytes` | The largest `WRITE` the link this answer travels on accepts; at most 4096 |
| `staged_bytes` | Bytes accepted by the transfer in progress; 0 with none |
| `limits` | `PluginLimits` |
| `counters` | `PluginCounters` |

| `PluginLimits` | |
|---|---|
| `abi_versions`, `features` | What this firmware runs and understands |
| `max_package_bytes` | |
| `max_memory_kb`, `max_storage_kb` | Ceilings for the manifest's `resources` |
| `cpu_budget_percent`, `cpu_window_ms` | The CPU a plugin may use: this share of one core, per window |
| `max_http_in_flight`, `max_output_topics` | |
| `max_config_bytes`, `max_sound_bytes` | All settings together; all sounds together |

`PluginLimits` only rise for a given ABI version: a package that fits a
firmware fits its successors.

| `PluginCounters` | Since install or boot, whichever is later |
|---|---|
| `cpu_ms` | CPU time the plugin's process used |
| `peak_memory_kb` | The plugin process's peak resident memory |
| `storage_used_kb` | In `/data`, now |
| `messages_published` | |
| `http_bytes_sent`, `http_bytes_received` | Request and response bodies |
| `events_dropped` | Messages its queue had no room for |
| `traps` | Calls ended by a fault or the instruction limit |
| `cpu_pauses` | Windows cut short by the CPU budget |

## 5. Compatibility

These messages grow only by adding fields, under `make breaking`. A new
action is added with a new number; a device that does not know one answers
`unsupported`. A client MUST treat an unknown `status` as not running and an
unknown `error_code` as a refusal, and show `error_message`.
