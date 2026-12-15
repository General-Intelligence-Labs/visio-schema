# The plugin ABI

What a plugin module exports, the events it receives, the functions it
imports and what they return. ABI 0 is the preview: it may still change. ABI 1
is frozen once the preview's plugins and the examples are written against it,
and from then on is forever (see [Compatibility](#compatibility)).

The numbers live in [`plugin/abi.proto`](../../proto/visio_schema/v1/plugin/abi.proto);
the C declarations in `visio_plugin.h` (`visio_schema/plugin/sdk/include/`).
The SDK's tests check that the two agree.

## The module

A plugin is a WebAssembly **reactor** module, `wasm32-wasip1`, built with
`-mexec-model=reactor`. It imports module `visio` (below) and a WASI subset
([`environment.md`](environment.md)), and exports:

| Export | Signature | |
|---|---|---|
| `visio_abi_version` | `() -> i32` | The ABI it was built against; equal to the manifest's `abi_version`. The SDK's `visio_plugin.c` exports it |
| `visio_init` | `() -> i32` | Called once, after `_initialize`. 0 = running; anything else fails the start |
| `visio_event` | `(kind: i32, handle: i32, size: i32, value: i64)` | Called once per event, one at a time, never concurrently |
| `memory` | | Its linear memory, growing up to `resources.memory_kb` |
| `_initialize` | `()` | Optional; the C runtime's constructors, called before `visio_init` |

A module that exports `_start` (a command module) is refused. In C, include
`visio_plugin.h` and define `visio_init` and `visio_event`; the header gives
them their export names.

```c
#include "visio_plugin.h"

int32_t visio_init(void) {
    visio_logf(VISIO_LOG_INFO, "started");
    return 0;
}

void visio_event(int32_t kind, int32_t handle, int32_t size, int64_t value) {
    if (kind == VISIO_EVENT_MESSAGE) { /* ... */ }
}
```

## Events

`visio_event(kind, handle, size, value)`. `size` is the payload's length.
The payload is **pulled**: call `event_read(offset, buf, len)` during the call
to copy it where you like. An event you ignore costs no copy, and there is no
buffer to size. File reads do not go through it (WASI `read` writes straight
into your buffer), and file-range HTTP bodies and digests never enter the
plugin's memory at all.

| # | Kind | handle | payload | value |
|---|---|---|---|---|
| 1 | `EVENT_TOPIC` | topic handle | `TopicInfo` (topic, schema) | |
| 2 | `EVENT_MESSAGE` | topic handle | the message, encoded protobuf | capture time, ns |
| 3 | `EVENT_COMMAND_RESULT` | request id | `control.CommandResult` | |
| 4 | `EVENT_HTTP_HEAD` | request id | `HttpResponseHead` | |
| 5 | `EVENT_HTTP_BODY` | request id | the next response bytes | |
| 6 | `EVENT_HTTP_DONE` | request id | `HttpDone` | |
| 7 | `EVENT_TIMER` | timer id | | |
| 8 | `EVENT_CONFIG_CHANGED` | | | |
| 9 | `EVENT_SHUTDOWN` | | | ms left to save state |
| 10 | `EVENT_DIGEST_DONE` | request id | `DigestDone` | |

Rules:

- A topic's `EVENT_TOPIC` comes before its first `EVENT_MESSAGE`.
- A topic handle is the device's own id for the topic (the bus's stream id:
  16 and up, and on a rig's head often past 64). Keep a table of the handles
  you follow and look each one up; never index an array with it. The
  `visio-plugin test` runner hands out handles from 1000 so that mistake fails
  in your tests.
- An HTTP request gives `HEAD`, then `BODY`s, then `DONE`, which is always the
  last event for its id. A request that fails before a response gives `DONE`
  alone. `http_cancel` ends an id silently: no further events.
- Only `EVENT_MESSAGE` is ever dropped: when the queued messages exceed the
  board's queue budget, a new one is dropped and counted (`events_dropped`).
  Results, HTTP, digests, timers, settings and shutdown are never dropped.
- A periodic timer has at most one event queued: a plugin that falls behind
  skips periods instead of receiving a burst.
- Ignore kinds you do not know. Kinds are added, never changed.
- There is no device-state event: state is topics (`capture_state`,
  `system_health`, `button`; [`streams.md`](streams.md)).

## Imports

Module `visio`. Strings and messages are a pointer and a length into the
plugin's memory. Structured arguments are encoded protobuf from `abi.proto`
(`visio_pb.h` writes and reads them in a few lines). A negative return is an
[error code](#error-codes). Nothing blocks: requests return an id and complete
as events. A pointer or length outside the plugin's memory is `ERROR_INVALID`,
never a trap.

| Import | C | Returns | Errors |
|---|---|---|---|
| `event_read` | `int32_t visio_event_read(uint32_t offset, void *buf, uint32_t len)` | bytes copied; fewer at the end, 0 past it | `INVALID` outside `visio_event` |
| `output` | `int32_t visio_output(const char *name, uint32_t name_len, const char *schema, uint32_t schema_len)` | topic handle; the same name gives the same handle | `PERMISSION` no manifest output matches; `LIMIT` past the board's output count; `INVALID` a bad name |
| `publish` | `int32_t visio_publish(int32_t handle, const void *data, uint32_t len, int64_t capture_ns)` | 0 | `INVALID` unknown handle; `LIMIT` past the board's messages or bytes per second; `BUSY` the device is not taking messages as fast as they are sent |
| `command` | `int32_t visio_command(const void *command, uint32_t len)` | request id | `INVALID` not a `control.Command`; `LIMIT` past the board's commands per second, or too many await their answer; `BUSY` the device is not taking them as fast as they are sent |
| `http_request` | `int32_t visio_http_request(const void *request, uint32_t len)` | request id | `PERMISSION` the manifest has no `network`; `LIMIT` too many in flight; `INVALID` a bad request or fd; `BUSY` a revoked file |
| `http_cancel` | `int32_t visio_http_cancel(int32_t id)` | 0 | `INVALID` unknown id |
| `digest` | `int32_t visio_digest(const void *request, uint32_t len)` | request id | `INVALID`; `LIMIT`; `BUSY` a revoked file |
| `timer` | `int32_t visio_timer(uint32_t delay_ms, uint32_t period_ms)` | timer id | `LIMIT` too many timers. `period_ms` 0 = once |
| `timer_cancel` | `int32_t visio_timer_cancel(int32_t id)` | 0 | `INVALID` unknown id |
| `log` | `int32_t visio_log(int32_t level, const char *msg, uint32_t len)` | 0 | `INVALID` a level outside 1 to 5 (`foxglove.Log.Level`) |
| `play_sound` | `int32_t visio_play_sound(const char *name, uint32_t len)` | 0 | `INVALID` not one of the package's sounds; `LIMIT` too many wait to play; `UNSUPPORTED` no speaker |

- `publish`'s `capture_ns` is the capture time of the input the data came
  from, so derived data lines up with its sensor; 0 means now. What a plugin
  publishes costs the device outside the plugin's CPU budget (every client and
  the recording carry it), so each board allows so many messages and bytes a
  second ([`limits.md`](limits.md)); a refused message is not sent, and a
  message larger than the bytes per second never fits.
- `command` takes any command the phone app may send, with the same refusals.
  The runtime fills `command_id`, and `target_device` with its own device when
  empty. The device's answer, refusal included, is the `CommandResult`.
- `log` publishes on `/<device>/plugin/log` as `foxglove.Log`, rate-limited
  per second; stdout and stderr land there too ([`environment.md`](environment.md)).
- Request ids (commands, HTTP requests, digests) come from one counter and are
  never 0 or negative.

The SDK adds conveniences over these: `visio_event_read_all`, `visio_output_str`,
`visio_logf` (printf to the log) and `visio_play_sound_str`.

## Error codes

`ErrorCode` in `abi.proto`: what imports return, and `HttpDone.error` and
`DigestDone.error`. File calls use ordinary errno instead.

| | | |
|---|---|---|
| −1 | `ERROR_PERMISSION` | The manifest does not allow it |
| −2 | `ERROR_LIMIT` | A limit is reached: retry later or ask for less |
| −3 | `ERROR_INVALID` | A malformed argument or an unknown handle |
| −4 | `ERROR_OFFLINE` | No network |
| −5 | `ERROR_BUSY` | The device refuses it for now: a recording file revoked when a take started, or a publish or command the device has not caught up with |
| −6 | `ERROR_UNSUPPORTED` | This device lacks a required feature or a speaker |
| −7 | `ERROR_TIMEOUT` | The request's timeout passed |
| −8 | `ERROR_NETWORK` | Connection, TLS or protocol failure; see the message |
| −9 | `ERROR_IO` | A file could not be read; see the message |

## What stops a plugin

| | Counted as | Then |
|---|---|---|
| A trap: out-of-bounds access, `unreachable` (`abort()`), a stack overflow, a division by zero | `traps` | stopped; restarted with back-off |
| One call running past the board's instruction limit | `traps` | the same |
| `proc_exit`, `exit()` | | stopped, "the plugin exited with code N" |
| `visio_init` returning non-zero | | the start fails |
| Over the CPU budget | `cpu_pauses` | paused until its window ends; nothing is lost |

## Compatibility

- **The ABI is forever** from ABI 1: a plugin built for it runs on every
  firmware that supports it. An import's name, types and meaning never change
  and none is removed; new capabilities get new imports; structured arguments
  grow only by adding fields; event kinds are only added.
- **Must-understand features.** The manifest and each HTTP request list
  `required_features`; a device that does not know one refuses with
  `abi_unsupported` at install or `ERROR_UNSUPPORTED` at the request, instead
  of ignoring it.
- **Too new is refused at install**, not at run time: `abi_unsupported`.
- **Behaviour is contract too**: event order, what capture time means, limits
  as minimums that only rise.
- The SDK's source API (`visio_plugin.h`, `visio_pb.h`, `visio_sha256.h`)
  follows semver; the protos follow visio-schema's
  [versioning](../protocol/versioning.md).
