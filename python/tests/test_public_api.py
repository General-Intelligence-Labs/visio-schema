"""Pin the stable public API — the curated facade plus the proto schema entry points.

The names re-exported from ``visio_schema`` (its ``__all__``) and the generated proto schema are
the contract downstream consumers depend on (see ``AGENTS.md`` and ``docs/protocol/versioning.md``).
Removing, renaming, or silently *widening* the surface is a breaking change. Submodule internals
(``visio_schema.transport.*``, ``visio_schema.wire.codec.*``, the concrete endpoint classes, …) are
deliberately NOT pinned — they may change freely.

If a public-API change is intentional, update — together — the facade ``__all__`` in
``visio_schema/__init__.py``, ``FACADE_API`` below, the ``AGENTS.md`` table, and ``CHANGELOG.md``,
and bump the version.
"""
from __future__ import annotations

import dataclasses
import inspect
import subprocess
import sys

import visio_schema

# The frozen facade: exactly these names are the stable top-level API — no more, no fewer.
FACADE_API = frozenset(
    {
        "serial_endpoint",
        "Endpoint",
        "Message",
        "ChannelRegistry",
        "Channel",
        "read_serial",
        "read_mcap",
        "McapWriter",
        "make_channel",
        "message_class",
        "command_message",
        "COMMAND",
    }
)

# Command oneof body variants — presence only, not exact equality: proto can add new commands as a
# backward-compatible MINOR change, so we assert these stay, not that nothing else appears.
REQUIRED_COMMAND_BODIES = frozenset(
    {
        "start_recording",
        "stop_recording",
        "identify",
        "set_auto_start",
        "connect_wifi",
        "join_saved_wifi",
        "scan_wifi",
        "set_storage",
        "test_storage",
        "list_recordings",
        "get_state",
        "set_calibration",
        "set_auto_upload",
        "set_notice_lang",
        "set_resolution",
        "set_recording_destination",
        "set_recording_heartbeat",
        "set_notice_volume",
        "set_recording_key",
        "set_hand_detection",
        "open_recording_file",
        "delete_recording",
        "set_gps_tagging",
        "set_ble",
        "set_anti_flicker",
        "capture_snapshot",
        "ingest_sign",
        "ingest_open_credentials",
        "ingest_check_receipt",
        "set_max_recording_duration",
        "set_max_exposure",
        "set_auto_time",
    }
)


def test_facade_all_is_frozen():
    """``visio_schema.__all__`` is exactly the curated set — additions and removals both fail."""
    assert frozenset(visio_schema.__all__) == FACADE_API
    assert len(visio_schema.__all__) == len(set(visio_schema.__all__)), "duplicate in __all__"


def test_camera_and_ingest_wire_numbers_coexist():
    from visio_schema.v1.control import command_pb2, command_result_pb2

    expected = {
        command_pb2.Command: {
            "set_anti_flicker": 47, "capture_snapshot": 48,
            "ingest_sign": 49, "ingest_open_credentials": 50,
            "ingest_check_receipt": 51,
            "set_max_recording_duration": 52, "set_capture_preset": 55,
            "set_max_exposure": 59, "set_auto_time": 60,
        },
        command_result_pb2.CommandResult: {
            "snapshot": 14, "ingest_signature": 15, "ingest_credentials": 16,
        },
        command_result_pb2.DeviceState: {
            "anti_flicker": 42, "anti_flicker_pending": 43,
            "snapshot_supported": 44, "storage_destination_hint": 45,
            "ingest_api_supported": 46,
            "max_recording_duration_s": 47, "last_recording_stop": 48,
            "capture_settings": 50,
            "supported_video_modes": 51, "capture_state": 52,
            "notices": 58, "camera_sensors": 59,
            "max_exposure_us": 61, "auto_time": 62,
        },
    }
    for message, fields in expected.items():
        for name, number in fields.items():
            assert message.DESCRIPTOR.fields_by_name[name].number == number


def test_camera_sensors_roundtrip():
    from visio_schema.v1.control import command_result_pb2

    reply = command_result_pb2.CommandResult(ok=True)
    expected = [(0, "sc235hai"), (3, "ar0235"), (5, "ar0234")]
    for index, model in expected:
        reply.state.camera_sensors.add(
            camera_index=index, sensor_model=model
        )
    decoded = command_result_pb2.CommandResult.FromString(
        reply.SerializeToString()
    )
    assert decoded.ok
    assert [(sensor.camera_index, sensor.sensor_model)
            for sensor in decoded.state.camera_sensors] == expected


def test_camera_sensors_absent_on_older_state():
    from visio_schema.v1.control import command_result_pb2

    # Existing recording_task field 19, encoded before camera metadata.
    decoded = command_result_pb2.DeviceState.FromString(
        b"\x9a\x01\x08existing"
    )
    assert decoded.recording_task == "existing"
    assert not decoded.camera_sensors


def test_facade_names_resolve():
    """Every promised name is a real, importable attribute (not just listed in ``__all__``)."""
    missing = [name for name in FACADE_API if not hasattr(visio_schema, name)]
    assert not missing, f"names in __all__ but not importable: {missing}"


def test_facade_reexports_are_canonical():
    """Each facade name IS the submodule original, not a lookalike — important for the types that
    cross the boundary in round-trips (``read_mcap`` yields these exact classes)."""
    from visio_schema.mcap import McapWriter, read_mcap
    from visio_schema.routing import Channel, ChannelRegistry, make_channel
    from visio_schema.stream import read_serial
    from visio_schema.transport import Endpoint, serial_endpoint
    from visio_schema.wire.control import COMMAND, command_message
    from visio_schema.wire.message import Message
    from visio_schema.wire.schema import message_class

    canonical = {
        "serial_endpoint": serial_endpoint,
        "Endpoint": Endpoint,
        "Message": Message,
        "ChannelRegistry": ChannelRegistry,
        "Channel": Channel,
        "read_serial": read_serial,
        "read_mcap": read_mcap,
        "McapWriter": McapWriter,
        "make_channel": make_channel,
        "message_class": message_class,
        "command_message": command_message,
        "COMMAND": COMMAND,
    }
    assert canonical.keys() == FACADE_API, "this test drifted from FACADE_API"
    mismatched = [n for n, obj in canonical.items() if getattr(visio_schema, n) is not obj]
    assert not mismatched, f"facade re-export is not the canonical object: {mismatched}"


def test_no_internals_leaked_to_top_level():
    """Only the facade names are exposed on the package root. Any other non-module public attribute
    is an accidental re-export of internal plumbing — caught exhaustively, not via a denylist."""
    leaked = {
        name
        for name in vars(visio_schema)
        if not name.startswith("_")
        and not inspect.ismodule(getattr(visio_schema, name))
        and name not in FACADE_API
    }
    assert not leaked, f"non-facade names leaked onto visio_schema: {sorted(leaked)}"


def test_message_fields_stable():
    """The wire :class:`Message` keeps its four public fields."""
    fields = {f.name for f in dataclasses.fields(visio_schema.Message)}
    assert {"stream_id", "payload", "seq", "timestamp"} <= fields


def test_import_does_not_require_mcap():
    """Importing the package and resolving ``read_mcap`` / ``McapWriter`` must not import the
    optional ``mcap`` library — it loads lazily, only when a recording is actually read/written.
    Run in a subprocess so it's independent of whatever else the suite already imported."""
    code = (
        "import sys, visio_schema as v\n"
        "assert callable(v.read_mcap) and isinstance(v.McapWriter, type)\n"
        "leaked = [m for m in sys.modules if m == 'mcap' or m.startswith('mcap.')]\n"
        "assert not leaked, leaked\n"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_proto_command_schema_present():
    """The control schema a client builds: ``Command`` + its oneof bodies + ``CommandResult``.

    Message types are derived from the oneof, so the body and type checks can't drift apart.
    """
    from visio_schema.v1.control import command_pb2, command_result_pb2

    assert hasattr(command_pb2, "Command")
    body_to_type = {
        f.name: f.message_type.name
        for f in command_pb2.Command.DESCRIPTOR.oneofs_by_name["body"].fields
    }
    missing = REQUIRED_COMMAND_BODIES - body_to_type.keys()
    assert not missing, f"missing command bodies: {missing}"
    missing_types = [
        body_to_type[b]
        for b in REQUIRED_COMMAND_BODIES
        if not hasattr(command_pb2, body_to_type[b])
    ]
    assert not missing_types, f"missing command message types: {missing_types}"

    assert hasattr(command_result_pb2, "CommandResult")

    destination = command_pb2.SetRecordingDestination
    assert body_to_type["set_recording_destination"] == destination.DESCRIPTOR.name
    assert command_pb2.Command.DESCRIPTOR.fields_by_name["set_recording_destination"].number == 36
    assert destination.DESTINATION_DEVICE == 0
    assert destination.DESTINATION_PHONE == 1

    heartbeat = command_pb2.SetRecordingHeartbeat
    assert body_to_type["set_recording_heartbeat"] == heartbeat.DESCRIPTOR.name
    assert command_pb2.Command.DESCRIPTOR.fields_by_name["set_recording_heartbeat"].number == 37

    hands = command_pb2.SetHandDetection
    assert body_to_type["set_hand_detection"] == hands.DESCRIPTOR.name
    assert command_pb2.Command.DESCRIPTOR.fields_by_name["set_hand_detection"].number == 40

    ble = command_pb2.SetBle
    assert body_to_type["set_ble"] == ble.DESCRIPTOR.name
    assert command_pb2.Command.DESCRIPTOR.fields_by_name["set_ble"].number == 45

    gps = command_pb2.SetGpsTagging
    assert body_to_type["set_gps_tagging"] == gps.DESCRIPTOR.name
    assert command_pb2.Command.DESCRIPTOR.fields_by_name["set_gps_tagging"].number == 41

    flicker = command_pb2.SetAntiFlicker
    assert body_to_type["set_anti_flicker"] == flicker.DESCRIPTOR.name
    assert command_pb2.Command.DESCRIPTOR.fields_by_name["set_anti_flicker"].number == 47
    # The mains values are what a device persists and an app sends: OFF must
    # stay the proto3 default so an empty SetAntiFlicker restores the tuned AE.
    assert flicker.MAINS_OFF == 0
    assert flicker.MAINS_50HZ == 1
    assert flicker.MAINS_60HZ == 2

    volume = command_pb2.SetNoticeVolume
    assert body_to_type["set_notice_volume"] == volume.DESCRIPTOR.name
    assert command_pb2.Command.DESCRIPTOR.fields_by_name["set_notice_volume"].number == 38

    # THE SETTINGS RULE (command.proto, above SetRecordingMeta): every field
    # of a settings message carries explicit presence, and the device reads
    # absence as "keep what is stored". Dropping `optional` from any one of
    # them silently turns every save into a wipe of that field; pin all of
    # them, one rule, where the contract lives.
    settings = {
        command_pb2.SetRecordingMeta: None,          # every field
        command_pb2.SetStorage: None,                # every field but `sealed`
        command_pb2.TestStorage: None,               # what Save would store
        command_pb2.SetTime: ("latitude", "longitude"),
    }
    for msg, names in settings.items():
        fields = msg.DESCRIPTOR.fields_by_name
        for name in names or fields:
            if name == "sealed":   # bytes: empty already means "no envelope"
                continue
            assert fields[name].has_presence, f"{msg.DESCRIPTOR.name}.{name}"
    meta = command_pb2.SetRecordingMeta.DESCRIPTOR.fields_by_name
    assert meta["operator_id"].number == 9
    assert meta["environment_id"].number == 10
    blank = command_pb2.SetRecordingMeta(location="")
    assert blank.HasField("location")                # present-and-empty clears
    assert not blank.HasField("task")                # absent keeps

    state = command_result_pb2.DeviceState
    assert state.RECORDING_HEARTBEAT_UNSUPPORTED == 0
    assert state.RECORDING_HEARTBEAT_ENABLED == 1
    assert state.RECORDING_HEARTBEAT_DISABLED == 2
    assert state.DESCRIPTOR.fields_by_name["recording_heartbeat"].number == 33

    # 38 is DeviceState.hand_detection AND Command.set_notice_volume — two
    # different messages, one transposition away from each other.
    assert state.HAND_DETECTION_UNSUPPORTED == 0
    assert state.HAND_DETECTION_ENABLED == 1
    assert state.HAND_DETECTION_DISABLED == 2
    assert state.DESCRIPTOR.fields_by_name["hand_detection"].number == 38

    # 39 is DeviceState.gps_tagging AND Command.set_recording_key — the same
    # transposition hazard as 38 above, one number over.
    assert state.GPS_TAGGING_UNSUPPORTED == 0
    assert state.GPS_TAGGING_ENABLED == 1
    assert state.GPS_TAGGING_DISABLED == 2
    assert state.DESCRIPTOR.fields_by_name["gps_tagging"].number == 39

    # 40 is DeviceState.ble AND Command.set_hand_detection — the same
    # transposition hazard as 38 and 39 above.
    assert state.BLE_UNSUPPORTED == 0
    assert state.BLE_ENABLED == 1
    assert state.BLE_DISABLED == 2
    assert state.DESCRIPTOR.fields_by_name["ble"].number == 40
    # UNSUPPORTED is 0 so a device that predates the switch hides it; OFF is a
    # reported state of its own, not the absence of one.
    assert state.ANTI_FLICKER_UNSUPPORTED == 0
    assert state.ANTI_FLICKER_OFF == 1
    assert state.ANTI_FLICKER_50HZ == 2
    assert state.ANTI_FLICKER_60HZ == 3
    assert state.ANTI_FLICKER_UNKNOWN == 4
    assert state.DESCRIPTOR.fields_by_name["anti_flicker"].number == 42
    assert state.DESCRIPTOR.fields_by_name["anti_flicker_pending"].number == 43

    # ── max exposure ──
    # Presence on the cap for notice_volume's reason: absence means "cannot run
    # it or pre-cap firmware", while 0 is a legal value (no cap) as well as the
    # proto3 default. The value is microseconds, which device and app both
    # hardcode.
    cap = command_pb2.SetMaxExposure
    assert body_to_type["set_max_exposure"] == cap.DESCRIPTOR.name
    assert command_pb2.Command.DESCRIPTOR.fields_by_name["set_max_exposure"].number == 59
    assert cap.DESCRIPTOR.fields_by_name["max_exposure_us"].number == 1
    mexp = state.DESCRIPTOR.fields_by_name["max_exposure_us"]
    assert mexp.has_presence and mexp.number == 61

    # ── automatic time ──
    # Tri-state like gps_tagging: 0 is "cannot, or predates the switch".
    assert body_to_type["set_auto_time"] == "SetAutoTime"
    assert state.AUTO_TIME_UNSUPPORTED == 0
    assert state.AUTO_TIME_ENABLED == 1
    assert state.AUTO_TIME_DISABLED == 2

    # notice_volume carries explicit presence: absence means "no speaker or
    # pre-volume firmware" and hides the app control, which a plain uint32
    # could not express because 0 is a legal value (mute) as well as the
    # proto3 default. Dropping `optional` would make every old device look
    # muted instead of unsupported; pin it where the contract lives.
    nv = state.DESCRIPTOR.fields_by_name["notice_volume"]
    assert nv.has_presence and nv.number == 34

    # ── max recording time ──
    # Presence on the limit for notice_volume's reason: absent hides the app
    # control, 0 is "no limit". Devices write the stop reasons by value and
    # apps map them, so renumbering one changes what a stop means.
    body = command_pb2.Command.DESCRIPTOR.fields_by_name["set_max_recording_duration"]
    assert body.number == 52
    limit = command_pb2.SetMaxRecordingDuration.DESCRIPTOR.fields_by_name
    assert limit["max_duration_s"].number == 1
    mrd = state.DESCRIPTOR.fields_by_name["max_recording_duration_s"]
    assert mrd.has_presence and mrd.number == 47
    last = state.DESCRIPTOR.fields_by_name["last_recording_stop"]
    assert last.number == 48 and last.message_type.name == "RecordingStop"
    stop = command_result_pb2.RecordingStop
    assert stop.REASON_UNSPECIFIED == 0
    assert stop.REASON_REQUESTED == 1
    assert stop.REASON_MAX_DURATION == 2
    assert stop.REASON_DEVICE == 3

    # ── sealed provisioning (0.8.0) ──
    # Both consumers hardcode these numbers: visio-embedded through the nanopb
    # C structs, visio-companion through protobuf-es `case:` strings. Renumber
    # one and the app applies a setting the device never receives.
    cmd = command_pb2.Command.DESCRIPTOR.fields_by_name
    assert cmd["set_recording_key"].number == 39
    assert cmd["set_recording_key"].message_type.name == "SetRecordingKey"

    # `sealed` is bytes, not string: it carries a binary envelope, and a
    # string field would mangle it through UTF-8 validation on some runtimes.
    for message in (command_pb2.SetRecordingKey, command_pb2.SetStorage,
                    command_pb2.TestStorage):
        field = message.DESCRIPTOR.fields_by_name["sealed"]
        assert field.type == field.TYPE_BYTES, message.DESCRIPTOR.name
    assert command_pb2.SetRecordingKey.DESCRIPTOR.fields_by_name["sealed"].number == 1
    # SetStorage and TestStorage must agree — a credential the device accepts
    # must be one it can be asked to test.
    assert command_pb2.SetStorage.DESCRIPTOR.fields_by_name["sealed"].number == 8
    assert command_pb2.TestStorage.DESCRIPTOR.fields_by_name["sealed"].number == 8

    st = state.DESCRIPTOR.fields_by_name
    assert st["recording_key_fingerprint"].number == 35
    assert st["recording_key_fingerprint"].type == st["recording_key_fingerprint"].TYPE_STRING
    assert st["recording_encryption_required"].number == 36
    assert st["recording_encryption_required"].type == st["recording_encryption_required"].TYPE_BOOL
    assert st["seal_key_id"].number == 37
    assert st["seal_key_id"].type == st["seal_key_id"].TYPE_STRING
    # The key itself is never echoed — the same discretion
    # storage_access_key_id follows, for a far higher-value secret.
    assert "recording_key" not in st


def test_proto_wire_and_device_info_present():
    """The wire header + discovery types every consumer decodes."""
    from visio_schema.v1.service.device_info import device_info_pb2
    from visio_schema.v1.wire import header_pb2

    assert hasattr(header_pb2, "Header") and hasattr(header_pb2, "ControlStream")
    assert hasattr(device_info_pb2, "DeviceInfo") and hasattr(device_info_pb2, "Channel")


def test_retired_calibration_commands_are_reserved_and_generic_calibration_remains():
    from google.protobuf import descriptor_pb2

    from visio_schema.v1.control import command_pb2, command_result_pb2

    for module, message, numbers, names in [
        (command_pb2, "Command", {53, 54}, {"apply_calibration_group", "calibration_step"}),
        (command_result_pb2, "DeviceState", {49, 53, 54, 55},
         {"calibration_geometry_hash", "calibration_transaction_id",
          "calibration_transaction_state", "target_extrinsics_supported"}),
    ]:
        file = descriptor_pb2.FileDescriptorProto.FromString(module.DESCRIPTOR.serialized_pb)
        shape = next(m for m in file.message_type if m.name == message)
        reserved = {n for span in shape.reserved_range for n in range(span.start, span.end)}
        assert numbers <= reserved
        assert names <= set(shape.reserved_name)
        assert not names.intersection(f.name for f in shape.field)
    assert command_pb2.Command.DESCRIPTOR.fields_by_name["set_calibration"].number == 20
    fields = command_pb2.SetCalibration.DESCRIPTOR.fields_by_name
    assert fields["extrinsics"].number == 12
    assert "assembly" not in fields
    calibration = descriptor_pb2.FileDescriptorProto.FromString(
        command_pb2.DESCRIPTOR.serialized_pb
    )
    reserved = next(m for m in calibration.message_type if m.name == "SetCalibration")
    assert any(r.start <= 19 < r.end for r in reserved.reserved_range)
