# HTTP and digests

A plugin with `network = true` makes HTTP(S) requests through the runtime.
There are no sockets ([`environment.md`](environment.md#absent)): the runtime
owns the connection, TLS and the bytes of any file the request sends, so none
of that is the plugin's CPU, and none of a file's bytes pass through its
memory.

## A request

`visio_http_request(bytes, len)` takes an encoded `HttpRequest`
([`plugin/abi.proto`](../../proto/visio_schema/v1/plugin/abi.proto)) and
returns its request id at once. The request then completes as events for that
id:

1. `EVENT_HTTP_HEAD`: an `HttpResponseHead`, the status and headers.
2. `EVENT_HTTP_BODY`, any number: the next response bytes. The next piece
   arrives after `visio_event` returns, so a slow plugin slows the download
   rather than losing it.
3. `EVENT_HTTP_DONE`: an `HttpDone`, always, and always last: `error`, the
   status, bytes sent and received, and the body's digests.

A request that fails before a response arrives (refused address, DNS, TLS, a
dropped connection, the timeout) has no head and no body, only its
`HttpDone` with `ERROR_NETWORK`, `ERROR_OFFLINE` or `ERROR_TIMEOUT` and a
message. `visio_http_cancel(id)` ends a request at once; no further event
arrives for that id, not even `HTTP_DONE`.

| `HttpRequest` field | |
|---|---|
| `method`, `url` | `http://` or `https://` only |
| `headers` | Sent as given; the runtime sets `Content-Length` to the body's total |
| `body` | Segments, in order: `data` (bytes in the request) or `file` (a range of a file the plugin has open) |
| `timeout_ms` | The whole request, connect to the last byte; 0 = the runtime's default |
| `follow_redirects` | To `http://` and `https://` only, resending the body |
| `required_features` | A runtime that does not know one refuses the request with `ERROR_UNSUPPORTED` |
| `body_digests` | Digests of the body as sent, returned in `HttpDone` |

`http_request` itself returns `ERROR_PERMISSION` without `network = true`,
`ERROR_LIMIT` past the board's requests in flight ([`limits.md`](limits.md)),
and `ERROR_INVALID` for a malformed request, a scheme other than HTTP(S) or a
file segment whose fd is not an open, readable file.

## File-range bodies

```c
int fd = open("/recordings/session_00012-1764921600/ego_0003.mcap", O_RDONLY);
struct stat st;
fstat(fd, &st);
/* HttpRequest.body = [ { file: { fd, offset: 0, length: st.st_size } } ] */
```

A `FileRange` names `length` bytes of an open file from `offset`, in `/data`
or `/recordings`. The runtime reads them natively while it sends, so a 1 GiB
part costs the plugin the same few thousand instructions as a 1 KiB one. The
file must stay open until the request's `HTTP_DONE`. A read error ends the
request with `ERROR_IO`; a recording file revoked mid-send ends it with
`ERROR_BUSY` ([`recordings.md`](recordings.md#revoked-files)).

## Digests

The checksums object stores compare uploads with, computed natively:

| `DigestAlgorithm` | Matches |
|---|---|
| `DIGEST_SHA256` | `x-amz-content-sha256`, SigV4 signed payloads |
| `DIGEST_MD5` | `Content-MD5`; a single PUT's `ETag` on S3, OSS and MinIO |
| `DIGEST_CRC32` | S3's `x-amz-checksum-crc32` |
| `DIGEST_CRC32C` | S3's `x-amz-checksum-crc32c`, GCS's `crc32c` in `x-goog-hash` |
| `DIGEST_CRC64_ECMA` | Aliyun OSS's `x-oss-hash-crc64ecma` |

A digest's `value` is big-endian bytes, as the stores print them: hex for an
ETag, base64 for the S3 and GCS checksum headers, and the CRC-64 as an
unsigned decimal for OSS.

Two ways to get one:

- **While sending:** `HttpRequest.body_digests`. `HttpDone.body_digests` holds
  them only when the whole body was sent, so checking the store's answer
  against them proves what arrived, with one read of the file.
- **Before sending:** `visio_digest(bytes, len)` with a `DigestRequest`
  (algorithms, and the same segments as a body) answers with
  `EVENT_DIGEST_DONE` and a `DigestDone`. For a header that must be sent
  ahead of the body, such as a signed `x-amz-content-sha256`. Digests in
  flight are limited per board.

The `recording_uploader` example does both: an unsigned PUT checked against
the store's checksum, and, when a store refuses unsigned payloads, a SHA-256
first and a signed PUT.

## On a device

These hold on every device; the host test runner answers from stubs instead
([`debugging.md`](debugging.md#test-scenarios)).

- **Refused addresses.** The device itself is not reachable from a plugin:
  loopback, the unspecified address and the device's own interface addresses.
  A request to one fails with `ERROR_NETWORK`. Everything else is reachable:
  the internet, the LAN, and a phone or computer on the device's access point
  or USB link.
- **TLS** verifies against the CA bundle the firmware ships, with the
  device's wall clock: a device with no network time may fail verification
  until it has one.
- **No network** (no Wi-Fi, no route) is `ERROR_OFFLINE`, so a plugin can
  wait for a link instead of backing off as from a failure.
- Requests go out on whatever route the device has; there is no proxy
  setting.
