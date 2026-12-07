# The plugin's environment

A plugin is a `wasm32-wasip1` program. It sees a WASI subset: three
directories, stdout and stderr, two clocks and randomness. C stdio,
`opendir` and Rust's `std::fs` work unchanged. Everything else a program
might reach for is absent, and says so with an errno rather than a trap.

## Directories

| Preopen | Access | What it is |
|---|---|---|
| `/data` | read-write | The plugin's own files, on the device's flash (not the card). Its quota is `resources.storage_kb`. Kept when a package with the same id replaces it; deleted with the plugin |
| `/config` | read-only | One file per manifest setting, named by its key, holding its value. Rewritten when a client configures the plugin, followed by `EVENT_CONFIG_CHANGED` |
| `/recordings` | read-only, plus deleting a session | The card's recordings, through the device's storage manager: [`recordings.md`](recordings.md) |

Paths resolve inside these three only:

- A path is relative to one of them; wasi-libc maps `/data/x` to the `/data`
  preopen for you. An absolute path outside them (`/etc/passwd`) fails.
- `..` is resolved by name, and may not climb above the directory it starts
  in: `/data/../config/x` is `ENOTCAPABLE`.
- Symlinks are never followed, and a plugin cannot make one.
- Devices, FIFOs and sockets in `/data` cannot be opened (`EACCES`).

### `/data` and its quota

The quota counts the bytes of every regular file under `/data`, plus 4 KiB for
each file and directory (the flash spends at least a block on each). A write
that would go past it is short, then `ENOSPC`; so are `ftruncate` and
`posix_fallocate` that would grow past it, and creating a file or directory
with less than 4 KiB left. Deleting files frees quota at once.
`fsync` makes a write durable; write a new file and `rename` it over the old
one to replace a file atomically.

Files open at once are limited per board ([`limits.md`](limits.md)); past it,
`open` fails with `EMFILE`.

### `/config`

```c
char url[256] = "";
FILE *f = fopen("/config/endpoint", "r");
if (f) { fread(url, 1, sizeof url - 1, f); fclose(f); }
```

A setting a client never set holds its manifest default. A secret's file holds
its value; the device never sends a secret back to a client. Writes fail with
`EROFS`.

## stdout and stderr

Both go to the plugin's log, `/<device>/plugin/log`: stdout at `INFO`, stderr
at `WARNING`. They are line-buffered, a line is at most 4096 bytes, and lines
count against the log's rate limit like `visio_log`. stdin is empty.

## Clocks

| Clock | Is |
|---|---|
| `CLOCK_MONOTONIC` | The device's capture clock, the clock of `EVENT_MESSAGE`'s capture time and `publish`'s `capture_ns` |
| `CLOCK_REALTIME` | Wall time, as the device knows it. A device without network time may be far off; do not sign requests with it blindly |
| others | `ENOTSUP` |

## Absent

| | |
|---|---|
| Sockets | `EACCES`: use `http_request` ([`network.md`](network.md)) |
| `poll_oneoff`, and with it `sleep` and `nanosleep` | `ENOTSUP`: a plugin never blocks; use `timer` |
| Arguments and environment variables | empty |
| `path_readlink`, symlinks | `EINVAL` / refused |
| Threads, `fork`, signals | not in `wasm32-wasip1` |
| Any other path, any temporary directory | absent: use `/data` |

`random_get` (and with it `getentropy` and `arc4random`) reads the device's
kernel random source. `proc_exit` stops the plugin ([`abi.md`](abi.md)).
