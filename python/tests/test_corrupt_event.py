"""The reader event's protobuf contract, independent of stage metadata."""
from __future__ import annotations

import pytest
from google.protobuf.descriptor import FieldDescriptor
from google.protobuf.descriptor_pb2 import FileDescriptorProto

from visio_schema import message_class
from visio_schema.v1.corrupt_event_pb2 import CorruptEvent


def test_corrupt_event_proto_contract():
    assert message_class("visio_schema.v1.CorruptEvent") is CorruptEvent
    assert [(field.name, field.number) for field in CorruptEvent.DESCRIPTOR.fields] == [
        ("code", 1), ("timestamp", 2), ("part", 3), ("topic", 4),
        ("error_type", 5), ("detail", 6), ("last_good_timestamp", 7),
        ("sequence", 10), ("record_start_offset", 11), ("inner_offset", 12),
    ]
    descriptor = FileDescriptorProto.FromString(CorruptEvent.DESCRIPTOR.file.serialized_pb)
    assert descriptor.syntax == "proto3"
    message = descriptor.message_type[0]
    assert {number for span in message.reserved_range
            for number in range(span.start, span.end)} == {8, 9}
    assert set(message.reserved_name) == {"shard_start_timestamp", "shard_end_timestamp"}
    fields = {field.name: field for field in message.field}
    for name, kind in (("sequence", FieldDescriptor.TYPE_UINT32),
                       ("record_start_offset", FieldDescriptor.TYPE_UINT64),
                       ("inner_offset", FieldDescriptor.TYPE_UINT64)):
        assert CorruptEvent.DESCRIPTOR.fields_by_name[name].type == kind
        assert CorruptEvent.DESCRIPTOR.fields_by_name[name].has_presence
        assert fields[name].proto3_optional
    assert list(CorruptEvent.Code.items()) == [
        ("CODE_UNSPECIFIED", 0), ("MCAP_SHARD_SKIPPED", 1),
        ("MCAP_TAIL_TRUNCATED", 2), ("VIDEO_AU_PROTOBUF_DROPPED", 3),
        ("VIDEO_AU_CODEC_DROPPED", 4), ("VIDEO_AU_DECODE_RESET", 5),
        ("VIDEO_AU_DECODE_RECOVERED", 6), ("METADATA_FALLBACK", 7),
    ]


@pytest.mark.parametrize("field", ["sequence", "record_start_offset", "inner_offset"])
def test_location_zero_has_explicit_presence(field):
    event = CorruptEvent()
    assert not event.HasField(field)
    setattr(event, field, 0)
    restored = CorruptEvent.FromString(event.SerializeToString())
    assert restored.HasField(field) and getattr(restored, field) == 0
    restored.ClearField(field)
    assert not restored.HasField(field)


@pytest.mark.parametrize("timestamp", [None, 0, 10])
@pytest.mark.parametrize("location", [
    {}, {"sequence": 0}, {"sequence": 2**32 - 1},
    {"record_start_offset": 0}, {"record_start_offset": 2**64 - 1},
    {"record_start_offset": 0, "inner_offset": 0},
    {"record_start_offset": 2**64 - 1, "inner_offset": 2**64 - 1},
    {"sequence": 0, "record_start_offset": 0, "inner_offset": 0},
    {"sequence": 2**32 - 1, "record_start_offset": 2**64 - 1,
     "inner_offset": 2**64 - 1},
])
def test_locations_roundtrip_independently_of_timestamp(timestamp, location):
    event = CorruptEvent(code=CorruptEvent.MCAP_SHARD_SKIPPED, part="part.mcap", **location)
    if timestamp is not None:
        event.timestamp.FromNanoseconds(timestamp)
    restored = CorruptEvent.FromString(event.SerializeToString())
    assert restored == event
    assert restored.HasField("timestamp") == (timestamp is not None)
    for field in ("sequence", "record_start_offset", "inner_offset"):
        assert restored.HasField(field) == (field in location)
