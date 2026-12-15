# Topics, commands and the recording switch

A plugin is a client on the device's bus, with the phone app's rights.

## Reading topics

The device delivers only what the manifest subscribes to, at the
subscriptions' rate limits. The plugin never negotiates streams and never wakes
a camera that nothing else wants.

1. Each matching topic arrives first as `EVENT_TOPIC`: its handle, and a
   `TopicInfo` with its name and schema.
2. Then `EVENT_MESSAGE`s: the handle, the encoded message, and its **capture
   time** in nanoseconds on the device's capture clock (the publisher's
   `Header` timestamp, which the bus has already put on that clock).

Decode payloads with nanopb and visio-schema's bindings (`#include
"visio_schema/v1/sensor/button.pb.h"`; the build compiles in what you include),
or with `visio_pb.h` for a field or two. Tell topics apart by schema, not by
spelling: an IMU's orientation may be one `Quaternion` per message or an
`ImuQuat` bundle, depending on the device's configuration.

Topics a plugin commonly reads:

| Topic | Schema | |
|---|---|---|
| `/<device>/capture_state` | `sensor.CaptureState` | Recording or idle, the roster, required devices; on every change and each second |
| `/<device>/system_health` | `sensor.SystemHealth` | Card free and total, memory, power, temperatures |
| `/<device>/button` | `sensor.ButtonEvent` | Buttons, and the recording switch |
| `/<device>/imu/<n>/quat`, `…/raw` | `Quaternion` / `ImuQuat`, `ImuRaw` | The IMUs |

## Publishing topics

```c
int32_t out = visio_output_str("motion", "com.example.MotionEvent");
visio_publish(out, buf, len, capture_ns);
```

- `output` names a topic that matches one of the manifest's `[[outputs]]`; it
  becomes `/<device>/plugin/<name>`, joins the device's announce, reaches
  clients like any other topic, and is **recorded** with the device's own
  streams.
- Pass the capture time of the input the data came from, so it lines up with
  its sensor in the recording. 0 means now.
- An output's type is a visio-schema or foxglove type, or one of the plugin's
  own protos, whose descriptor the package carries ([`package.md`](package.md#custom-schemas)).

The device also publishes the plugin's log on `/<device>/plugin/log`
(`foxglove.Log`).

## Commands

`visio_command(bytes, len)` sends a `control.Command`, any one the phone app
may send, with the same refusals: start and stop recording, label a
recording, list recordings, set the storage destination or auto-upload, get
the device's state, manage the plugin itself. The answer arrives as
`EVENT_COMMAND_RESULT` with the request's id: `ok`, `error_code`, and the
result's body.

```c
uint8_t buf[16];
visio_pbw w;
visio_pbw_init(&w, buf, sizeof buf);
visio_pbw_end(&w, visio_pbw_begin(&w, 10));   /* Command.start_recording = {} */
int32_t request = visio_command(buf, w.len);
```

A plugin gets nothing the bus does not give the phone: no Wi-Fi password,
storage secret key, recording key or OTA key.

## Rigs

A plugin runs on a rig's head, or on a standalone ego; never on a limb. The
head already holds the whole rig, so the plugin there sees all of it:

- Limb topics arrive on the head's bus under their own roots
  (`/gripper_l/imu/0/quat`); `**` subscriptions match them.
- Commands reach a limb by naming it in `target_device`, as the phone does
  through the head.
- Outputs go under the head's `/plugin/` and land in the rig's recording;
  `/recordings` is the head's card, which records the merged rig; sounds play
  on the head's speaker.

## The recording switch

A manifest with `record_switch = true` takes the switch over while the plugin
runs. The switch, the recording buttons and the limb presses a head maps to
them then only publish their `ButtonEvent`s on `/<device>/button`, as they
always do: the start id (`recording_start` on the shipped configs) when the
switch closes or a start button is pressed, the stop id when it opens or a stop
button is pressed. The device starts and stops nothing, as while a phone holds
the recording destination. The plugin decides: `start_recording`,
`stop_recording`, or one of its sounds.

While the plugin is not running (disabled, starting, backing off, failed), the
switch works as it does without one. Nothing else is built on top: no
deadline, no fallback timer. The `record_gate` example is the reference.
