# Limits

Every number a plugin lives within, per board class. They are defined once, as
**limit profiles** in the SDK (`visio_schema/plugin/sdk/limits/<profile>.toml`):
`visio-plugin build` checks and tests every plugin against every profile, a
device runs the profile of its class, and it reports the profile's `[limits]`
as `PluginState.limits` (`visio-plugin status` shows them). A device's own
report is the final word.

These are starting values, to be confirmed by measurement on each board.

| | `rv1106-ego` | `rv1126b-head` | At the limit |
|---|---|---|---|
| Devices | RV1106 standalone egos | RV1126B heads, alone or with limbs | |
| `memory_kb` ceiling | 1 MiB | 16 MiB | `malloc` returns NULL; `memory.grow` fails |
| `/data` quota ceiling | 2 MiB | 64 MiB | writes are short, then `ENOSPC` |
| CPU | 10 % of a core per 10 s window | 75 % | paused until the window ends (`cpu_pauses`) |
| One call | 20 M instructions | 50 M | the call traps (`traps`) |
| Stack | 64 KiB | 128 KiB | a stack overflow traps |
| Package | 2 MiB | 2 MiB | `exceeds_limits` at install |
| Sounds, together | 256 KiB | 256 KiB | `exceeds_limits` at install |
| Settings, keys and values | 8 KiB | 8 KiB | `exceeds_limits` |
| Output topics | 16 | 32 | `output` returns `ERROR_LIMIT` |
| HTTP requests in flight | 2 | 8 | `ERROR_LIMIT` |
| Digests in flight | 2 | 4 | `ERROR_LIMIT` |
| Timers | 32 | 64 | `ERROR_LIMIT` |
| Files open at once | 16 | 32 | `EMFILE` |
| Queued messages | 256 KiB | 1 MiB | the message is dropped (`events_dropped`) |
| Log lines | 20 per second | 50 per second | the line is dropped |
| Messages published | 100 per second | 1,000 per second | `publish` returns `ERROR_LIMIT` |
| Bytes published | 64 KiB per second | 1 MiB per second | `publish` returns `ERROR_LIMIT` |
| Commands | 10 per second | 50 per second | `command` returns `ERROR_LIMIT` |

A queued message counts its payload plus 32 bytes. Only messages are ever
dropped; results, timers and the rest always arrive ([`abi.md`](abi.md#events)).

Per-second limits count from the first call in a one-second window. Publishing
and commands are limited apart from the CPU budget because neither costs the
plugin much: the device carries every message to its clients and into the
recording, and answers every command. On an RV1106 ego, 800 messages a second
of 1 KiB took 26 points of its one core from the capture daemon, and each
command costs it about 3 ms.

## CPU, measured exactly

The interpreter counts every instruction the plugin executes; nothing is
sampled. On a device the budget is the plugin process's CPU time per window.
On the host, `visio-plugin build` reports each board's estimate: the exact
instructions in the busiest window, divided by the board's measured
interpreter speed (`instructions_per_ms` in its profile), as a share of one
core. A scenario fails when that estimate passes the board's budget.

What a plugin hands the runtime is not its CPU: TLS, file streaming and
digests run natively in the runtime, outside the interpreter and its meter. An
uploader that sends a part as a file-range body spends the same few thousand
instructions on a 1 GiB part as on a 1 KiB one.
