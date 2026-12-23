# /recordings

The card's recordings, read-only, plus deleting a whole session. Every call
goes through the device's storage manager, with the phone's rules: a plugin
reads exactly what a phone could pull and deletes what a phone could delete.
The plugin's process has no permission on the card itself, so a file the
firmware opens for it is its only way to the card.

```
/recordings/
  session_00012-1764921600/      one directory per recorded session
    ego_0001.mcap                its parts
    ego_0002.mcap
    session.json                 the session's metadata
```

| Call | What the device does | The phone's equivalent |
|---|---|---|
| `opendir`, `readdir`, `stat` | Answers from the storage manager's index; no card I/O | `ListRecordings` |
| `open`, read-only | Opens the file under a lease, held while it is open | `OpenRecordingFile` (a pull), including reading a part while recording where the device allows it |
| `read`, `pread`, `lseek`, `fstat` | Read on that file, under the lease, with the pull's cache policy; read errors are reported to the storage manager | the pull's bytes |
| `close` | Releases the lease | the pull's end |
| `rmdir` of a session | Deletes the whole session, with the phone's checks | `DeleteRecording` |
| anything else that changes the card | Refused: `EROFS` | |

`ListRecordings` through `visio_command` adds what the directory does not
show: upload state, labels, the damaged flag.

## Errors

| errno | When |
|---|---|
| `EBUSY` | A recording holds the card (where pulls yield to it), the file is still being written, SD maintenance has not finished with the part, the session is recording or uploading, a format or re-arm owns the card, or the file was revoked. Retry later |
| `EACCES` | Deleting a protected session (encrypted parts, diagnostic files) |
| `ENOENT` | No such session or file |
| `ENODEV` | No card |
| `EIO` | A media error; the device counts it toward the card's health |
| `EROFS` | Any write, create, rename or unlink; `rmdir` of anything but a session |
| `EMFILE` | Past the board's open files ([`limits.md`](limits.md)) |

## Revoked files

When the storage manager ends a lease (a recording starts that pulls yield to,
the card is changed or formatted), the file is revoked: its reads fail with
`EBUSY`, and requests and digests streaming it end with `ERROR_BUSY`. Close it
and open it again later; nothing is lost but the attempt.

## Uploading

The pattern the `recording_uploader` example implements:

1. Watch `**/capture_state`; upload only while the device is idle, and
   `http_cancel` what is in flight when a recording starts.
2. List sessions with `opendir`; skip what the ledger in `/data` already
   records as done.
3. For each part: `open`, `fstat`, then one `http_request` with the whole file
   as a file-range body and the store's checksum in `body_digests`.
4. On `HTTP_DONE`: compare the digest with the checksum the store answered;
   append the part to the ledger, `fsync` it, `close` the file.
5. Once every part of a session is confirmed, `rmdir` the session if the user
   enabled deleting.

The ledger is what makes it resumable: a plugin restarted, disabled or
replaced by a newer version of itself keeps `/data`, rereads its ledger and
sends only what is missing.

## Deleting a session

`rmdir("/recordings/session_00012-1764921600")` deletes the session and every
file in it, as `DeleteRecording` does; the device only ever deletes whole
sessions. It fails with `EBUSY` while the session is recording or
uploading, and with `EACCES` for a protected one. Deleting is
always the plugin's explicit choice; nothing deletes a session after an
upload on its own.
