"""Reply compatibility after removing the camera-model query interface."""

import pytest
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from google.protobuf.message import Message

from visio_schema.v1.control import command_result_pb2


@pytest.fixture
def legacy_reply() -> type[Message]:
    # Independent old field numbers: never copy the new descriptor.
    file = descriptor_pb2.FileDescriptorProto(
        name="legacy_reply.proto", package="legacy", syntax="proto3"
    )
    field = descriptor_pb2.FieldDescriptorProto
    sensor = file.message_type.add(name="CameraSensor")
    sensor.field.add(name="camera_index", number=1, type=field.TYPE_UINT32)
    sensor.field.add(name="sensor_model", number=2, type=field.TYPE_STRING)
    state = file.message_type.add(name="DeviceState")
    for name, number, kind in (
        ("recording_task", 19, field.TYPE_STRING),
        ("video_width", 27, field.TYPE_UINT32),
        ("video_height", 28, field.TYPE_UINT32),
    ):
        state.field.add(name=name, number=number, type=kind)
    state.field.add(
        name="camera_sensors",
        number=59,
        label=field.LABEL_REPEATED,
        type=field.TYPE_MESSAGE,
        type_name=".legacy.CameraSensor",
    )
    reply = file.message_type.add(name="CommandResult")
    reply.field.add(name="command_id", number=1, type=field.TYPE_UINT64)
    reply.field.add(name="ok", number=2, type=field.TYPE_BOOL)
    reply.field.add(
        name="state",
        number=10,
        type=field.TYPE_MESSAGE,
        type_name=".legacy.DeviceState",
    )
    pool = descriptor_pool.DescriptorPool()
    pool.Add(file)
    return message_factory.GetMessageClass(
        pool.FindMessageTypeByName("legacy.CommandResult")
    )


def test_old_reply_to_new(legacy_reply):
    reply = legacy_reply(command_id=42, ok=True)
    reply.state.recording_task = "existing"
    reply.state.video_width = 1920
    reply.state.video_height = 1080
    reply.state.camera_sensors.add(camera_index=3, sensor_model="ar0235")
    decoded = command_result_pb2.CommandResult.FromString(
        reply.SerializeToString()
    )
    assert decoded.command_id == 42 and decoded.ok
    assert decoded.WhichOneof("payload") == "state"
    assert decoded.state.recording_task == "existing"
    assert decoded.state.video_width == 1920
    assert decoded.state.video_height == 1080


def test_new_reply_to_old(legacy_reply):
    reply = command_result_pb2.CommandResult(command_id=42, ok=True)
    reply.state.recording_task = "existing"
    reply.state.video_width = 1920
    reply.state.video_height = 1080
    decoded = legacy_reply.FromString(reply.SerializeToString())
    assert decoded.command_id == 42 and decoded.ok
    assert decoded.HasField("state")
    assert decoded.state.recording_task == "existing"
    assert decoded.state.video_width == 1920
    assert decoded.state.video_height == 1080
    assert not decoded.state.camera_sensors


def test_removed_api():
    descriptor = descriptor_pb2.FileDescriptorProto.FromString(
        command_result_pb2.DESCRIPTOR.serialized_pb
    )
    state = next(m for m in descriptor.message_type if m.name == "DeviceState")
    assert all(f.number != 59 for f in state.field)
    assert all(f.name != "camera_sensors" for f in state.field)
    assert all(not (r.start <= 59 < r.end) for r in state.reserved_range)
    assert "camera_sensors" not in state.reserved_name
    assert all(
        not d.endswith("camera_sensor.proto") for d in descriptor.dependency
    )
    with pytest.raises(KeyError):
        command_result_pb2.DESCRIPTOR.pool.FindMessageTypeByName(
            "visio_schema.v1.control.CameraSensor"
        )
