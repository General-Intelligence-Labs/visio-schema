# Changelog

All notable wire-contract changes to `visio-schema`. Versioning follows
[`docs/protocol/versioning.md`](docs/protocol/versioning.md). Pre-1.0, breaking changes
bump the MINOR version.

## Unreleased

### Ingest API: request ids in upload reports

An upload report event (`docs/protocol/ingest-api.md` §4.7) gains an optional
`request_id`: the id the server gave the failed request (`cf-ray` on Cloudflare
R2, `x-amz-request-id` on S3, and so on), which is what a store's support needs
to investigate a failure. Optional: older rigs omit it, older services ignore it.

### SetAutoTime — set the clock from the internet

`Command.set_auto_time` (tag 60) switches a device's automatic time on or off:
with internet access, it asks public time servers for UTC once per boot and sets
its wall clock, waiting for a running recording to end. Persisted device-side,
default on. `DeviceState.auto_time`
(field 62) reports it; `UNSUPPORTED` means the device has no internet access of
its own or predates the switch. `SetTime` is unchanged, and the last one to set
the clock wins. Additive.

### SetMaxExposure — a per-unit cap on exposure time

`Command.set_max_exposure` (tag 61) caps every camera's exposure at
`max_exposure_us` microseconds (0 = no cap, else 100–1 000 000), so fast motion
stays sharp; past the cap the AE raises gain instead, so a dim scene gets
noisier and then darker. Persisted device-side and applied live.
`DeviceState.max_exposure_us` (field 63, explicit presence) reports the cap in
force; its absence means the device cannot run the setting or predates it.

The cap and `SetAntiFlicker` are mutually exclusive, enforced by the device:
the last one set wins. A non-zero cap switches anti-flicker OFF, and
`SetAntiFlicker` 50/60 Hz removes the cap. The two share one camera apply, so
`anti_flicker_pending` (field 43) now covers a pending cap too. Additive; no
existing field changes meaning.

### Fan speed telemetry

Add optional `SystemHealth.fan_rpm` telemetry. A present zero is a valid
tachometer reading.

### Ingest API: CRC-64/NVME for Cloudflare R2

[R2 file declarations](docs/protocol/ingest-api-r2.md) now support
`crc64nvme` without `md5` for recordings and `session.json`, including
single PUTs. Services must support this format before clients use it.

- Verify size and full-object CRC-64/NVME for files that declare it.
  A multipart `ETag` is not a file checksum.
- A recording file with `crc64nvme` appends `:CRC64NVME:<crc64nvme>` to
  its `content_digest` line. Keep the MD5 field empty when omitted.
  Existing receipts and the rules for other stores remain valid.
- R2 credentials require object read and write access within the assigned
  folder ([Ingest API](docs/protocol/ingest-api.md) §4.4).
- `visio_schema.ingest.ManifestEntry` gains `crc64nvme`. The C++ codec's
  `wire/codec/crc64.hpp` gains `Crc64NvmeUpdate` beside `Crc64EcmaUpdate`.

### Plugins (ABI 0, preview)

A device can run one user-installed WebAssembly plugin, with the phone app's
rights: it reads topics, publishes its own, sends commands, makes HTTP(S)
requests, reads and deletes recordings, plays its own sounds and may own the
recording switch.

- Wire: `control/plugin.proto` with `PluginCommand` (`Command.plugin`, tag 58:
  install by BEGIN / WRITE / COMMIT, remove, enable, disable, configure,
  describe), `PluginState` with its limits and counters
  (`DeviceState.plugin`, tag 60) and `PluginDescription`
  (`CommandResult.plugin_description`, tag 17). Older firmware omits
  `DeviceState.plugin`, which is how a client tells it has no plugin
  support; older clients ignore all of it. See
  [docs/protocol/plugins.md](docs/protocol/plugins.md).
- The plugin ABI: `plugin/abi.proto` (events, error codes, HTTP, digests) and
  `plugin/manifest.proto` (the manifest and the `.vplugin` package). ABI 0 is
  a preview and may still change; ABI 1 will be frozen.
- The plugin SDK in the Python package (`visio_schema.plugin`): the
  `visio-plugin` command (`new`, `toolchain`, `build`, `test`, `inspect`, and
  `status` / `install` / `remove` / `enable` / `disable` / `configure` /
  `logs` against a device), the C headers (`visio_plugin.h`, `visio_pb.h`,
  `visio_sha256.h`), the board limit profiles, and the host test runner that
  checks and tests every plugin per board at build time.
- `libvisio_plugin_host` (`cpp/src/plugin`, `make plugin-host`): the plugin
  runtime core, on WAMR 2.4.6 with an exact instruction meter, shared by the
  device firmware and the host test runner. Not yet in the published wheels:
  build it from a checkout.
- Three examples under `examples/plugin/`: `imu_motion`, `record_gate`,
  `recording_uploader`.

Docs: [docs/plugin/](docs/plugin/README.md).

### Ingest API: optional upload reports

Add `POST /v1/uploads/{upload_id}/report` to the Ingest API
([`docs/protocol/ingest-api.md`](docs/protocol/ingest-api.md) §4.7): a rig
holding an upload reports every 60 seconds while it has a backlog, after each
failed or interrupted attempt, and once when it has caught up. It reports state
and reason, progress, attempt counts, the Wi-Fi link, live-stream viewers, and
its last 32 failures. Optional on both sides and advisory: the rig ignores the
reply and stops reporting to a service that answers `404`, `405` or `501`; the
service must not let a report change an upload. Existing services and rigs are
unaffected.

### Required-devices gate

Add `SetRequiredDevices` (Command tag 56) and `control/required_devices.proto`:
a head-stored list of devices that must be attached and ready before a
recording starts. `DeviceState.required_devices` (57) echoes it, and its
presence says the firmware supports the gate. `CaptureState.requirements` (11)
and `requirements_met` (12) report each entry live, and `CaptureState.members`
(13) lists every attached member the gate can name. A refused start answers
`required_devices_missing`. The settings QR takes an optional
`required_devices` list. Older firmware and clients ignore all of it. See
[docs/protocol/required_devices.md](docs/protocol/required_devices.md).

### Head-local tactile gloves

A head publishes a USB tactile glove under `/glove_<side>/tactile/0` with an
`APPROXIMATE` layout. `visio-display` now draws APPROXIMATE and MEASURED tactile
layouts at their own coordinates instead of reshaping them as a JQ grid. No
message changes.

### SD startup and insertion status

Add optional `DeviceState.sd_card_status` (tag 56), reporting storage phase,
check outcome, diagnostic reason and elapsed phase time. A mounted card may
retain a failed or incomplete check warning: existing best-effort recording
policy is unchanged. Older firmware omits the message; older clients ignore it.

`SdCardStatus.phase_expected_s` (5) and `phase_limit_s` (6), both in seconds,
say when an active check or repair should finish: the device's estimate from
what it measured on this card, and the limit after which it stops waiting.
Both are 0 when unknown or no phase is active; 0 never means finished. Older
firmware omits them; older clients ignore them.

### Image-based hand estimates

Add `HandPoseFrame` on `/camera/<index>/hand_pose` for bounded left/right image
keypoints, normalized 3D joints and MANO parameters. Existing ImageAnnotations
carry combined boxes and bones; both retain the source image capture timestamp.
CameraFrameInfo remains the exposure-time source. No new command is added.

### Reuse ordinary camera calibration artifacts

Field calibration uses the existing `SetCalibration.extrinsics` artifact and
`foxglove.FrameTransform` reports. Target detection, print confirmation,
validation evidence and multi-camera save recovery belong to clients.
The experimental `ApplyCalibrationGroup` / `CalibrationStep` commands,
target-specific proof fields and mirrored `AssemblyCalibration` report are
removed before release. Retired command, state and artifact tags/names remain
reserved. Local builds using them require matched firmware and clients.

An addon camera 0 may carry its external pose on
`/<addon root>/camera/0/extrinsics`, with physical serials in the parent and
child frame IDs. Other cameras stay relative to their own board's cam0.
No new wire message or operation is introduced.

### Optional power status

`SystemHealth.power` (tag 15) reports capture power mode, external power,
charge state, applied charger ceilings, DPM/thermal flags, raw charger faults
and low-battery lockout/shutdown. Unknown measurements stay absent. Limits
are settings rather than measured currents; voltage remains tag 14 and SOC
still requires a characterized pack. Existing field assignments are unchanged.

### Coordinated rig control alongside ingest and recording limits

The combined contract preserves the published ingest and duration assignments.
`SetCapturePreset` retains tag 55. `DeviceState.supported_video_modes`,
`capture_state` and `capture_settings` retain tags 51, 52 and 50.
The retired calibration command/state slots are reserved.

### Compressed firmware image envelopes

Added VENC format 3 (gzip then AES-256-CTR) with expanded RKFW length and
SHA-256, a bounded Python decoder and the shared C++ header contract. Format 1
is unchanged; format 2 remains reserved. Only RV1126B firmware enables format 3.
The existing OTA messages carry both formats unchanged. Heads embed raw leaf
images in OEM and reconcile leaves after reboot; the universal tar package and
its codecs are retired. Legacy wire values remain reserved.
See [the image contract](docs/protocol/ota-image.md).

### Optional fused IMU orientation bundles

Added `sensor.ImuQuat` and `ImuQuatSample`. Firmware may opt into one quaternion
bundle per raw IMU flush on its existing `/imu/<index>/quat` topic, announcing
the selected schema. Each sample retains its orientation and acquisition-time
offset. The Python reader expands bundles into `Orientation` elements on the
received header clock, including samples crossing recording-part windows.
Individual Quaternion output remains the default. This additive schema belongs
in the next minor release; native Quaternion viewers need a bundle adapter.

### A limit on how long a recording may run

`Command.set_max_recording_duration = 52` (`SetMaxRecordingDuration
{ max_duration_s }`) sets the longest a recording written to the device's card
may run: 0 (the default) is no limit, otherwise 10-86400 s; anything else is
refused `out_of_range`, and a device that does not record to a card answers
`unsupported`. It is
persisted and applied live, and every card recording is held to it however it
was started; a phone-destination recording is not. A recording that reaches it
stops cleanly, and a device with a speaker says why.

`DeviceState.max_recording_duration_s = 47` (`optional`; absent hides the
control) reports the limit in force. `DeviceState.last_recording_stop = 48`, a
new `RecordingStop { session_name, reason }`, says how the last card recording
since boot ended: `REASON_REQUESTED`, `REASON_MAX_DURATION` or `REASON_DEVICE`.
Additive (MINOR).

### Calibration date in every recording

A recording's capture metadata (the `visio.capture` MCAP record and
`session.json`) carries `calibration_updated_at_us`: when the unit's
calibration was last updated, UTC Unix microseconds. The record omits it when
unknown; `session.json` appends it after `session_key`, `0` when unknown. The
`tools/session-json` rebuild renders it. No proto change.

### A part's own storage error keeps the part and the recording

The C++ writer no longer ends a recording on a part's own I/O failure. A
failed checkpoint, fsync, writeback, write, close, directory sync or
completion keeps the part (nothing handed to storage is discarded) with its
durability unconfirmed: storage completion is told so, the failure is logged
once and counted in the new `McapWriterStats::unconfirmed_parts`, and the
recording goes on into the next part. A failure that may have lost bytes
(`LosesBytes`: a write, flush, close, checkpoint or writeback) also cuts the
part at its next record, since its offsets no longer match its file. A part
that will not open (its file, or an encrypted part's header) is tried again
a few times on a short doubling wait, its failed file removed (it holds no
recorded data) and its number kept so part numbers stay contiguous, counted
in `McapWriterStats::part_open_retries`. Only `EROFS`, `ENOSPC`, `ENODEV`,
or every attempt at a part failing ends it: `write_failed()` and the new
`storage_refused()` report exactly that, and the part open at that moment is
kept too. No proto change.

### Loss-preserving MCAP continuation parts

The C++ writer can opt into bounded local-camera IDR alignment while retaining
all accepted records at forced cuts, including attached-camera P-frames. New
`visio.rotation` metadata identifies the part chain. `Session.stream` retains
per-camera CPU/GPU codec state across these marked parts and resets it on a
missing part or source discontinuity. Deploy the updated reader with firmware
that enables this policy; isolated forced parts may require the next IDR.
See [the continuation contract](docs/protocol/mcap_rotation.md).

### Manual camera snapshots

Added the `CaptureSnapshot` command (tag 48), the bounded
`CommandResult.snapshot` payload (tag 14), and `DeviceState.snapshot_supported`
(field 44). A directly connected host can retrieve a fresh primary-camera
640×360 q60 JPEG in 1024-byte chunks on any command transport, including BLE.
One capture solicits a caller-only finite `SnapshotChunk` response stream;
its single command acknowledgment describes the image. No per-chunk commands
or post-capture cache are required.
See [the snapshot contract](docs/protocol/snapshots.md). This addition introduces
new message types and belongs in the next minor schema release.

### SetAntiFlicker — a per-unit switch for lamps that flicker on AC mains

`Command.set_anti_flicker` (tag 47) and `DeviceState.anti_flicker` (field 42:
UNSUPPORTED / OFF / 50HZ / 60HZ / UNKNOWN) let a host hold every camera's exposure to
whole mains flicker periods — 1/100 s at 50 Hz, 1/120 s at 60 Hz — so indoor
LED and fluorescent lamps stop beating through the video. The host supplies the
mains frequency (`SetAntiFlicker.Mains`); a device cannot know its country.
Persisted device-side and applied live. It is OFF unless asked for: the
exposure can no longer fall below one period, so motion blurs more and a bright
scene clips. OFF restores the camera's tuned behaviour rather than disabling
anti-flicker outright; it is also what a device reports when its cameras
refused the value asked for. UNSUPPORTED covers both "this device cannot run
the setting" and "firmware predating the command", so a host hides the control.
`DeviceState.anti_flicker_pending` (field 43) distinguishes an accepted request
from a completed camera apply. UNKNOWN means both apply and rollback failed;
hosts leave the control available for an explicit retry.

### A destination can be a customer's own Ingest API

`SetStorage` / `TestStorage` accept an endpoint of the form
`visio+https://host/base`, which names a customer **Ingest API**
([`docs/protocol/ingest-api.md`](docs/protocol/ingest-api.md)) instead of a
bucket. The scheme selects the mode, so there is still no provider field. New,
all optional (PATCH):

- `SetStorage.destination_hint` / `TestStorage.destination_hint` (9): free
  text passed to the service; cap 64.
- `DeviceState.storage_destination_hint` (45): its echo.
- `DeviceState.ingest_api_supported` (46): the capability probe. Offer the
  mode only to a device that sets it.

When recordings reach the companion app first, the app uploads them on the
device's behalf and holds no key: three new commands ask the connected device
to sign a request (`IngestSign` 49 → `CommandResult.ingest_signature` 15),
check an initiate reply and open its sealed credentials
(`IngestOpenCredentials` 50 → `ingest_credentials` 16), and check a session
receipt (`IngestCheckReceipt` 51). The device refuses them while recording.

`visio_schema.ingest` is the reference implementation of the protocol's
request signing, signed receipts and sealed credentials, pinned by
`tests/golden/ingest_vectors.txt`. The settings QR gains an ingest `storage`
section (`endpoint_url`, `access_key_id`, `destination_hint`); the device key
is sealed as `sk` exactly like a bucket secret, so a v2 code still carries no
readable secret. Bucket-mode codes are byte-identical to before.

### The recorder counts the video frames its keyframe gate drops

A part opens each video stream on a keyframe, so after a part rotation the
frames before the stream's next keyframe are dropped — a hole in the
recording that nothing counted. `McapWriter::keyframe_gated()` and
`McapWriterStats::keyframe_gated` now count them, so a take that lost frames
this way says so. The frames before a stream's first keyframe of the whole
recording are not counted: the recording starts there. Not folded into
`dropped`: storage speed has nothing to do with it.

### A recorder's write backlog no longer stays in the heap after storage catches up

`McapWriterEndpoint` with a byte-bounded policy (`WritePolicy::stale_eviction`)
now copies each queued payload into its own `PayloadArena`: address space
reserved up front (twice the policy's byte bound, at most 64 MiB, no RAM until
written), cut into 256 KiB chunks. The producer's buffer is released at
`Send()`, and once a storage stall's backlog has been written every chunk it
filled beyond the first two goes back to the kernel. Before, the queue held
references to the producers' buffers, so a stall grew the heap and most
allocators kept that memory for the life of the process. A frame larger than
a chunk, or one arriving with the arena full, is held in its producer's
buffer as before; `McapWriterStats::arena_fallbacks` counts those and
`arena_capacity_bytes` reports the reservation (0: no arena). Policies with
no byte bound are unchanged.

`McapWriter::Write(const Channel&, const RecordedMessage&)` is new: the
fields the writer records, with the payload as a view the caller keeps alive
across the call. The `Message` overload is unchanged.

A build that lists the C++ sources by hand must add
`cpp/src/mcap/payload_arena.cc`.

### Fuel-gauge voltage without a battery profile

`SystemHealth.battery_voltage_v` (optional float, tag 14) reports measured
cell-input voltage in volts independently of `battery_pct`. Devices with no
readable gauge omit it. This allows CW2015 voltage telemetry before a
cell-specific state-of-charge profile is available.

### BREAKING (next release is 0.10.0): one settings rule — absent keeps, sent sets

Every field of `SetRecordingMeta`, `SetStorage` and `TestStorage` (which
tests what Save would store), and `SetTime`'s
`latitude`/`longitude`, is now `optional`, and all of them follow one rule:
an ABSENT field keeps the device's stored value; a PRESENT field replaces it;
present-but-empty clears it. A sender transmits an empty value only when a
user deliberately clears that field. `SetStorage` rejects a cleared endpoint,
region, bucket, key id or secret, and still refuses to carry a stored secret
onto a different account.

Before, each field had its own rule: meta text cleared on empty, coordinates
kept on 0, `status_prefix` kept on empty, `prefix` RESET to the bucket root on
empty, and the secret kept on empty. One save could silently wipe fields the
user never touched (a QR carrying only `task` cleared location, message and
capturer; a storage save without `prefix` moved uploads to the bucket root).

Wire-compatible, semantics not: `buf breaking` reports FIELD_SAME_CARDINALITY
because generated code gains presence (`has_*` in nanopb, `?:` in TypeScript,
`HasField` in Python). A sender built against the old schema never put an
empty implicit-presence field on the wire, so the device now reads its empty
fields as absent and KEEPS them — the safe direction. The one behaviour such a
sender loses is clearing a field by sending it empty.

### Join a remembered Wi-Fi network without resending its credential

`Command.join_saved_wifi` (tag 46) carries `JoinSavedWifi { ssid }` and uses
the device's saved credential. Success promotes that SSID to the front of
`DeviceState.wifi_networks`; a missing saved entry is refused with
`wifi_not_remembered`, and an active recording with `busy_recording`.
The nanopb SSID buffer matches `ConnectWifi` and `ForgetWifi` at 33 bytes,
including the terminating NUL. `ConnectWifi` retains empty-passphrase support
for open networks. This additive command completes the contract already used
by firmware's saved-network join handler.

### Orientation at an arbitrary instant: `Orientation` element, and a C++ quaternion history

No wire change. The reader layer gains an `Orientation` element for
`visio_schema.v1.ros.geometry_msgs.Quaternion` (every device's `/…/imu/<n>/quat`), stamped
with the wire header, never the payload's producer-clock `timestamp`. It also gains a SLERP
interpolator. `sync` can now resample an IMU orientation to another sensor's instant. Before,
the schema fell back to an opaque `Record`, which could only be picked nearest.

The C++ twin is the header-only, bus-free `visio_schema/reader/time_history.hpp`:
- `SlerpXyzw`, plus `QuatHistory` / `SlotQuatHistory`, bounded by age.
- Late samples are inserted rather than treated as an epoch reset.
- It never extrapolates.
- An end sample is held only within a caller-given gap.

Both kernels are pinned to `tests/golden/slerp_vectors.txt`, generated by
`scripts/gen_slerp_vectors.py`.
### Batched VIVE tracking

Adds `visio_schema.v1.sensor.VivePoseBatch` and `ViveStatus`, replacing the
unshipped prototype schema. Three fixed topics carry time-batched poses,
aggregate status, and the latest Foxglove `FrameTransforms` station map.
Physical tracker serials identify payload groups; there are no slot identities
or per-tracker topics. Every pose retains its own timestamp offset from the
batch's header anchor. Status includes clock-fit health, optional battery
telemetry, separate dongle/wired/live counts, and boot-scoped station-map readiness.

### `McapWriterEndpoint` no longer counts the control plane as missing topics

A bus fans its heartbeat to every peer, recording sinks included, so
`McapWriterStats::unmapped` grew once a second on every recording and its
"topic is absent" warning fired on every take, masking a genuinely missing
topic. Control-plane ids (heartbeat, command, OTA, diag) that do not resolve
are now dropped without being counted; what gets recorded is unchanged —
the registry still maps DeviceInfo to `/device_info`. New
`IsControlStream(id)` in `wire/control.hpp` names the control/data split.

### SetBle — the BLE control transport becomes a per-unit switch

`Command.set_ble` (tag 45) and `DeviceState.ble` (field 40, `Ble`: `UNSUPPORTED` /
`ENABLED` / `DISABLED`). A board whose image carries Bluetooth keeps the radio fully off
until this turns it on, so the default costs nothing. `UNSUPPORTED` means the image
carries no Bluetooth or the firmware predates the switch, and the app hides the control.
Additive: an old consumer never sends it and reads `UNSUPPORTED`.

### SystemHealth says how a hot device protects itself

Two ordered enums, both additive and optional (absent = not reported):

- `SystemHealth.thermal_mitigation` (12), `ThermalMitigation`: optional work a hot device has
  given up — `CLOCK`, then `VIDEO_WITHHELD`, then `LIVE_REDUCED`. Never a recording.
- `SystemHealth.thermal_recording_guard` (13), `ThermalRecordingGuard`: what heat does to
  recording — `STOP_ADVISED` (the device asks the user to stop), `RECORDING_BLOCKED` (it ended
  the recording and refuses a new one until it cools). An unknown value counts as at least
  `RECORDING_BLOCKED`.
- `StartRecording` documents its refusal codes `thermal_too_hot` and `ota_in_progress`.

Wire-compatible, but not silent for old consumers: a device that sets field 13 can end a
recording on its own, and a consumer that does not read the field sees `recording` go false,
and a start refused, with no reason it understands.

### Recordings pull: list a session's files, open one, read it over a bare TCP socket

A host can now copy recorded sessions off a device without MTP. Control extends the existing
commands; the file bytes travel on a plain TCP socket rather than the bus, because a whole-file
sequential read gains nothing from bus framing and the device CPU is the ceiling. The contract is
[`docs/protocol/recordings_pull.md`](docs/protocol/recordings_pull.md).

Schema (all additive — new optional fields and new oneof arms):

- `ListRecordings.cursor` (2) and `.session_name` (3): paging, and one session with its files.
- `RecordingEntry.active` (17), `.file_count` (18), `.files` (19); new `RecordingFile` with
  `name`, `size`, `mtime_ns`, `writing` (open for write: listed, not pullable), `complete`,
  `encrypted`.
- `RecordingsList.next_cursor` (2) and `.read_while_recording` (3).
- `Command.open_recording_file` (43) → `CommandResult.file_open` (13), a `RecordingFileOpen`
  (`port`, `offset`, `length`, `file_size`, `mtime_ns`).
- `Command.delete_recording` (44).
- `nanopb.options`: every new inbound name and the cursor at `max_size:64`, pinned equal by
  `test_nanopb_options.py`; the listing's new lists and strings are `FT_POINTER`.

Clients:

- Python `visio_schema.wire.recordings`, C++ `visio_schema/wire/recordings.hpp`, TypeScript
  `@gilabs/visio-schema/wire/recordings` (new `exports` subpath): builders, decoders, paging,
  and `pull_file` / `PullFile` / `pullFile` — open, receive, and on a short read open again at the
  bytes received with the file's size and mtime pinned. `PULL_QUIESCE_RULES` /
  `kPullQuiesceRules` is the stream policy a host holds on its own link for the pull (§7).
- `tests/golden/recordings_wire_vectors.txt` (generated by `scripts/gen_recordings_wire_vectors.py`)
  pins the three codecs to each other.

Pull and delete work over any direct IP link (USB-NCM or Wi-Fi); `forbidden_link` is for a link
that is not the host's own (a hub's leaf link, an unknown endpoint); the byte socket listens on all
the device's addresses.

No facade change in either language.

### BREAKING: `visio_schema.v1.sensor.CameraFrameInfo` carries producer-computed exposure timing

The message now carries what a consumer needs to place a frame's exposure in
time, computed by the producer, which alone knows the sensor's exposure
placement, readout geometry and capture-stamp latency:

| Tag | Field | Meaning |
|---|---|---|
| 1 | `timestamp` | unchanged — the join key, byte-identical to the video frame's |
| 14 | `exposure_us` | exposure duration of each row; never 0 |
| 15 | `exposure_mid_offset_us` | exposure midpoint of the image's centre row, minus `timestamp` |
| 16 | `gain` | total linear gain (sensor analog × sensor digital × ISP digital) |
| 17 | `line_delay_ns` | time between successive delivered rows; 0 = global shutter |
| 18 | `readout_direction` | `CameraFrameInfo.ReadoutDirection` — row order of the delivered image |

Tags 2-13 (the raw per-frame exposure, gain, counter and sensor-timing fields)
are reserved by number and name. The proto documents the consumer formula for a
row's midpoint.

Reader (`visio_schema.reader`):

- `FrameExposure` is now `exposure_ns`, `mid_ns` (absolute, same clock as
  `Frame.t_ns`), `gain`, `line_delay_ns`, `readout_direction`, `interpolated`,
  with `row_mid_ns(row, height)` for any row. `ReadoutDirection` is exported.
- Gaps still interpolate: exposure, gain and midpoint offset blend; line delay and
  direction come from the nearer entry. The offset binds to each frame's own
  stamp, so an interpolated or held entry lands relative to its frame.
- A recording written in the retired layout (same schema name, no
  `exposure_us` in its embedded descriptor) yields `exposure = None` for that
  camera with a warning, instead of all-zero values; such a file is not read a
  second time. An entry with `exposure_us == 0`, an unknown readout direction or
  a line delay with no direction raises `ValueError`.

`tools/mcap-rate-check` drops the frame-counter corroboration (no counter on the
wire any more), FAILs a zero exposure, an unoriented line delay or an unknown
readout direction, flags the retired layout, and prints the timing ranges per
stream. Its checks now have tests.

A time offset estimated against the frame `timestamp` (for example a
camera-to-IMU calibration) is relative to that stamp; re-estimate it before a
consumer switches to the midpoint. Pre-1.0, so this is a MINOR bump: the next
release is 0.10.0.

### `keyframe_stream` no longer leaks a whole recording's access units

`_keyframe_frames` built one `CompressedVideo` parse buffer before the shard loop
and reused it for every `ParseFromString` of the read. Under protobuf's default
upb (C) backend a reused message never frees its arena — each parse retains
another access unit's bytes — so a single `Session` over a long multi-shard
recording climbed RSS without bound and was OOM-killed (measured 49 MB → 1.6 GB
over 15 real ego shards; ~13 GB on a 110-shard recording). The buffer is now
scoped per shard, released at each seam, the same way `_iter_file` scopes its
adapter buffer — a bounded sawtooth in place of an unbounded climb. The decoder,
mcap reader and writer were each ruled out by isolation; the reuse was the whole
of it (`Clear()` does not free the arena; a fresh instance per parse does).
Fixes #33.

### An endpoint says whether it wants a stream: `Endpoint::WantsStream`

A producer that can stop a costly source when nothing consumes it (a device parking its cameras)
needs to ask its sinks, not enumerate them. `Endpoint::WantsStream(stream_id)` answers it: the
default is "wants it while not `Stalled()`", so an endpoint that says nothing still counts as a
consumer, and `FramedFdEndpoint` answers from the same `SetStreamPolicy` rule `Send()` drops by — a
dropped stream is not wanted, a rate-capped one still is. Additive; no existing endpoint changes
behaviour.

### The C++ library reports through one hook, so an application can keep its lines

Every line the C++ library printed while running (a link that stalls or
recovers, a failed recording write, a read-back mismatch, dropped frames) went
straight to `std::cerr` or `stderr` from its own call site, with no severity.
An application with a log of its own had no way to capture them. They now go
through `visio_schema/log.hpp`: `SetSink` installs a function that receives
each line as a `Record` carrying its severity (info, warning or error) and the
format literal of the site that reported it, which a rate-limiting sink can key
on. With no sink the output is what it was, one line on stderr, now written in
a single `write(2)` so lines from concurrent threads never splice. A line past
1023 bytes is cut and ends in ` ...`.

A build that lists the C++ sources by hand must add `cpp/src/log.cc`.

### The rect encoder tells the truth about its colour, and NVENC can encode from the device

`make_rect_encoder(full_range=True)` used to move the VUI flag and nothing else.
swscale kept converting RGB to YUV at LIMITED range whatever the frame said it
was, so the stream carried 16-235 samples labelled 0-255 and any decoder that
honoured the tag expanded them a second time. Measured: RGB 0/255 both encoded
to Y 16/235 with the flag on *or* off. `HevcEncoder` now asks the reformatter
for a full-range destination, so the samples are where the tag says they are.

The matrix travels with the range, because a range without one is still a stream
a consumer has to guess at. swscale's default here is BT.601 (pure red to Y 81)
while the recorder signals BT.709 (Y 54), so a delivery re-encoding a decoded
709 picture through the default shifted every colour and declared nothing.
`full_range=True` now also declares BT.709 primaries, transfer and matrix.
`full_range=False` is untouched — this encoder is shared, and moving either half
moves the decoded pixels every existing consumer sees.

**`NvHevcEncoder` was refused that combination and no longer is.** NVENC has no
24-bit packed RGB input at all (its formats are `NV12, YUV420, ARGB, ABGR,
YUV444, P010, YUV444_10BIT, YUV444_16BIT, NV16, P210`), and for packed RGB the
driver converts with a fixed BT.470BG limited matrix and forces
`videoFullRangeFlag` to 0 — FFmpeg's own `nvenc.c` special-cases exactly that.
So the encoder now converts to NV12 itself (`reader/_gpu_color.py`, a fused cupy
kernel: full-range BT.709 for a delivery, limited BT.601 for the reference video,
which is what the ABGR path produced) and inserts the colour signalling NVENC
omits. PyNvVideoCodec exposes no VUI knob, so that is done with FFmpeg's
`hevc_metadata` bitstream filter over the parameter-set blob — once per session,
since NVENC prefixes every IRAP with the same bytes, leaving a prefix swap per
access unit rather than a filter pass.

**It also takes device input.** `NvHevcEncoder.encode` accepts a cupy frame as
well as a host one, so a device-resident pipeline never copies the picture back
to system memory; the host RGB-to-ABGR pack it replaces measured 20.8 ms/frame
against NVENC's own 0.83 ms. The input must be wrapped as an NVCV tensor — NVENC
rejects a bare cupy array with "incorrect usage of CPU input buffer" — so
`cvcuda` joins the `[gpu]` extra.

### `Session.stream(gpu=True)` may be mixed with IMU again

`_reorder` releases an element once the ARRIVAL watermark passes its `t_ns`,
which is sound only under its own invariant: no future message can produce a
`t_ns` below its own arrival. The CPU decoder is 1-in-1-out so that holds, but
NVDEC is deep-pipelined and hands back a frame stamped earlier than the access
unit just fed, so IMU samples inside that gap were released before the frame was
pushed — measured 851 of 4000 elements out of order against 0 on the CPU path.
The window is now widened by the decoder's pipeline depth when `gpu=True`, at a
cost of about fifteen device frames held in the heap. The "camera-only" caveat
is gone from `stream`, `_gpu_decode` and `rows`.

### OTA: one package to one device, and a normative spec

A caller now pushes ONE file to ONE device and is agnostic to what is behind it.
A device with limbs attached takes the same single object a single-board device
takes, containing every board's image, and updates its own children from it —
so nothing above a device plans a per-board delivery any more.

- **`docs/protocol/ota.md` is new and normative**: the session, what
  `bytes_received` means, the chunk-size negotiation, the `OtaBegin.board` mark
  and the package container. It carries an explicit normative/tuning split —
  timers and window sizes are deliberately outside the contract, so raising a
  stall timeout is not a MAJOR bump.
- **`visio_schema.wire.package`** (Python) and **`wire/package.hpp`** (C++): the
  multi-board container, a stored ustar whose `index.txt` MUST be member 0 and
  whose receiving board's own image comes LAST. The index is `key=value` lines,
  not JSON — a device has to parse it — and is authenticated with HMAC-SHA256
  under the bundle key, because every image is independently encrypted but
  nothing otherwise stops an attacker RELABELLING which board one is for.
- **`visio_schema.wire.ota`** gains `Reason` (a closed, append-only set, so an
  outcome is conformance-testable across languages), `query_message`,
  `negotiate_chunk`, `next_session_id` and an `Image` source so a 260 MB package
  is not held in RAM. `wire/ota.hpp` is a new header-only C++ sender.
- **`tests/golden/ota_vectors.txt`** pins the driver as a TRANSCRIPT — the
  ordered messages an implementation must emit against a scripted device, and
  the outcome it must reach. Replayed by Python, C++ and (in visio-companion)
  TypeScript. It pins sends and the outcome, never the recv call pattern.
- **`OtaBegin.hold_apply` and `OtaApply` are deprecated**, never removed and
  never reused. A sender no longer defers a device's apply; a device that defers
  its own (a head flashing itself last) decides that from the package it
  received. `hold_apply=false` is omitted by proto3, so every begin on the wire
  stays byte-identical to one sent before the field existed.

### Diagnostic log: `VDLG`/`VDLW` containers, `CONTROL_STREAM_DIAG`, `DiagLog`

The device now keeps a bounded, encrypted ring of its own log so a returned unit
carries weeks of history rather than the ten seconds an RMA self-check sees.
This release publishes the wire contract for it — see `docs/protocol/diag_log.md`.

- `recording_crypto` (C++ and Python) gains a `CipherSuite` parameter. `VREC` is
  the default everywhere and its bytes are unchanged (the golden vectors prove
  it). Two new suites share the construction under a different magic and key
  label: `VDLG` for the ring files on flash and on the SD-card root, `VDLW` for
  one log batch on the bus. `tests/golden/diag_vectors.txt` pins both against
  VREC's own key, nonce and plaintext, so the vectors are a direct proof that
  the suites derive disjoint keystreams.
- The container header's reserved bytes at offset 28 now carry `bytes_valid`
  (u32 LE): the plaintext length the writer last recorded. `0` — what every
  VREC part has always written — means "read to EOF", so recordings are
  unaffected; a `.vdlg` ring file uses it to make a torn tail visible to the
  decoder instead of silently decrypting stale bytes.
- `CONTROL_STREAM_DIAG = 7`, with `service/diag/diag.proto`: host→device
  `DiagRequest` (list / read / abort) and device→host `DiagReply` (listing /
  chunk / status) on the per-device `/<device>/diag` channel — the OTA shape,
  inverted. This is the first read path a sealed customer unit has ever had.
- `sensor/diag_log.proto`: `DiagLog`, one complete `VDLW` container per
  message, published on `/<root>/diag_log` so the log lands inside every
  recording on the footage's own clock.
- `Command.set_diag_verbosity = 42` (`SetDiagVerbosity`), raising the card-tier
  detail for the `need_info` RMA loop.
- `visio-diag`: a console script that opens, renders and summarises a log
  under the fleet key. `visio_schema.diag` holds the reference line parser.
- `visio_schema.wire.diag`: the host half of the read path — `list_files` and
  `read_file` over any `send`/`recv` pair, the way `wire.ota.relay` drives an
  update. Chunks are reassembled in order and a gap aborts rather than splices,
  because a spliced ciphertext decrypts to garbage from the gap on.

New `.proto` files ⇒ MINOR: this is 0.10.0.

### Added `visio_schema.v1.sensor.SystemHealth.camera_temps` (tag 11)

Per-camera image-sensor die temperature, alongside the SoC's `cpu_temp_c` (tag
2) that this message has always carried. Devices have measured it for some time
but had nowhere to put it, so the only way to read a camera's temperature was to
scrape the device's own log over a debug link — which a sealed unit does not
have. It now rides the same 0.2 Hz frame as every other health number.

A `repeated CameraTemp {index, sensor_temp_c}`, not a parallel array of floats:
only a sensor that can actually measure its die temperature reports one, so the
entry count tracks the fitted parts rather than the camera count, and a
`repeated float` could not say "camera 1 cannot answer" without either
substituting a value or shifting every index after it. Consumers key on `index`.
This mirrors `ImuRaw.Sample.temperature_c`, which likewise hangs the temperature
off the per-instance message.

Bounded at `max_count:8` in `nanopb.options` so the message stays FT_STATIC on
device — no allocation and no hand-written encode callback on the publish path.

Purely additive: an old consumer ignores tag 11, and an empty list is what every
device without a temperature-capable sensor already sends. Ships with the
matching firmware producer change.

## 0.9.1 — 2026-09-11

### Published settings QR and fleet-key APIs

This release publishes the changes on main since the v0.9.0 tag (35dd2f8),
including `visio_schema.settings_qr.SealedSecrets`, `seal_into`, and the bundled
fleet public key. Applications can seal setup payloads with `seal_into` without
loading the fleet key themselves. These helpers were not included in the
published 0.9.0 artifacts.

Wheel validation installs the reader/test extras and excludes the unreliable
wall-clock prefetch benchmark on macOS; functional tests remain enabled.


### `visio-settings-qr` reads a whole number written without quotes as text

A text field given as a bare whole number (`"location": 101`, an all-digit
Wi-Fi passphrase) used to fail with `must be a string`. It is now read as its
text, and the printed code always carries text. Other wrong types are still
rejected.

### `SetCalibration` gains a cam-TCP artifact on the anchor camera: `tcp_extrinsics`

`tcp_extrinsics = 17` in the artifact oneof carries a `foxglove.FrameTransform`
(`parent_frame_id="cam0"`, `child_frame_id="tcp"`): the pose of a gripper
limb's tool-centre-point frame expressed in cam0, `p_cam0 = R * p_tcp + t`, the
same direction as `camera/<i>/extrinsics`. CAMERA kind, and `sensor_index`
MUST be 0 — the anchor — which is the inverse of the `extrinsics` rule that
forbids index 0. The device persists it as `cameras[0].tcp_extrinsics` and
re-publishes it on `/<dev>/camera/0/tcp_extrinsics`.

It lives under CAMERA rather than as a new sensor kind because that is what it
is measured against: the fixture solve poses the tool in the camera that saw
the tag, and a limb has exactly one tool, so it hangs off the one camera every
other extrinsic is already expressed in. Its own oneof member rather than an
`extrinsics` on a spare index because it is not a sensor's pose but the tool's;
sharing the member would leave a reader unable to tell a third camera from a
gripper without knowing the board.

The reader follows: `Calibration.T_cam_tcp` (`(4,4)`, cam0 <- tcp, no
inversion) is picked off the `tcp_extrinsics` topic and NEVER off an
`/extrinsics` one — the suffix is deliberately not a match for the stereo pick,
so a one-camera limb cannot grow a phantom stereo pair with the tool pose as
its baseline.

Additive: firmware predating the field refuses the command (an unknown oneof
member decodes as none set), and nothing already on the wire moves.

### Two-phase OTA on the wire helper: `hold_apply` + `BUNDLE_TERMINAL_SESSION`

A client never sends an `OtaApply` itself: a head running an atomic bundle
releases every held unit once the whole set is staged, and reports the
outcome on this session.

`wire.ota.begin_message(..., hold_apply=False)` and `relay(..., hold_apply=False)`
set `OtaBegin.hold_apply` (tag 9, already in the contract) — only when asked,
so the single-unit begin every fielded device has ever been sent stays
byte-identical. With it the device verifies and STAGES at commit but holds the
slot until an `OtaApply` names the version, which is what lets a rig transfer
every board first and apply as one. `BUNDLE_TERMINAL_SESSION = 0xB1D` is the
reserved session id the head publishes that bundle's SUCCESS/FAILED on (the
device firmware reserves the same id); `relay` already folds only its own
session, so a bundle verdict cannot abort or advance a transfer.

### Library threads never inherit a real-time policy; `TcpAcceptor` gains a reactor mode (C++)

Library only — **no proto or wire change**.

- `transport::EnterServiceThread(name, nice)` replaces `SetCurrentThreadName`:
  it names the thread AND puts it on `SCHED_OTHER` at the given nice. A thread
  inherits its creator's policy, and on the Ego Pro head the hub discovery
  thread had been swept onto `SCHED_FIFO`, so every limb link's `vs_ep_io`
  ran real-time. `vs_ep_io`, `vs_tcp_accept` and `mcap_wr` all enter through
  it now.
- `TcpAcceptor::Bind()` + `listen_fd()` + `AcceptPass()`: the accept pass
  without a thread, for an owner that already runs a poll loop. `Start()`
  (threaded mode) is unchanged and is a wrapper over the same pass; the
  per-refusal pacing is now the public `kRefusalDeferMs` the owner must honour.

### `McapWriter` can read every span back from the card as it records (C++)

Library only — **no proto or wire change** (`make breaking` clean). Default
OFF; a caller that does not opt in gets byte-identical output and no new
work on the write path. Linux only; elsewhere the options are ignored.

A recorded part came back with stale sector data mixed into it: the writer
wrote correct bytes and the SD card silently returned old sectors
afterwards. Nothing above the file system can see that except by reading
the medium back, and the only moment the correct bytes are still known is
while they sit in RAM.

- **`McapReadbackOptions`** (`readback.hpp`; trailing ctor argument on
  `McapWriter` and `McapWriterEndpoint`, existing callers unchanged). With
  `ring_bytes > 0` every byte the part file receives — below the VREC
  cipher, so the bytes as they are on disk — is also copied into a ring;
  once a writeback span (`sync_span_bytes`) is on the medium and evicted
  from the page cache it is queued for verification, and a part's tail
  after its fsync. The option comment gives the ring sizing rule and the
  span size per container (a plaintext span is one MCAP chunk, a VREC span
  the cipher's 64 KiB slice).
- **No thread.** `ReadbackStep(budget)` verifies at most one span (resuming
  across calls) from any ONE thread of the caller's choosing;
  `readback_pending()` says whether to keep calling; `Close()` runs the
  remaining steps inline for at most `close_flush_ms` (default 0: never
  waits). A caller that never steps only accumulates `spans_skipped`; the
  writer is never blocked or slowed — the queue drops when full, an
  overrun span is skipped before it is read.
- **Mismatch policy:** one log line (path, span, first differing offset,
  offset within the 128 KiB cluster, expected/got bytes), the WHOLE span
  rewritten once from RAM via O_DIRECT, re-read and compared. Still wrong,
  a rewrite error, a read the medium cannot serve after the rewrite, or
  `EIO` on any read-back → `spans_unrepaired`, `storage_fault()` latches,
  one "storage fault" line per recording, and recording continues. A span
  whose verdict was interrupted (the ring moved on, the recording closed)
  keeps it: a mismatch never becomes a silent skip.
- **`McapReadbackStats`** (`readback_stats()`): verified / mismatched /
  rewritten_ok / unrepaired / skipped / read_failed / max_lag, and one
  totals line per recording at `Close()`. Device-log only by design.
- Reads are O_DIRECT and read-only (a card that remounts read-only mid
  recording still verifies); a rewrite opens its own writable fd. Where
  the file system refuses O_DIRECT (tmpfs) a buffered read with explicit
  eviction stands in, logged once per part.

### A switch for geo-tagging: `SetGpsTagging` (wire-compatible)

- **New Command body `SetGpsTagging` (tag 41), `{bool enabled}`.** Persisted;
  takes effect on the next recording and never retags the session in progress
  or one already on the card. Switched OFF the device stops stamping
  coordinates into new sessions and stops storing incoming ones.
- **New `DeviceState.gps_tagging` (tag 39)**, tri-state for one reason: every
  board supports the switch, so `UNSUPPORTED` means precisely "this firmware
  predates it". An old device reporting the proto3 default would otherwise be
  indistinguishable from one with tagging off, while it is in fact still
  stamping every session.

The switch exists because withholding a fix cannot express it. `SetTime`,
`SetRecordingMeta` and `StartRecording` all treat a 0 coordinate as KEEP (0.6.2,
below) — deliberately, so a host without a fix cannot wipe the last known
position — which leaves a host that simply stops sending coordinates with no way
to stop a board stamping the last position it was ever told. Additive: firmware
predating the switch ignores the command body and reports `UNSUPPORTED`, which
is the honest answer, and the recorded fields (`session.json`
`latitude`/`longitude`, `RecordingEntry`) are unchanged — a suppressed fix reads
as the same zero a board that never had one writes.

### `SetCalibration` gains a UNIT sensor kind and a `unit_side` artifact

`SensorKind.UNIT = 4` describes the BOARD rather than an instrument on it
(`sensor_index` unused), and `unit_side = 16` in the artifact oneof carries
`"left"` or `"right"`.

It belongs among per-sensor calibration because it IS calibration. A gripper
limb's two carriers are physically mirrored while ONE firmware image serves both,
so which limb a unit is cannot come from its image and cannot be read off the
board. The extrinsics this same message already carries encode the side — a left
unit's translation and rotation are not a right unit's — so delivering the label
through the same channel as the geometry it labels is what stops the two
disagreeing.

Additive: firmware predating `UNIT` falls through its `sensor_kind` switch and
REFUSES the command, which is the right answer rather than silently applying a
unit-level artifact to sensor 0. The device validates the value and rejects
anything but the two spellings; absent leaves a unit UNASSIGNED, which it reports
by rooting its topics at its own `GILABS-<code8>` label instead of guessing a
limb — loud, rather than silently the wrong hand.

### Depth as coded disparity: HEVC Main 10 encoders + an exact-luma decode mode

`reader/_encode.py` gains `HevcDepthEncoder` (libx265) and `NvHevcDepthEncoder`
(NVENC), picked by `make_depth_encoder` with the same auto/gpu/cpu contract and
NVENC-unavailable fallback as `make_rect_encoder`. They carry a stereo matcher's
**disparity** in the luma of an HEVC **Main 10 4:2:0** stream rather than a
`mono16` millimetre depth map — ~14x smaller at crf 6, because millimetre depth
spends 16 bits/px on precision no matcher has (at 2 m one 1 mm LSB is 0.007 px of
disparity) and those low bits are incompressible noise. `quantize_disparity` owns
the 1/4-px grid so nothing re-derives it, and reports rather than silently
saturating a disparity past the 10-bit ceiling.

**4:2:0 rather than monochrome is a measurement, not a preference.** Played in
Foxglove on real frames: HEVC Monochrome-12 (Range Extensions) does not render and
neither does AV1 Main monochrome, while HEVC Main 10 4:2:0 and H.264 8-bit 4:2:0
both do — the blocker is the chroma format, nothing decodes 4:0:0. Flat chroma is
free anyway (41.06 vs 41.09 KiB/frame against gray), and 10 bits is likewise
forced, since Main 12 is Range Extensions too.

Three NVENC facts the P010 path depends on, all established by probing real
disparity rather than from documentation, and all silent when wrong:

* the sample is `code << 6` (10-bit in the HIGH bits, neutral chroma 32768);
* the buffer must be handed over as a **uint8 view** — passing the uint16 array
  encodes black frames;
* `rc="constqp"` must NOT be passed. It collapses quality to 1.34 px p95
  regardless of `qp` (0, 6, 12 and 24 give byte-identical output), as does
  `tuning_info="ultra_low_latency"`. `preset="P7", tuning_info="high_quality"`
  instead lands at 14.1 KiB/frame and 0.368 px, against libx265 crf 6's 21.4 and
  0.343 — so NVENC has ONE quality point, `crf` cannot reach it, and
  `make_depth_encoder` warns rather than silently ignoring a caller who asks for
  another.

`HevcDecoder` gains the `RAW_LUMA16` pixel-format sentinel, which returns plane 0
as uint16 with no colour conversion. This is **required**, not an optimisation:
`to_ndarray(format="gray16le")` applies a limited-range expansion and clips — luma
511 returns 33441, and 1021/1022/1023 all saturate to 65535 — while
`format="yuv420p10le"` raises outright. Sample data must never go through swscale.

No `.proto` change; no facade change.

### `Header.keyframe` — the video sync-point flag now crosses the wire

`Header` gains `bool keyframe = 4`. Additive and wire-compatible (`make breaking`
is clean): a producer that never sets it reads as `false`, which is exactly the
previous behaviour, and an old reader ignores the field.

It had to move onto the wire because **the consumer of a video frame is not
always its producer**. The flag marks an H.265 sync point (VPS/SPS/PPS + IDR) and
two rules depend on it — a bounded outbox must never evict one, and a recorder
opens a video channel only on a decodable IDR. Both of those rules run at a HUB,
on frames produced a hop away, and the flag was documented "in-memory only (NOT
serialized) … set by the producer". Across a relay there is no producer to set
it, so every relayed video frame arrived as a P-frame.

Measured consequence, on an Ego Pro rig (one RV1126B head merging two RV1106 limb
leaves): the recording held **four of its seven cameras**. Every leaf camera
stream reached the recorder — the channels were resolved and opened — and then
every frame was refused by the keyframe gate, for the entire session, with no
error, no counter and no log. The bytes told the story before the code did: the
file ran at 4.6 MB/s, which is four cameras at 1.10 MB/s and nothing else.

This fixes the recorder's gate only. The outbox's never-evict-a-keyframe rule
reads the same bit but sees only frames classed `bulk`, and `bulk` is still
in-memory only — set on local publish, never on relay — so relayed video sits in
the CONTROL queue where the evict and shed rules never run. That is the same
one-line fix and is deliberately NOT taken here: it moves relayed video between
queues on the hot path, which wants a measurement on real hardware first.

Two observability fixes ship alongside, because the silence is what made this
expensive — but they detect different things, and only one of them would have
caught THIS bug:

* `McapWriter` warns once per channel when a video topic has been refused ~5 s of
  frames with no keyframe. **This is the detector for the outage above**, and for
  the mixed-firmware rig that still looks the same, since a leaf too old to set
  the wire flag can never prime.
* `McapWriterEndpoint::Send` now counts frames whose stream id resolves to no
  channel (`McapWriterStats::unmapped`) instead of a bare `return`. It would have
  read **zero** here — the Ego Pro channels resolved and opened fine, and died at
  the gate — so it is not the fix, it closes the neighbouring hole: an id the
  relay mapped but whose channel `Learn()` refused (a
  `DuplicateTopicError`, which the bus catches and only logs) drops its
  topic just as totally and just as quietly.

### Storage providers: Google Cloud Storage and Azure Blob

`docs/protocol/storage-providers.md` — the canonical `SetStorage` contract —
gains two clouds, and the settings-QR generator gains their endpoint rows. No
wire change: both are carried by the five fields that already exist, dispatched
by the same endpoint host-suffix rule (`storage.googleapis.com` → `GoogleGcs`,
`.blob.core.windows.net` → `AzureBlob`).

GCS is the AWS row with a different overwrite guard
(`x-goog-if-generation-match: 0`, since it does not honour `If-None-Match: *`)
and no region in its host, so the operator's `region` field stands alone —
`auto` is the value to type. Azure shares neither axis of the signature ×
addressing table and is specified separately in §3.1: `SharedKey` rather than a
SigV4 flavor, an account-prefixed canonicalized resource, a signed
`Content-Length`, and an `<EnumerationResults>` list document that a parser
looking for `<Contents><Key>` reads as an empty bucket rather than an error.

The generator's provider table becomes typed (`Provider`, `RegionSource`) so
a row can say which of three things its region is: encoded in the host, typed
by the operator, or not signed at all. Two states could not tell the last two
apart, and the interactive prompt is where that showed — it asked every cloud
for a "region (e.g. cn-hangzhou)" and substituted the answer into the host, so
choosing Azure and answering `eastus` produced a clean-validating QR for
`https://eastus.blob.core.windows.net`, a host that does not exist. Each row
now names the thing its host actually carries (Azure asks for a storage
account; GCS, having one fixed endpoint, is asked nothing and defaults its
region to `auto`), and `validate()` no longer demands a region for the one
cloud that signs none. `settings_qr.payload` is an internal surface, not part
of the pinned facade.

Two gaps are stated rather than hidden. An Azure account key is 88 base64
characters against a 63-byte `SetStorage.secret_access_key`, so it MUST ride
the sealed envelope until that cap is raised; and the fleet-status dashboard
still serves Aliyun OSS and AWS S3 only.

### SetHandDetection — the NPU hand detector becomes a per-unit switch

`Command.set_hand_detection` (tag 40) and `DeviceState.hand_detection`
(field 38, the usual UNSUPPORTED/ENABLED/DISABLED tri-state) let a host turn
the device's hand detector — the preview's hand boxes and the spoken
out-of-view notices — on and off per unit, persisted device-side and applied
live. It is OFF unless asked for: running it costs NPU memory bandwidth and a
block of contiguous memory the camera pipeline would otherwise have.
UNSUPPORTED covers both "this image stages no detector model" and "firmware
predating the command", so a host hides the control rather than rendering one
it cannot move.

### FramedFdEndpoint: keyframes-only congestion tier

A congestion tier between healthy and stalled (internal transport surface, no
facade change): once the I/O thread observes the leg's video outbox EVICT,
`Send` stops offering non-keyframe video on that leg and delivers keyframes
only, resuming full rate at the first keyframe after an eviction-free 5 s
hold. An evicting leg was already lossy — every evicted P-frame breaks the
viewer's reference chain until the next keyframe — so the viewer trades
corrupt-then-frozen GOPs for a clean one-per-GOP picture, while the leg's
offered load collapses. On a shared-radio producer that is what stops a slow
reader's TCP retransmit churn from starving the capture path while it limps
under the 3 s stall gate's radar.

A producer that knows some consumer may be RECORDING the stream (so thinning
would thin a recording, not a preview) marks those frames
`Message::no_degrade` — a new in-memory flag, never serialized, in the same
family as `bulk`/`keyframe`/`decimatable`; marked frames pass the gate
untouched. New diagnostics: `video_degraded()`, `degrade_dropped()`; hold is
constructor-injectable like `stall_ns`.

## 0.9.0 — 2026-08-22

### Added `visio_schema.dataset` — the episode-dataset layer

A fixed episode spec plus its on-disk storage:

- `dataset.spec` — which channels a dataset carries (world-frame poses,
  gripper widths in metres, per-slot videos), identity/versioning keys, and
  `Episode`, the storage-agnostic hand-over shape (`{channel -> (N, D)}`).
- `dataset.lerobot` — the spec as a LeRobot v2.1 directory: per-episode
  parquet, per-slot mp4, json(l) meta. Reader and writer in one module.
  Needs the new `dataset` extra (pyarrow).
- `dataset.video` — incremental H.264 mp4 encode (`Mp4Writer`, `SlotWriters`)
  and the shared `scaled_dims` downscale rule, using the same pinned `av`
  range the reader's decode determinism rests on.

Additive; not exported from the `visio_schema` facade — import it explicitly
as `visio_schema.dataset`, like `visio_schema.reader`. The frozen public API
is unchanged.

The reader layer below was written against an unreleased `0.8.0` and never
shipped under that number — 0.8.0 went to the sealed envelope instead. It is
folded in here rather than renumbered, so there is one 0.8.0 and one history.


### Added `visio_schema.reader` — the element layer over `read_mcap` / `read_serial`

Both row sources already yield the same `(Message, Channel)` shape. This adds the
layer directly above them, turning rows into **elements**: decoded, unbundled,
clock-normalized values that share one interface.

    rows       (Message, Channel)          read_mcap / read_serial
    elements   Frame | ImuSample | Record  Session.stream

`Session` merges a recording's chunks and any sidecars onto one timeline with a
reorder window measured from the chunk seams; `sync` / `resample` / `prefetch`
reshape that single stream with bounded state and an explicit tolerance.
`Element.t_ns` IS the wire stamp — no read-time correction is applied here.

Ported wholesale from the pipeline that previously owned it, and verified
**byte-identical** on a real ego session: the element stream, calibration and
keyframe cadence hash the same before and after across 88,799 elements.

Not exported from the `visio_schema` facade — import it explicitly as
`visio_schema.reader`. The frozen public API is unchanged, so the surface can
still settle before it is pinned.

New: a **registered adapter table** maps a wire schema to element(s), replacing a
fixed if/elif dispatch. `Session.open(..., adapters={schema: factory})` adds typed
elements for one session only; registering globally would retype every existing
consumer's elements, which breaks readers that assert they receive a `Record`.

### Added `McapWriter.add_metadata` and `Message.stamped`

`add_metadata(name, kv)` writes an MCAP metadata record — where provenance
belongs, readable without decoding a message — and re-emits it into every rolled
part so each part stands alone. `Message.stamped(payload, t_ns, *, seq)` is the
write-side mirror of `message_class`. `McapWriter` also takes optional `profile`
and `library`; both default to what it already produced, so existing output is
unchanged.

### Added `visio_schema.build` — foxglove message builders

`pose_in_frame` · `joint_states` · `compressed_video` · `compressed_image` ·
`raw_image_mono16` · `camera_calibration` · `frame_transform`. Values in, protobuf
message out, so the same builder serves an MCAP write and a live bus send. Lives at
the package root because `visio_schema/foxglove/` is generated and gitignored.

`joint_states` mirrors `_JointStateAdapter`: `position` / `velocity` / `effort` are
`optional double`, so a name absent from its mapping is left **unset** rather than
written as 0.0 — otherwise "closed gripper at 0.0" and "the producer published no
width" collapse into each other on exactly the channel a policy acts on.

### Added `reader.elements(rows)` — the row pipeline, off any source

`Session` owns a *recording*: indexed metadata, topic-filtered chunk reads, several
files merged, the device prefix stripped. `elements` owns a row *stream* and does
none of that, which is what a live consumer can actually offer it:

    elements(read_mcap(path))     # replay
    elements(bus_rows(bus, sink)) # live, off a Visio bus sink

Both go through the same adapter table, message-class resolution, CPU decoder binder
and reorder heap — now shared rather than private to `Session` — so a live loop and a
replay of that loop's own recording produce the same elements and can be compared
group for group. `reorder_ns` is the lateness budget: for a file it covers chunk-seam
arrival overlap, for a bus it is the spread in cross-topic delivery jitter. A late
element is still yielded, out of order, never dropped.

### `av` is now a measured RANGE (`av>=14.2,<17`), not a floor

**Behaviour-affecting.** A different PyAV decodes a different H.265 frame set, so
the bound is measured rather than guessed: over 300 real ego access units, 12.3.0,
13.1.0, 14.x, 15.x and 16.x all decode to the *same* bytes and 17.0.0 / 18.0.0
differ — and since 16.1.0 and 17.0.0 share libavcodec 62.11.100, that is a PyAV
change, not an FFmpeg one. The floor is separate: `av.codec.hwaccel`, the display
transcoder's GPU probe, first exists at 14.2. Anything comparing two runs is void
if they crossed the upper bound. `tests/reader/test_av_pin.py` keeps the constant
in step with the pin.

New extras: `[reader]` (scipy, for the one lazy import in the extrinsics parse;
plus `av` to decode) and `[gpu]` (cupy + PyNvVideoCodec for NVDEC). `numpy`
becomes a base dependency. The MCAP surface stays in the default install; the
viewer's deps moved to `[display]` in 0.7.3, and `av` is pinned by each extra
that decodes rather than shared from there.

## 0.8.0 — 2026-08-19

### Added the `visio-seal-v1` sealed envelope + `visio-settings-qr`

A settings QR is a printed artifact handled by field operators, and today it
carries the OSS `secret_access_key` and the Wi-Fi passphrase in clear JSON —
its own generator says to "treat the printed code like a written-down
password". The operator is the adversary here: they hold the rig, the SD card
and the printout. So the secrets now travel sealed.

`visio_schema.crypto` is a new submodule implementing `visio-seal-v1`: X25519
+ HKDF-SHA256 + ChaCha20-Poly1305 in an ECIES-shaped construction, 56 bytes of
overhead. A fleet owner seals to a PUBLIC key published in this wheel
(`visio_schema/crypto/fleet_key.pem`); only a device carrying the private half
baked into its firmware can open the result. RSA-2048-OAEP was rejected at 256
B of overhead against a ~1800 B QR budget; RFC 9180 HPKE needs OpenSSL 3.2 and
the target board is on 1.1.1h. Every primitive was verified present in that
board's OpenSSL before the format was chosen.

`visio-settings-qr` is a new console script — the QR generator, which lived in
`visio-embedded/scripts/provision/` and now sits in the same repo as the
payload spec it implements. It seals by DEFAULT; `--plaintext` still emits the
legacy v1 form for firmware that predates sealing, and says what that costs.
New subcommands `keygen` (mint a fleet recording key), `fleet-keygen` and
`inspect` (read a code's cleartext half, no key required).

### Added `Command.set_recording_key` (tag 39) + `sealed` on Set/TestStorage (tag 8)

`SetRecordingKey` carries only an opaque envelope. The companion app relays
those bytes verbatim and cannot read them — it holds no key, because any key
shipped in an app bundle is extractable by the very operator being defended
against.

`SetStorage.sealed` and `TestStorage.sealed` carry the same envelope for the
storage secret, on the commands that already own that secret rather than in a
new god-command. Both, and equally: a credential the device will ACCEPT must
also be one it can be asked to TEST, or "test before save" breaks for exactly
the sealed flow. `secret_access_key` stays for v1 QRs and existing tooling.

All three are capped `max_size:384` in `nanopb.options`, and `bytes` needs
that cap for the same reason a `string` does — unsized, nanopb emits a
`pb_callback_t` and the firmware's static decode path silently never receives
the field. A C++ round-trip (`cpp/tests/test_control_nanopb.cc`) proves the
field really is a static array and that an oversized one fails the WHOLE
decode rather than truncating. The three fields share one oneof arm each, so
the 384 B is paid once, and `sizeof(Command)` grows from ~660 B to 1048 B.

The generator enforces that same bound before printing
(`payload.SEALED_MAX_BYTES`, pinned equal to the nanopb caps by a test):
repeated `--device` entries can push an envelope past 384 B, and since the
whole-payload gate is 1800 B the code would otherwise scan perfectly and be
silently discarded by every device.

### Added `DeviceState.recording_key_fingerprint` (35), `recording_encryption_required` (36), `seal_key_id` (37)

The fingerprint is 16 hex — SHA-256(key)[:8], deliberately the same 8 bytes
the `VREC` recording container carries in its header, so an admin comparing
"what my device reports" against "what opens this file" compares one string to
itself. The key itself is never echoed, the same discretion
`storage_access_key_id` already follows for a much lower-value secret.
`seal_key_id` is the capability probe: empty means firmware that predates
sealing, which lets a host tool warn before printing a code the target fleet
could never open.

### `qrcode` moved into a `qr` extra

`visio-settings-qr` seals, validates, inspects and mints keys with no
rasteriser — only the final `--out` render needs one. `pip install
visio-schema[qr]` adds it; the `dev` extra pulls it too so CI covers the
render path rather than only `--dry-run`. It was previously imported but
declared in no dependency group at all.

### `cryptography>=42` is now a core dependency

Unlike the viewer deps that moved OUT to a `display` extra in 0.7.3, this one
belongs in the base install: a sealed settings QR — and, next, an encrypted
recording — are artifacts a plain `pip install visio-schema` consumer has to
be able to open. It is ~4 MB, not ~600.

Purely additive on the wire (`make breaking` clean); the pinned public API in
`test_public_api.py` is untouched, since `visio_schema.crypto` and
`visio_schema.settings_qr` are advanced/internal submodules under this repo's
import model. MINOR rather than PATCH because `SetRecordingKey` is a new
top-level message type.

## 0.7.3 — 2026-08-19

### Added `Command.set_notice_volume` (tag 38) + `DeviceState.notice_volume` (tag 34)

App-facing loudness control for the voice notices a speaker-equipped board plays,
0-100. Persisted device-side, applied without a reboot; every notice is affected —
announcements, errors, and the recording heartbeat alike. 0 is a true mute: the
codec's gain floor is quiet but not silent, so the device skips playback instead.

`DeviceState.notice_volume` is `optional` for the same reason the toggles are
tri-state: absence covers speakerless boards and pre-volume firmware, so the app
hides the control instead of rendering one it cannot move — and 0 could not be the
sentinel here because it is a legal value (mute) as well as the proto3 default.
Purely additive; ships with the matching device firmware change.

### Moved the `visio-display` viewer deps into a `display` extra

`rerun-sdk`, `av`, `aiohttp` and `zeroconf` are no longer default dependencies —
they move to `pip install visio-schema[display]`. All four are imported lazily by
`visio_schema.display` alone (the wire codec never touches them), so a plain
`pip install visio-schema` ships the contract without ~600 MB of viewer libraries
(rerun-sdk + its pyarrow) that a stage image or training pipeline never opens. The
`visio-display` command still installs; run without the extra it exits with the
one-line `pip install 'visio-schema[display]'` fix instead of a traceback.

Not a wire-contract or public-API change (`test_public_api.py` untouched) — a
packaging fix bundled into this release. Consumers that run the viewer must add
`[display]`; consumers that only read the contract get a smaller install, no action.

## 0.7.2 — 2026-08-04

### Added `SetRecordingMeta.operator_id` (tag 9) + `SetRecordingMeta.environment_id` (tag 10)

Fleet identifiers — which operator account and which environment/site a rig is
capturing under — persisted device-side beside the existing recording-metadata
defaults and stamped into every new session's `session.json` and `visio.capture` MCAP
record. Nothing user-facing sets them: provisioning tooling and fleet scripts do, over
this same command.

Both are `optional` (proto3 presence), and that is the point rather than a style
choice. A client sends `SetRecordingMeta` whole and the device replaces the stored
text with what arrives, so a plain field would be cleared by every app or device-web
"Set" — wiping an id no UI shows and nobody there can restore. **Absent keeps the
stored value; present replaces it; present-but-empty clears it.** Existing clients
send neither and so can no longer clobber them.

Purely additive: an old device ignores both tags, and an old client's messages decode
unchanged. Ships with the matching firmware producer change.

## 0.7.1 — 2026-08-03

### Added `Command.set_recording_heartbeat` (tag 37) + `DeviceState.recording_heartbeat` (tag 33)

App-facing toggle for the tick-tock voice heartbeat a speaker-equipped board plays
while recording. Persisted device-side, applied without a reboot; only the heartbeat
is affected — start/stop announcements and error notices keep playing.

`DeviceState.recording_heartbeat` is tri-state (like `audio_recording` /
`status_report`): `UNSUPPORTED` covers speakerless boards and pre-toggle firmware, so
the app hides the switch instead of rendering one it cannot move. Purely additive;
ships with the matching device firmware change.

### Added `visio_schema.v1.sensor.SystemHealth.disk_total_bytes` (tag 10)

Total size of the recording volume — the denominator that `disk_free_bytes` (tag 6) has
always lacked. A consumer holding only the free byte count cannot say how full the card
is; the app's storage row wants "N of M free", and `DeviceState.disk_free_pct` carries
only a rounded percentage.

Both disk fields are emitted only when there is a real recording medium to measure — a
device whose recording root has degraded to its own rootfs (card yanked, or never
present) sends neither, rather than reporting the rootfs's geometry as the card's.

Purely additive: an old consumer ignores tag 10, and a new consumer treats an absent
`disk_total_bytes` exactly as it already treats an absent `disk_free_bytes`. Ships with
the matching firmware producer change.

### Changed (docs) `TestStorage` — credential probe is a list, not a HEAD

No wire change — the comment now matches what the device does. It validates storage
credentials with a `max-keys=1` list under the recordings prefix instead of a HEAD of
the bucket, so the key needs only put + list grants (on Aliyun OSS: no
`oss:GetBucketInfo`), and the probe exercises exactly the grant the app's cloud
recordings list depends on.

**The required grant changed with it**, which the "no wire change" above does not cover:
a key minted for the new probe has no `oss:GetBucketInfo`, so firmware older than this
release — which HEADs the bucket — fails its storage Test against that key. Re-issuing a
fleet's device policy is therefore coupled to its firmware version.

## 0.7.0 — 2026-08-01

### Changed (BREAKING) `visio_schema.v1.sensor.CameraFrameInfo` — one join key

Trimmed to a single identifier contract. `timestamp` is now the **only** join key and is
unique per stream *by construction*; `isp_frame_id` survives as a diagnostic only.

- **Removed `frame_id` (tag 2)** — a coordinate frame NAME (the ROS/foxglove
  `Header.frame_id` convention), copied from the sibling video topic. Exposure and gains
  are not expressed in any coordinate frame, so it anchored nothing, and its similarity to
  `isp_frame_id` (a counter) actively misled. Number and name reserved.
- **Removed `vi_time_ref` (tag 4)** — the drain frame's counter, published so
  `vi_time_ref != isp_frame_id` could flag a substitute-stamped entry. The producer no
  longer substitute-stamps at all, and on real recordings that flag was aliased with the
  healthy case: a one-frame drain latency is the normal majority state, so the inequality
  distinguished nothing. Number and name reserved.
- **Join rule corrected.** The 0.6.12 rule described a fallback path — an entry the
  producer could not bind to its frame was stamped with the *drain* frame's PTS. That
  structurally manufactured duplicate timestamps on a measurable fraction of frames, because the
  substitute PTS is also some other entry's correct one. The producer now **drops** an
  entry it cannot bind, so every entry on the wire carries its own frame's PTS and
  `timestamp` is a safe equality join. A dropped or lost entry shows as an `isp_frame_id`
  gap, which consumers should interpolate across rather than join on.

**Safe to break:** no consumer joins on the removed fields — `CameraFrameInfo` is
referenced only by the firmware that produces it. (Recordings carrying the stream do
exist, from boards with the frame-info stream enabled; they simply carry two fields nothing
reads, and a 0.7.0 consumer ignores them.) Ships with the matching firmware
producer change, which is what makes `timestamp` unique by construction.

## 0.6.12 — 2026-07-28

### Added `Command.set_recording_destination` (tag 36)

- Selects device/SD or phone-only recording behavior. Phone mode is leased so
  disconnecting the controlling app automatically restores device recording.

### Added `visio_schema.v1.sensor.CameraFrameInfo` — per-frame exposure + sensor timing (wire-compatible)

- **New payload type** on `/<device>/camera/<idx>/frame_info`, a sibling of the
  `CompressedVideo` topic: exposure actually in effect for the frame
  (integration time, analog/digital/ISP gains, ISO, integration lines) plus the
  sensor timing that makes any clip self-contained for rolling-shutter work
  (HTS / VTS / pixel clock — line time = `line_length_pixels /
  (pixel_clock_mhz * 1e6)`).
- **Deliberately a sibling topic, not a field on `foxglove.CompressedVideo`.**
  That schema is adopted as-is from the pinned foxglove-sdk submodule
  ([foxglove_compat.md](docs/protocol/foxglove_compat.md)); a same-name superset
  would collide in any consumer's descriptor pool that also loads the official
  definition. A sibling is also independently filterable via `SetStreamPolicy`.
- **Join rule**: `timestamp` is byte-identical to the described frame's video
  message — a plain equality join. The producer drains its ISP stats queue every
  frame and binds each entry to its frame by exact counter match against recent
  capture history (self-validating — no assumed offset); an unmatched entry
  (unknown-SDK safety net) is stamped with the drain frame's PTS and flagged by
  `vi_time_ref != isp_frame_id`. `vi_time_ref - isp_frame_id` doubles as the
  drain latency in frames.
  **⚠️ Superseded by 0.7.0** — real recordings showed the fallback produces
  duplicate timestamps and the flag is aliased with the healthy case. See above.
- New message on a new topic: wire-compatible in both directions. Old consumers
  ignore the unknown channel; the announce self-describes it for new ones.

## 0.6.11 — 2026-07-27

### Added `Heartbeat.client_id` (tag 5) — stable sender identity (wire-compatible)

- **New optional field on the beacon**: a per-install identity of the SENDER,
  constant across reconnects, transports and app restarts. `""` = not reported,
  so every existing client keeps working unchanged.
- **Why**: a device that allows one client at a time cannot otherwise tell "my
  phone is back" from "a second phone wants the board". A link dropped without a
  FIN — Wi-Fi provisioning (AP→STA), reset-to-hotspot, an app restart — leaves a
  socket its owner has already abandoned, and refusing the owner's next
  connection locks them out of their own device ("Device in use") until
  TCP_USER_TIMEOUT reaps the corpse, or indefinitely while the owner still holds
  both networks.
- **On the beacon** because it is the one message every healthy client already
  sends at 1 Hz, so identity costs no extra round trip. It therefore arrives
  shortly *after* accept; consumers resolve occupancy when it lands rather than
  at accept time.

## 0.6.10 — 2026-07-27

### Added `Command.clear_camera_tuning` (tag 35) — erase a unit's per-unit camera tuning (wire-compatible)

- **New no-field Command body `ClearCameraTuning`**, the counterpart to
  `SetCalibration{camera_tuning}`. A new per-unit white-balance correction cannot be
  measured on top of a live one (the measurement reads the residual *after* the
  correction), so the device now **refuses** a `camera_tuning` write while a correction
  is applied — `CommandResult{ok=false, error_code="correction_active"}`. Clearing erases
  the stored record and the device restarts so the next boot comes up uncorrected — the
  clean baseline a re-measure needs.
- **Deliberately its own command, not an empty `SetCalibration`.** The `camera_tuning`
  artifact requires ≥1 point and its write path is exactly what the gate blocks, so
  "clear" has to be a separate, ungated verb. Empty body — tuning is one record per unit.
- Works on **sealed units** (bus only, no adb), like the rest of the calibration path.

## 0.6.9 — 2026-07-26

### Added `Command.set_status_report` (tag 34), `SetStorage/TestStorage.status_prefix` (tag 7), `DeviceState.status_report` (tag 31) + `storage_status_prefix` (tag 32) — periodic device status reports

Devices can now periodically PUT a health snapshot (plus a low-res camera JPEG) to
the customer's S3/OSS bucket, so a fleet owner can see which units are alive,
aimed, hot, or filling their card without touching them.

- **`SetStorage.status_prefix` / `TestStorage.status_prefix`**: a SECOND key prefix
  over the SAME credentials. The recordings leg (`prefix`) and the status leg are
  independent — a device may do recordings only, status only, or both. Empty means
  the device default, `status/`. Deliberately a sibling of the recordings subtree,
  not nested inside it: the two want different lifecycle rules and different read
  grants, and health JSON must not appear where a recordings-ingest pipeline walks.
- **`Command.set_status_report`**: `SetStatusReport { enabled }`, the runtime
  on/off switch, persisted device-side. Separate from `SetAutoUpload`, which gates
  the recordings leg; the two share credentials and nothing else.
- **`DeviceState.status_report`**: **tri-state**, not a bool, for the same reason
  as `audio_recording` — `UNSUPPORTED` covers both pre-status-report firmware and
  status reporting disabled in the board config, letting the app hide a control it
  cannot move rather than render a switch in the wrong position.
- **`DeviceState.storage_status_prefix`**: echoed so the app can show where health
  reports land.

Wire-compatible in both directions: all four are new optional fields on new tag
numbers. Old apps ignore them; new apps see `UNSUPPORTED` / empty from old
firmware, which is exactly the "feature absent" reading.

NOTE on tags: an earlier draft of this feature targeted `Command` tag 33 and
`DeviceState` tag 30. Both were taken by `forget_wifi` / `wifi_networks` in 0.6.8
while this was in progress — re-derived to 34 and 31/32. Always re-check against
`origin/main` before claiming a tag; see the 0.4.x note about `set_notice_lang`
having to move 26 → 27 for the same reason.

## 0.6.8 — 2026-07-26

### Added `Command.forget_wifi` (tag 33) + `DeviceState.wifi_networks` (tag 30) — many remembered networks

- **`DeviceState.wifi_networks`**: `repeated WifiNetwork { ssid }`, **newest first** — the
  ordered set the device walks whenever it is offline. Index 0 is the most recently
  joined. Previously a device remembered exactly one network and every join erased the
  previous one, so a rig carried between a factory floor, a lab and a hotspot had to be
  reprovisioned on every move.
- **`ConnectWifi` (tag 14) is unchanged on the wire but gains a documented side effect**:
  a successful join puts its SSID at the FRONT of the list, moving it (and replacing the
  stored passphrase) if it was already there. There is deliberately **no reorder command** —
  joining *is* the reorder, so there is no second way for host and device to disagree
  about the order.
- **`ForgetWifi { ssid }`**: removes ONE entry. A **list edit, not a radio action** — even
  when it names the network the device is currently on, the association survives, so the
  caller's link survives and the ack actually gets back. `ResetToAp` remains the "leave
  now" verb and is now documented as forgetting **all** of them. Idempotent: an unknown
  ssid answers `ok=true`, so two clients rendering the same polled list cannot race into a
  spurious failure.
- **No passphrase is ever carried outbound.** `WifiNetwork` has no field for one and never
  will — the rule `storage_access_key_id` already follows for the S3 secret.
- **No `connected` flag** on an entry: compare its ssid against `wifi_ssid` (meaningful
  only while `wifi_state == WIFI_STATE_STA`). One source of truth, so nothing can go stale
  against the actual connection.
- **Reading an empty list**: proto3 gives `repeated` no presence, so "old firmware", "this
  device manages no networks" and "the device is on a network it cannot manage" (a
  WPA-Enterprise or hidden block in its stored config) are indistinguishable — and all
  three mean the same thing to a client. An empty list next to a **non-empty `wifi_ssid`**
  is *"this network exists but I cannot manage it"*, never *"nothing is saved"*: render the
  one network you know about and hide the per-entry forget. Do not probe with `ForgetWifi`;
  its `unsupported` is a permanent refusal.
- **nanopb**: `ForgetWifi.ssid` is `max_size:33`, matching `ConnectWifi.ssid` so a 32-octet
  SSID cannot be accepted by one and truncated by the other. `wifi_networks` is
  `FT_POINTER` — a fixed array would add bytes to *every* `CommandResult` ack forever to
  carry a list that is usually one entry, and the malloc-free rule governs the inbound
  `Command` decode path, which this does not touch.
- The device caps what it stores (a runaway backstop, not a wire limit — nothing decodes
  into a fixed array), so unlike `SetStreamPolicy.rules` the bound is **not** part of this
  contract.

## 0.6.7 — 2026-07-25

### Added `Command.set_stream_policy` (tag 32) — the generic per-connection stream filter

- **New `SetStreamPolicy { repeated Rule { topic, drop, max_rate_hz } }`**: one
  ordered, first-match-wins list saying which streams a connection wants and how
  fast, addressed by **topic glob** rather than by message class. It replaces the
  connection's policy outright (no merging), and a connection that never sends one
  gets everything at full rate — so a lost command still costs bandwidth, never
  data, and a client recording from the live stream stays lossless by not asking.
  `target_device` is ignored: a policy describes one link, so it applies at the hop
  it arrives on (on a suit, the hub→phone leg that actually binds).
- **Why**: the two knobs it replaces keyed off a *message flag* (`bulk`,
  `decimatable`), never the topic, so "camera 0 yes, camera 1 no" was inexpressible
  and the raw IMU bundles — which carry neither flag — could not be shed at all. A
  phone preview renders one camera at ~15 Hz but was pulling both H.265 eyes plus
  the full IMU set.
- **Glob grammar**: leading `/` stripped from both sides, then `*` matches exactly
  one path segment and `**` matches zero or more segments at any position.
  Everything else is a literal segment; there are no partial-segment globs. Patterns
  are re-resolved whenever a peer learns a channel, so a rule covers leaves a hub has
  not discovered yet. Prefer a **leading** `**` when the depth is not yours to know:
  relayed leaf topics normally arrive unchanged, but a relay MAY namespace them under
  the leaf's `device_name` (an opt-in relay setting, off by default, opted
  into for multi-device bring-up). `**/camera/0` matches both forms.
- **`max_rate_hz` is ignored for camera video.** H.265 is inter-coded: shedding
  arbitrary P-frames costs the decoder its reference chain and blanks the viewer for a
  whole GOP. Video is keep-or-drop; capping is for streams whose messages stand alone.
- At most **12 rules** — the bound the device's malloc-free decode struct is sized
  for. A longer list fails to decode as a whole and carries no `command_id` to report
  against, so it is part of the contract.

### `CommandResult`: an unrecognized DIRECTED command must be refused, not ignored

- A receiver now MUST answer a Command naming it in `target_device` even when it
  does not implement it — `ok=false, error_code="unsupported"` — and callers must
  treat that code as PERMANENT (no retry). Broadcasts (empty `target_device`) stay
  silent, since they reach every leaf behind a hub and N replies to one
  `command_id` is worse than none.
- **Why**: silence is indistinguishable from a slow link, so a newer host spends
  its full command timeout *and* its retry budget on something that can never
  succeed — against firmware predating tag 32 the app's stream-policy gate did
  exactly that, then silently gave up, losing the non-video-screen pause and the
  join-keyframe with only a console warning. This makes a version mismatch fail
  fast and legibly instead of on a stopwatch.
- Wire-compatible: no field or tag changes, only a contract the `error_code`
  string already had room for.

### Deprecated `set_video_streaming` (23) and `set_imu_live_rate` (31)

- Both are marked `deprecated` and are now **sugar over the policy**, not a second
  mechanism: a receiver expands `SetVideoStreaming{false}` into "drop every
  `foxglove.CompressedVideo` channel" and `SetImuLiveRate{hz}` into "cap every
  `Quaternion` channel", using the schema names the registry already carries. Fielded
  app builds are unaffected; old and new clients share one enforcement path.
- Transport (internal, unpinned): `Endpoint::SetBulkPaused` / `SetLiveRateHz` are
  **removed** in favour of `SetStreamPolicy(shared_ptr<const ResolvedStreamPolicy>)`,
  and `FramedFdEndpoint::Send` now has a single filter gate instead of two. The filter
  still runs before `EncodeFramed`, so a shed frame costs no CPU. `RequestBulkFlush()`
  absorbs the old pause-shed: it is called on the policy edges where video stops (shed
  the backlog) or resumes (drop pre-join video ahead of the keyframe).
- **Recording sinks are untouched by any of this.** `SetStreamPolicy` is a no-op on
  the `Endpoint` base and only `FramedFdEndpoint` overrides it, so a viewer thinning
  its own preview cannot thin an MCAP — the reason the filter is per-endpoint.

## 0.6.6 — 2026-07-24

### Added `Command.set_imu_live_rate` (tag 31) — per-connection IMU live-rate cap

- **New `SetImuLiveRate { uint32 rate_hz }`** on the Command oneof, scoped to
  the sending connection exactly like `SetVideoStreaming`. Caps the live
  delivery rate of per-sample derived IMU streams (the fused quaternions) to
  that endpoint only. `0` — and a fresh connection — mean full rate, so a
  client that records from the live stream and never asks stays lossless.
  Raw IMU bundles and on-device recordings are never affected. Wire-compatible
  MINOR addition; an old device ignores the unknown body, an old app simply
  never sends it.
- Transport (internal, unpinned): framed sinks now encode each outbound
  message once and fan the shared framed buffer out by refcount; the control
  outbox batches its drain (one write per pass instead of one per ~470 Hz IMU
  message); a sink whose link accepts nothing for 3 s with bytes pending
  stops paying to frame bulk/decimatable traffic until the reader returns;
  accepted TCP connections carry `SO_KEEPALIVE` + `TCP_USER_TIMEOUT` (~10 s)
  so a vanished peer frees its endpoint promptly.

## 0.6.5 — 2026-07-24

Tooling and C++ library only — **no proto or wire change** (`make breaking` clean
against `main`). Cut as the first tag since `v0.4.2`, so it also ships the
accumulated `0.5.0`–`0.6.4` (see those entries), including the **breaking `0.6.0`
`ImuCalibration` slim**.

### `McapWriterEndpoint` survives a storage failure instead of terminating (C++)

- The writer thread had no exception handling. `McapWriter` throws when it cannot
  open the next part, so a card that fills up — or that the kernel flips read-only
  after an integrity error — threw out of the thread's entry function, which is
  `std::terminate`. A card that goes read-only mid-recording therefore took down
  the whole process on the next part rotation rather than failing the recording
  alone.
- The failure is now caught and **latched** behind a new `write_failed(reason)`
  query; the thread stays alive to shed what is queued so `Send()`/`Stop()` stay
  well-behaved, and the owner polls the latch and stops the recording. `Stop()`
  guards `Close()` the same way — it runs from a `noexcept` destructor, and losing
  a footer costs one part's index, which the uploader's torn-part repair recovers.
- Not routed through `on_closed`: that contract means "fixed link hit EOF, detach
  me", a different thing from "storage died, stop recording", and a write-only
  sink ignores both callbacks.

### `visio-display --serve`: load & replay a local MCAP file (launcher)

- New "Recording / MCAP file" source replays a local recording into the same
  Foxglove WebSocket bridge, reusing the existing H.265→JPEG decode fallback so
  replayed video transcodes unchanged for browsers that can't decode HEVC. The
  file is opened by path (nothing is uploaded); a server-side file browser
  (`GET /api/fs`, `POST /api/mcap`) picks it, since a browser can't hand the
  server a filesystem path.
- Also fixes a latent launcher bug: `_run` passed a zero-arg `on_closed`, but the
  fd and MCAP-reader endpoints call `on_closed(self)`, so a replay EOF (or a live
  TCP unplug) would `TypeError`; a terminal "ended" state now replaces the stale
  "streaming" a finished source reported.

## 0.6.4 — 2026-07-23

### Added `SetCalibration.camera_tuning` — per-unit camera measurement (wire-compatible)

- **New `visio_schema.v1.calibration.CameraTuning` (`WbMeasurement` + `WbPoint`)**,
  carried on the `SetCalibration` artifact oneof at **tag 15**, `sensor_kind =
  CAMERA`. Optics vary unit to unit, so one per-model tuning cannot be
  correct for every part; this is how a fixture tells a device what its own
  optics measured.
- **Set-only — the first `SetCalibration` artifact that is never re-published.**
  Nothing downstream consumes it, so it is persisted and applied but has no
  `/<dev>/...` topic. Consequence for callers: the `CommandResult` is the *only*
  acknowledgement, with no 1 Hz re-broadcast to confirm against.
- **Points are the only vocabulary.** There is no separate "apply this
  multiplier" field, because two ways of stating a correction can disagree and
  nothing would arbitrate. With `awb_mode = LIVE` a correct pipeline renders a
  neutral target at `rg = bg = 1.0` — that is what AWB is for — so a point's
  `rg` *is* the residual error, and a chosen red gain of G is simply the point
  `rg = 1/G`. A later fixture measurement then replaces it at the same CCT
  without the record changing shape. At least one point is required.
- **Carries measurements and nothing else.** The model that extends a
  measurement across colour temperature and the resulting pipeline values live on
  the device, so improving either is an OTA rather than a re-push of every unit.
- **Indexed by CCT**, not by illuminant name or a pipeline-side light-source slot,
  so changing that light-source list does not reinterpret stored records.
  `mired` is absent (derivable as `1e6/cct`; carrying both invites a record whose
  two indices disagree).
- **One record per unit, not per camera.** `sensor_index` is still required by
  `SetCalibration` but selects nothing here: the correction applies to the unit as
  a whole, so a per-camera artifact would have promised a granularity the hardware
  does not offer.
- **`lens_model` / `lens_batch` are the only identity fields on the wire**,
  because the lens is the one thing no device can sense. `lens_model` is required;
  `lens_batch` is recorded and logged but **never gates**, since correcting a unit
  from a new lens batch is the entire purpose.
- **Deliberately NOT on the wire**: the sensor and the tuning revision. A
  host tool can observe neither, so a value it sent would be an assertion about
  state it cannot see. The device stamps its own when it stores a record and
  re-checks at apply, catching a reflash between calibration and use.
- Field numbers 2-4 reserved on `CameraTuning` for lens-shading, black-level and
  defect-pixel artifacts.

## 0.6.3 — 2026-07-21

### `SetAudioRecording` — turn mic capture off without a reboot (wire-compatible)

- **New `SetAudioRecording` command (tag 30).** Enables/disables microphone
  capture reaching recordings, persisted device-side and applied live. Both the
  device's own MCAP and the phone-side MCAP record what reaches the bus, so the
  one switch covers both; a recording made while disabled has no audio channel
  at all rather than an empty one. Only mic-equipped boards accept it — every
  other device rejects it, as with `SetNoticeLang`. Default enabled, so existing
  units are unchanged by an upgrade.
- **New `DeviceState.audio_recording` (tag 29), a tri-state enum.**
  `UNSUPPORTED` (0) covers both "no mic on this board" and "firmware predating
  the toggle", so a host can hide the control rather than guess. Deliberately
  not a bool: proto3 would hand an old device's `false` to the host, which would
  then show the switch OFF while that device was in fact recording audio.
- Address `SetAudioRecording` to a specific device. An empty `target_device` is
  a broadcast, which on a suit would flip every mic-equipped board at once.

## 0.6.2 — 2026-07-17

### `SetTime` carries the host GPS fix (wire-compatible)

- **New `SetTime` fields `latitude` (3) / `longitude` (4).** The boards have no
  GNSS receiver, so the phone's fix rides the same on-connect push as the wall
  clock. A non-zero fix is persisted into the recording-metadata sidecar (the
  same coordinates `SetRecordingMeta` carries) and stamped into every new
  session's metadata; 0 = no fix, the device keeps its stored coordinates.
- **Clarified `SetRecordingMeta.latitude/longitude` keep-on-zero semantics.**
  A 0 coordinate keeps the stored value instead of clearing it (text fields
  still clear on empty) — a host without a fix must not wipe the last known
  position.

## 0.6.1 — 2026-07-17

### Added `Command.reset_to_ap` (wire-compatible)

- **New Command body `ResetToAp` (tag 29, no fields).** Forgets the provisioned
  Wi-Fi STA credentials and returns the device to its setup soft-AP. A one-shot
  action, not a mode: the stored credentials are erased (no rejoin on the next
  boot), any STA association is dropped, and the AP comes back up.
- Like `ConnectWifi`, the result usually never reaches a caller on the STA link
  — the device tears that link down to switch radios (it cannot hold an AP and an STA association at once),
  so a post-send transport drop means success, not failure.

## 0.6.0 — 2026-07-16

### Slimmed `ImuCalibration` to noise-model + sync only (BREAKING)

`ImuCalibration` now carries **only** what the system owns and a consumer's
filter needs: `accel_noise_density` (14), `gyro_noise_density` (16),
`update_rate_hz` (18), and `time_offset_to_cam0_s` (21). Everything else is
**removed and its tag reserved**:

- **Per-axis bias/scale (tags 1-12).** Scale is factory-trimmed per part and was
  only the redundant diagonal of the misalignment matrix; bias is a runtime
  *state* (re-randomized each power-up, drifting in-run), estimated online by the
  consumer's filter — never a stored constant. Nothing ever applied these.
- **Bias random walk (`accel_random_walk` 15, `gyro_random_walk` 17).** A
  stochastic noise strength that depends on the host board / bandwidth /
  vibration, not a per-unit constant — left to the consumer's process-noise
  default (or an in-situ Allan run). Not on any MEMS datasheet.
- **Scale-misalignment intrinsics (`accel_misalignment` 19, `gyro_misalignment`
  20, `gyro_g_sensitivity` 22, `gyro_to_accel_rotation` 23).** Reverts the
  0.5.x scale-misalignment work: for factory-trimmed parts the residual isn't
  worth storing, and the on-device store never applied it.

Removing fields trips `buf breaking` (`FIELD_NO_DELETE`); pre-1.0 that is a MINOR
bump per [`versioning.md`](docs/protocol/versioning.md). Wire impact is benign:
old readers decode the dropped scalars as their proto3 default (bias identity is
0 — harmless; scale isn't 1, but nothing multiplies by it), and the device's JSON
store ignores unknown/stale keys, so an old `calibration.json` still loads. Tags
1-13, 15, 17, 19, 20, 22, 23 are reserved so nothing reuses them.

## 0.5.2 — 2026-07-14

### Added `RecordingEntry.damaged` (wire-compatible)

- **New field `RecordingEntry.damaged` (tag 16, bool).** Marks a session whose
  non-active `.mcap` part lacks the end magic (truncated by a power cut /
  card removal mid-recording). Such parts are skipped by auto-upload; the app
  lists them separately with recovery guidance.

## 0.5.1 — 2026-07-14

### Added `Command.set_resolution` (wire-compatible)

- **New Command body `SetResolution` (tag 28, `width`/`height` uint32).**
  Persists the camera capture resolution (all cameras) to a device-side
  sidecar; takes effect on the next boot, like `SetBitrate`. Unsupported
  geometries snap to the sensor's default mode at boot.
- **New `DeviceState.video_width`/`video_height` (tags 27/28).** Echo the
  persisted resolution the same way `video_bitrate_kbps` echoes bitrate.

## 0.5.0 — 2026-07-14

### Merged main (S3/OSS auto-upload) into dev — `SetNoticeLang` retagged (BREAKING vs 0.4.2)

- **`Command.set_auto_upload` (tag 26, `SetAutoUpload`)** and the S3/OSS
  auto-upload surface from main (`CommandResult.storage_access_key_id`,
  MCAP capture-meta record) are now on dev. Tag 26 is owned by the shipped
  `SetAutoUpload`.
- **BREAKING: `Command.set_notice_lang` moved tag 26 → 27.** 0.4.2 assigned
  `SetNoticeLang` tag 26, colliding with main's released `SetAutoUpload`.
  Voice notices only exist on dev firmware, which must be rebuilt against
  this version; shipped (main-line) devices are unaffected.

## 0.4.2 — 2026-07-10

### Added `Command.set_notice_lang` (wire-compatible)

- **New Command body `SetNoticeLang` (tag 27, `lang` string; moved from 26
  when merging main, whose shipped `SetAutoUpload` owns tag 26).** Selects the
  language of a device's spoken voice notices (boards with a speaker). Applied
  immediately and persisted device-side; unknown languages fall back to the
  device default (English). Speakerless boards accept and ignore it. Sent by
  the companion app with the phone locale after connecting.

### Launcher host-side video decode (no wire-contract change)

- **`visio-display --serve` now decodes the device's H.265 on the host** so browsers that
  can't render HEVC (e.g. Edge/Chrome on Windows without the HEVC extension) still show
  video. It auto-detects a GPU decoder (D3D11VA/DXVA2/VideoToolbox/NVDEC/QSV/VAAPI/…) with
  a slice-threaded software fallback and re-encodes each frame to JPEG on per-camera worker
  threads, off the transport reader. Chain: browser WebCodecs H.265 → PyAV hardware decode
  + JPEG → PyAV software decode + JPEG.
- **Honest "slow video" UI.** Host-side decode — hardware *or* software — is not real-time,
  so the page flags it in red while transcoding and points to a plain, per-OS guide to
  install the browser's native HEVC support (Windows → the free Microsoft Store HEVC Video
  Extensions) for smooth, live video. en + zh.
- **Free-port launcher** — the server always auto-picks free WebSocket/HTTP ports, so a new
  launch never collides with a stale one on a fixed port.

No `.proto`/schema change from the launcher work — existing readers are unaffected.

## 0.4.1 — 2026-07-07

### Added `DeviceInfo.equipment_type` (wire-compatible)

- **New field `DeviceInfo.equipment_type` (tag 7, `string`).** Carries the device's
  logical role — `ego`, `glove_left`, `glove_right`, `gripper_left`, `gripper_right` —
  the leading topic segment for its channels. This was formerly implicit in
  `device_name`, but the Visio firmware repurposed `device_name` to the per-unit
  `GILABS-<code8>` label (the addressable name the app shows / targets via
  `Command.target_device` + OTA), leaving no explicit field for the role. `equipment_type`
  restores it: hubs forward it end-to-end alongside the other identity metadata.
- Threaded through the C++ `ChannelRegistry` (`DeviceView`, `Encode`/`Decode`,
  `SetMetadata`, `SelfInfo`) and the Python registry (`ChannelRegistry(... , equipment_type=...)`,
  `self_info()`). Empty by default, so a device that omits it is unchanged on the wire.

New optional field with a new tag number — wire-compatible in both directions, so a
**PATCH** bump per [`versioning.md`](docs/protocol/versioning.md). Old peers ignore the
field; new peers read empty when it is absent.

## 0.4.0 — 2026-07-07

### Removed cross-device exposure-grid sync (breaking)

- **Removed `service/exposure_sync/ExposureGrid`** and its `.proto`. Cross-device
  exposure alignment no longer rides a published/relayed grid; each device now follows a
  statically-configured phase on its heartbeat-synced clock independently, so no wire
  message is needed. (Added in 0.3.0; had no production users.)
- **Reserved `CONTROL_STREAM_EXPOSURE_SYNC = 6`** (number + name) in `wire.ControlStream`,
  mirroring the retired-`TIMESYNC` precedent. `FIRST_DYNAMIC` and all other ids are
  unchanged. `EXPOSURE_SYNC` is dropped from the `visio_schema.wire.control` facade and
  from `LINK_LOCAL_CONTROL`.

Deleting the `ExposureGrid` message trips `buf breaking` (message removal); pre-1.0 that
is a MINOR bump per [`versioning.md`](docs/protocol/versioning.md). Old peers never emitted
the stream, so nothing on the wire changes for them.

## 0.3.2 — 2026-07-04

### Launcher UX (no wire-contract change)

- **`visio-display --serve` "Current settings" auto-refresh** — the DeviceState header now
  polls `GetState` on a timer (DeviceState is pull-only, not streamed), so it stays live
  without the manual Refresh button, which is removed. The editable form fields are left
  untouched by the refresh so an in-progress edit isn't clobbered.

## 0.3.1 — 2026-07-04

### Tooling + fixes (no wire-contract change)

- **`visio-display --serve` device config** — configure a discovered device from the
  launcher: Wi-Fi (scanned host-side, then provisioned to the device), set clock, camera
  bitrate, default recording metadata, identify, and format SD; plus a current-state
  header. Config commands ride the same bidirectional connection as the live stream, with
  a Windows-compatible endpoint.
- **Recording MCAP parts open `O_CLOEXEC`** so their fds don't leak into forked child
  processes (fixes SD reformat aborting with the card still busy).

No `.proto`/schema change — existing readers are unaffected.

## 0.3.0 — 2026-07-02

### Cross-device exposure-grid sync (additive)

- **`CONTROL_STREAM_EXPOSURE_SYNC = 6`** (link-scoped) — new control stream for
  aligning camera exposures across hub-connected devices.
- **`service/exposure_sync/ExposureGrid`** — `{anchor_mono_ns (in hub clock),
  period_ns, source_device}`. A hub-connected group locks each device's exposures
  onto a shared periodic grid; one device is the source/master, the rest follow.
  `source_device` is bounded (`max_size:32`) so it decodes into a static struct.

New enum value + new `.proto` + new message type; existing readers ignore them, so
this is non-breaking (MINOR).

## 0.2.2 — 2026-07-02

### `FormatStorage` command (additive, wire-compatible)

- **`Command.format_storage = 25`** (`FormatStorage { string fs_type = 1; }`) —
  reformat + re-mount the recording SD card over the bus, for sealed units with
  no shell (manufacturing quality-check). `fs_type` empty = preserve the card's
  current filesystem (ext4/exfat/vfat); explicit type forces one. Answered by a
  `CommandResult` (ok + `DeviceState`).

## 0.2.1 — 2026-06-22

### `SystemHealth.realtime` wall-clock field (additive)

- **`SystemHealth.realtime = 9`** — device wall-clock timestamp, so consumers can
  read the board's real time (the boards boot to 1970 until SetTime).

### Camera bitrate control (additive, wire-compatible)

- **`SetBitrate` command** (`Command.set_bitrate = 24`) — sets the camera H.265
  target bitrate (kbit/s) for all cameras. Like `SetAutoStart`, the device
  persists it and applies it on the next boot.
- **`DeviceState.video_bitrate_kbps = 23`** — echoes the persisted bitrate so a
  client can show the active value.

Both are additive (new oneof body + new field); existing readers ignore them, so
this is non-breaking.

## 0.2.0 — 2026-06-20

### Packaging & tooling

- **PyPI packaging.** `visio-schema` now builds as a proper sdist + per-version
  wheels and publishes to PyPI on a `visio-schema-v*` tag via Trusted Publishing
  (`.github/workflows/wheels.yml`). Added `make sdist` / `make dist`, project
  metadata (readme, classifiers, URLs), a `py.typed` marker, and `MANIFEST.in`.
  See [`docs/publishing.md`](docs/publishing.md).
- **`visio-display` command.** The live viewer moved from `examples/python/` into
  the package (`visio_schema.display`) and installs as the `visio-display` console
  script (also `python -m visio_schema.display`).
- **One default install — no feature extras.** MCAP read/write and the viewer's
  dependencies (serial, Foxglove, Rerun, H.265 decode) are now base dependencies,
  so `pip install visio-schema` is all you need; the former `mcap` / `display`
  extras are gone.

### Timesync folded into the heartbeat beacon

- **Removed the standalone timesync exchange** (`timesync.v1` package and
  its dedicated stream). The NTP-style exchange now rides the heartbeat
  beacon on the hop-local `CONTROL_STREAM_HEARTBEAT` control stream — one
  message does both liveness and clock-offset estimation.
- **`Heartbeat` gains the beacon fields**: `tx_mono_ns` (1),
  `echo_tx_mono_ns` (2), `echo_rx_mono_ns` (3); `queue_depth` is now (4).
  An initiating beacon carries only `tx_mono_ns`; a responder replies
  immediately, echoing the peer's send and stamping its receive time. The
  initiator closes the loop with a min-RTT-filtered midpoint estimate.
  See [`docs/protocol/timesync.md`](docs/protocol/timesync.md).
- Peers are keyed by the **endpoint a beacon arrives on** (control streams
  are hop-local; the wire Header has no device field).

> Part of the broader wire redesign in this version (static `StreamKind`
> enum + `DeviceClass` addressing → dynamic `stream_id` + `ControlStream`
> + Foxglove-style channel discovery). That redesign is documented
> separately; this entry covers only the timesync→heartbeat merge.
