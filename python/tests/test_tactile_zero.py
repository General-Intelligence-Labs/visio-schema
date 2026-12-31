"""The same zero-calibration bytes are read by nanopb, Python and TS."""

import _golden
import pytest
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

from visio_schema.v1.calibration import tactile_pb2
from visio_schema.wire import nanopb_bounds

VECTORS = _golden.load("tactile_vectors.txt")


def test_old_layout():
    raw = VECTORS["legacy.layout"]
    layout = tactile_pb2.TactileLayout.FromString(raw)
    assert not layout.HasField("zero")
    assert layout.groups[0].fields[0].type == 4
    assert layout.points[0].part == "thumb"
    assert layout.SerializeToString() == raw


@pytest.mark.parametrize("name,count,stride", [
    ("moxian.layout", 460, 1),
    ("tachin.layout", 1024, 2),
])
def test_complete_zero(name, count, stride):
    raw = VECTORS[name]
    layout = tactile_pb2.TactileLayout.FromString(raw)
    zero = layout.zero
    assert zero.unit == "glove-1"
    assert zero.binding_generation == 9007199254740993
    assert zero.calibration_id == "boot-a/zero-1"
    assert zero.start_time.seconds == 9007199254
    assert zero.end_time.seconds == 9007199259
    assert zero.start_time.nanos == zero.end_time.nanos == 123
    assert zero.sample_count == 4
    assert zero.scalar_stride_bytes == stride
    assert len(zero.means) == count
    expected = ([i % 255 + 0.25 for i in range(count)] if stride == 1
                else [i - 511.5 for i in range(count)])
    assert list(zero.means) == expected
    assert layout.SerializeToString() == raw


@pytest.mark.parametrize("name", ["moxian.layout", "tachin.layout"])
def test_legacy_reader(name):
    # Frozen before adding Zero, rather than derived from the changed schema.
    files = descriptor_pb2.FileDescriptorSet.FromString(
        VECTORS["legacy.descriptor"]
    )
    pool = descriptor_pool.DescriptorPool()
    for file in files.file:
        pool.Add(file)
    legacy = message_factory.GetMessageClass(pool.FindMessageTypeByName(
        "visio_schema.v1.calibration.TactileLayout"
    ))
    layout = legacy.FromString(VECTORS[name])
    assert "zero" not in layout.DESCRIPTOR.fields_by_name
    assert layout.points[0].part == "thumb"
    assert (layout.points[0].x, layout.points[0].y) == (1, 2)
    layout.DiscardUnknownFields()
    expected = legacy.FromString(VECTORS["legacy.layout"])
    expected.groups[0].fields[0].type = 1 if name == "moxian.layout" else 4
    assert expected.SerializeToString() == layout.SerializeToString()


def test_capacity_is_device_bound():
    # Host protobuf accepts this wire shape; nanopb must reject it. A host
    # producer uses the published bound rather than its decoder as a limit.
    layout = tactile_pb2.TactileLayout.FromString(VECTORS["oversized.layout"])
    key = "visio_schema.v1.calibration.TactileLayout.Zero.means"
    assert len(layout.zero.means) == 1025
    assert nanopb_bounds.NANOPB_MAX_COUNT[key] == 1024
