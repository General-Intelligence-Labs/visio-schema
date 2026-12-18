# Stream → payload type binding

How a wire stream maps to its payload protobuf type and MCAP/Foxglove schema.

With **dynamic, string-named streams** there is no compile-time `StreamKind`
enum and no generated stream table. A stream is identified globally by its
**topic** and described at runtime by a `Channel` (mirrors the Foxglove channel),
carried in the periodic `DeviceInfo` announce:

```protobuf
message Channel {
  uint32 id = 1;               // per-link stream_id label
  string topic = 2;            // /glove_left/imu/3/raw
  string encoding = 3;         // "protobuf"
  string schema_name = 4;      // visio_schema.v1.sensor.ImuRaw (protobuf full name)
  bytes  schema = 5;           // serialized FileDescriptorSet (payload + deps)
  string schema_encoding = 6;  // "protobuf"
}
```

The binding a consumer needs — `stream_id → (topic, payload type, descriptor)` —
is learned from the announce, not from a table: `schema_name` is the protobuf
full name and `schema` is the `FileDescriptorSet`, so Foxglove/MCAP resolve the
type by looking `schema_name` up inside `schema`. No hand-maintained map, no
fleet reflash to add a stream.

## Topic convention

`/<root>/<sensor-group>/<index>/<sub-field>` — e.g. `/glove_left/imu/3/raw`,
`/glove_left/imu/3/quat`, `/gripper_left/camera/0`, `/ego/camera/0`.

The fused IMU `/<root>/imu/<index>/quat` topic has two producer-selected
formats. Its announced `Channel.schema_name` identifies the format:

| Schema | Samples per message |
|---|---|
| `visio_schema.v1.ros.geometry_msgs.Quaternion` | One fused orientation |
| `visio_schema.v1.sensor.ImuQuat` | A bundle of fused orientations |

Firmware opts into the bundle with `[imu] quat_bundled=1` (default off).
It follows `raw_bundle_ms` and the raw stream's sample windows; production ego
configs currently use 33 ms, nominally about 30 bundles/s. Every fused sample
is retained. The bundle's `first_sample_time` and outgoing header timestamp
anchor the first sample; each `samples[].t_offset_ns` preserves acquisition
time. Reconstruct aligned times from the received header (MCAP `log_time`)
plus the offset, because the payload's first-sample timestamp stays in the
producer clock. The shared Python reader expands either format into
`Orientation` elements when the topic is selected. Consumers must inspect the
schema instead of assuming every `/quat` message is one sample.

The existing `quat_bundle_ms` option only groups individual Quaternion messages
for transport. It applies when `quat_bundled=0`; with bundles enabled,
`raw_bundle_ms` controls both outputs. Topic policies still match `/quat`;
preview rate caps apply to whole bundle messages, while recordings retain all
samples. Changing format requires restarting the producer.

VIVE uses three fixed topics regardless of tracker count:
`/<root>/vive/poses` (`VivePoseBatch`), `/<root>/vive/status` (`ViveStatus`),
and `/<root>/vive/stations` (`foxglove.FrameTransforms`). Poses are bundled
across trackers and time (33 ms nominal cadence). Each group identifies its
physical tracker by the config's `LHR-...` serial, not a USB dongle serial or
array position. Each sample time is the received header timestamp plus its
`t_offset_ns`; the payload's `first_sample_time` remains in the producer clock.
Status aggregates all known trackers and reports unidentified sleeping devices
through subsystem counts. `dongle_count` and `wired_tracker_count` distinguish
radio receivers from directly wired trackers; `live_tracker_count` requires
actual tracker data. Stations publishes the latest solved map, including
libsurvive's subsequent refinements.

The root is **always exactly one path segment** — it never contains a `/`. It is
*derived from*, but not identical to, the device's `equipment_type` (its logical
role: `gripper`, `glove`, `wrist`, `ego`, `suit`, `stereo_addon`):

| device | root | example |
|---|---|---|
| unhanded | `equipment_type` | `/ego/`, `/suit/` |
| handed, assigned | `equipment_type` + `_` + side | `/gripper_left/`, `/glove_right/`, `/wrist_left/` |
| handed, unassigned | `equipment_type` + `_` + `code8` | `/gripper_aB3xY9pQ/`, `/wrist_aB3xY9pQ/` |

The single-camera wrist unit announces `equipment_type="wrist"` with the
canonical hardware/image revision `compact_wrist`. Earlier firmware used
`compact_wristcam` for this same hardware and announced the role `gripper`.
Consumers accept the old revision only as a compatibility alias; new configs,
presets and support classifications use `wrist`. Keep actual announced hardware
revisions and the topics stored in old recordings as provenance.

Role and root answer different questions, which is why they are not one string.
The **role** says what a board *is*: it is what a hub roster (`[hub] expect=`)
admits and what a control frame may address, so a mirrored pair must **share** it.
The **root** says where a board's data *lands*, so a mirrored pair must **not**
share it — two limbs publishing one root collide, and the loser's streams are
dropped with only a log line. `code8` is the 8-character base62 half of the device
identity and contains no `-` and no `_`, so a root splits unambiguously on its
first `_`.

An unassigned limb roots at its `code8` rather than guessing a side: obviously
unassigned beats silently becoming the wrong hand.

### Head-local attachments

A head can also carry sensors that are not Visio boards at all, plugged into its
own USB host. The head publishes them under the root the equivalent limb would
use, declares their topics when they appear and drops them when they go, and
lists each one as a capture-roster member:

- **USB tactile glove** (Moxian, `2e3c:5740`): `/glove_<side>/tactile/0`
  (`TactileRaw`) and `/glove_<side>/tactile/0/layout` (`TactileLayout`, 1 Hz,
  precision `APPROXIMATE`, x/y in metres for that hand). The side is the glove's
  own answer to its hand query, never its port. One hand wears one glove: a head
  does not bind a side whose `glove_<side>` root a relayed glove board already
  announces.
- **Vive trackers**: the three `/<root>/vive/...` topics above, declared when
  the first Watchman dongle or wired tracker appears.

These members take part in the [required-devices gate](required_devices.md) like
any limb: a glove as role `glove`, a tracker as role `vive` with its serial as
the unit.

Neither is the per-unit `device_name` (`GILABS-<code8>`), which is the unique
addressable label. A bus **may** additionally prefix a relayed leaf's topics with
`/<device_name>` (`prefix_topics_with_device_name`) when two units genuinely share
a root — two ego heads on one bring-up host, say. That prefix goes **in front of**
the root, and readers strip it before matching.

`TactileLayout.zero` optionally describes a firmware-measured zero in raw
scalar order. It leaves `TactileRaw.data` and the geometry unchanged. Match
the physical `unit` and `binding_generation`; `calibration_id` identifies one
measurement across producer boots. An absent zero has no usable baseline.
Unplug, replacement or layout changes invalidate the old zero. A producer
must withdraw it before publishing replacement data; consumers must not carry
it across a withdrawn stream or a layout without zero.

The sampling window is half-open, five seconds on the producer's monotonic
clock, shared with `TactileRaw.timestamp`. Each mean includes every accepted
complete frame in that window, with `sample_count` counting those frames.
Entry `i` corresponds to raw byte `i * scalar_stride_bytes`: Moxian uses
460 UINT8 scalars (stride 1), Tachin 1024 little-endian signed INT16 scalars
(stride 2), including scalars with no geometric point. Decode the layout's
numeric type before subtracting its double mean. Preserve fractional and
negative results; only display colouring may clamp negatives to zero. This
does not convert readings to force units. The device capacity is 1024 means;
host decoders do not automatically enforce nanopb's bounds. Older consumers
can ignore the optional zero and continue reading the original layout.

`DeviceState.glove_zero_before_each_capture` advertises support by presence;
an explicit false is supported and switched off. `Command.set_glove_zero`
changes the per-capture preference. The first take for the current physical
binding still requires a zero. Hosts discover this capability through the
protocol, without a hardware-model field.

During preparation, `CaptureState.preparation_phase` describes posture,
sampling and the result. Its window and `formal_start_ns` use the head's
monotonic clock directly, independently of wire-header clock remapping.
Countdown expiry does not declare success. A nonzero `formal_start_ns`,
associated with that capture's ID, marks the selected, produced reference
camera IDR after successful preparation and formal admission. PHONE files
may include earlier data. The full baseline layout precedes this marker;
raw frames always keep their original values.

SD parts also carry `tactile_layout:<absolute-layout-topic>` in their capture
metadata. Its value is lowercase hexadecimal protobuf bytes for the complete
`TactileLayout`, including zero. The existing part writer repeats this map
for every part, so decoding a later part does not require an earlier file.
The ordinary live layout channel remains the source for connected readers.

## Adding a stream

A device declares it at runtime — no schema edit:

1. Build the payload's `FileDescriptorSet` from the descriptor pool
   (`visio_schema.wire.schema.file_descriptor_set(proto_type)`), or let
   `visio_schema.make_channel(topic, schema_name, stream_id=...)` build the whole
   `Channel` for you.
2. Declare the output: `router.declare(topic, schema_name, fds)` (or pass it in
   `StreamRouter(bus, channels=[...])`), then publish by topic with
   `bus.publish_stream(topic, payload)` (the router installs the topic resolver).
3. If the payload type is brand-new to the schema, add its generated module to
   `visio_schema.wire.streams._PAYLOAD_MODULES` so the descriptor pool can
   resolve it by name.

## Per-connection stream policy

A consumer does not have to take every stream a device publishes. `SetStreamPolicy`
(`Command` tag 32) installs an ordered filter **scoped to the connection it arrives
on** — recording to disk and every other connected client are untouched, which is
what lets a preview thin its own feed without changing what gets captured.

```
message SetStreamPolicy {
  message Rule { string topic; bool drop; uint32 max_rate_hz; }
  repeated Rule rules = 1;   // <= 12
}
```

Rules are **first match wins**, with an implicit "keep everything else at full rate"
tail. A phone showing one eye of a stereo ego sends:

| topic | effect |
|---|---|
| `**/camera/0` | keep (no drop, no cap) |
| `**/camera/*` | drop — the other eye |
| `**/imu/*/quat` | drop — the ~470 msg/s fused stream nothing renders |

Note what is NOT filtered: the raw IMU bundles. They carry the accel/gyro a
client actually displays and arrive pre-batched at ~29 msg/s, so a rule there
costs samples and saves almost no messages. The per-message framing of the
*derived* quaternion stream is the real device-CPU cost, and dropping it is free
because its ground truth is in the bundles.

Each command **replaces** the connection's policy; rules are never merged with what
came before, so a client sends its full desired state and a lost or reordered command
cannot leave a half-applied filter behind. A fresh connection has no policy and gets
everything — a dropped command costs bandwidth, never data.

`target_device` is ignored. A policy describes what one *link* should carry, so it
applies at the hop it arrives on; on a suit that is the hub→phone leg, which is the
bandwidth that actually binds.

**Topic globs.** The leading `/` is stripped from both sides, then patterns match
segment by segment: `*` is exactly one segment, `**` is zero or more segments at
any position, and anything else is a literal. There are no partial-segment globs
(`cam*` is the literal text `cam*`). Patterns are re-resolved whenever the peer
learns a channel, so a rule also covers leaves a hub discovers later.

Use a **leading `**`** when the topic depth is not yours to know. Relayed leaf
topics normally arrive unchanged — they already carry the leaf's `device_name`
(`/head/camera/0`) — but a relay MAY namespace them under it
(`/GILABS-AABBCCDD/head/camera/0`). That is an opt-in relay setting, **off by
default**, used for multi-device bring-up where two same-role
units would collide on every topic. `**/camera/0` matches both forms;
`*/camera/0` only the unprefixed one.

**`max_rate_hz` does not apply to camera video.** H.265 is inter-coded: shedding
arbitrary P-frames costs the decoder its reference chain and blanks the viewer for a
whole GOP. Video is keep-or-drop. Capping is for streams whose messages stand alone —
the fused IMU quaternions (per-sample) and the raw IMU bundles.

`SetVideoStreaming` (23) and `SetImuLiveRate` (31) are the deprecated predecessors.
They keyed off the message class rather than the topic, so neither could name a single
camera and neither could touch the raw IMU bundles. A receiver still honours them by
expanding them into the equivalent policy — drop every `foxglove.CompressedVideo`
channel, cap every `Quaternion` channel — so there is one enforcement path.

Camera extrinsics use `foxglove.FrameTransform` on
`/<root>/camera/<index>/extrinsics`. Indices above zero are relative to the
board's own `cam0`. An addon may also publish camera0's external pose on
`/stereo_addon/camera/0/extrinsics`, with `<head serial>/cam0` as parent and
`<addon serial>/cam0` as child. See [rig calibration](rig-calibration.md).
