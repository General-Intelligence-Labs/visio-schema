"""Bootstrap quarantine, trustworthy inventory, and transactional metadata fallback."""

from __future__ import annotations

import errno

import numpy as np
import pytest
from _helpers import FRAME_DT, T0, RecBuilder, stereo_calib_builder, unindexed_mcap
from google.protobuf.message import DecodeError
from mcap.exceptions import InvalidMagic, McapError, UnsupportedCompressionError
from mcap.records import Metadata
from mcap.writer import Writer
from test_rotation_continuation import write_rows
from test_truncated import _chop_tail

from visio_schema import message_class
from visio_schema.reader import IndexSource, RecordingReadError, Session
from visio_schema.reader.errors import RecordingCorruption
from visio_schema.reader.session import _FileIndex
from visio_schema.v1.corrupt_event_pb2 import CorruptEvent


def _part(path, *, t0=T0, capture=None, device=None, calibration=False):
    builder = RecBuilder(path, device=device, capture=capture)
    builder.add_poses("/pose/x", n=2, t0=t0)
    if calibration:
        builder.add_camera_calib("/ego/camera/0/intrinsics")
        builder.add_camera_calib("/ego/camera/1/intrinsics")
    return builder.write()


@pytest.mark.parametrize("bad_pos", [0, 1, 2])
@pytest.mark.parametrize("damage", ["zero", "magic", "rotation"])
def test_bootstrap_quarantines_one_part_and_retains_inventory(tmp_path, bad_pos, damage):
    paths = [_part(tmp_path / f"ego_{i:04}.mcap", t0=T0 + i * 10 * FRAME_DT)
             for i in range(3)]
    bad = paths[bad_pos]
    if damage == "zero":
        bad.write_bytes(b"")
    elif damage == "magic":
        bad.write_bytes(b"not an MCAP recording")
    else:
        builder = RecBuilder(bad).add_poses("/pose/x", n=2)
        rows = [(*row, i) for i, row in enumerate(builder._rows)]
        write_rows(bad, rows, bad_pos, continuation="invalid")
    events = []
    session = Session(paths, best_effort=True, on_event=events.append)
    assert session._files == [path for path in paths if path != bad]
    summaries = {item.path: item for item in session.stream_summaries()[0].files}
    assert set(summaries) == {str(path) for path in paths}
    assert summaries[str(bad)].status == "corrupt"
    skipped = [event for event in events if event.code == CorruptEvent.MCAP_SHARD_SKIPPED]
    assert len(skipped) == 1 and skipped[0].part == bad.name
    assert (summaries[str(bad)].start_ns is not None) == (damage == "rotation")
    assert (summaries[str(bad)].end_ns is not None) == (damage == "rotation")
    assert summaries[str(bad)].key == skipped[0].part
    assert summaries[str(bad)].index_source == (
        IndexSource.MCAP_SUMMARY if damage == "rotation" else None)


def test_dangling_schema_is_preserved_in_strict_inventory_but_quarantined_in_best_effort(tmp_path):
    bad = tmp_path / "dangling.mcap"
    with bad.open("wb") as file:
        writer = Writer(file)
        writer.start()
        channel = writer.register_channel(
            topic="/broken", message_encoding="protobuf", schema_id=777)
        writer.add_message(channel_id=channel, log_time=T0, publish_time=T0, data=b"")
        writer.finish()
    assert Session(bad, require_index=True).topics()[0].schema_name == ""
    healthy = _part(tmp_path / "healthy.mcap")
    session = Session([bad, healthy], best_effort=True)
    assert session._files == [healthy]
    summary = next(item for item in session.stream_summaries()[0].files
                   if item.path == str(bad))
    assert summary.status == "corrupt" and summary.index_source == IndexSource.MCAP_SUMMARY


def test_unresolved_message_channel_is_a_narrow_data_error(tmp_path):
    bad = tmp_path / "message-channel.mcap"
    with bad.open("wb") as file:
        writer = Writer(file)
        writer.start()
        writer.add_message(channel_id=66, log_time=T0, publish_time=T0, data=b"")
        writer.finish()
    session = Session(bad)
    with pytest.raises(RecordingCorruption, match="undefined channel or schema"):
        list(session._read_messages(bad))


def test_zero_byte_never_opens_a_reader(tmp_path, monkeypatch):
    import visio_schema.reader.session as module

    healthy = _part(tmp_path / "healthy.mcap")
    zero = tmp_path / "empty.mcap"
    zero.touch()
    reader = module.make_reader
    seen = []

    def checked(file):
        assert file.name != str(zero)
        seen.append(file.name)
        return reader(file)

    monkeypatch.setattr(module, "make_reader", checked)
    session = Session([zero, healthy], best_effort=True)
    assert session._files == [healthy] and seen


def test_all_recording_parts_unavailable_even_with_a_sidecar(tmp_path):
    bad = tmp_path / "broken.mcap"
    bad.write_bytes(b"broken")
    sidecar = _part(tmp_path / "sidecar.mcap")
    with pytest.raises(RecordingReadError, match="all recording shards"):
        Session([bad], [sidecar], best_effort=True)


def test_bad_sidecar_is_never_quarantined(tmp_path):
    main = _part(tmp_path / "main.mcap")
    sidecar = tmp_path / "sidecar.mcap"
    sidecar.write_bytes(b"broken!!")
    with pytest.raises(InvalidMagic):
        Session.open(main, sidecars=[sidecar], best_effort=True)


def test_require_index_best_effort_skips_without_scan(tmp_path, monkeypatch):
    indexed = _part(tmp_path / "indexed.mcap")
    unindexed = unindexed_mcap(tmp_path / "unindexed.mcap")

    def forbidden(_self):
        pytest.fail("require_index must not scan")

    monkeypatch.setattr(_FileIndex, "_scan", forbidden)
    session = Session([unindexed, indexed], require_index=True, best_effort=True)
    assert session._files == [indexed]
    assert {item.status for item in session.stream_summaries()[0].files} == {"ok", "corrupt"}


@pytest.mark.parametrize("error", [OSError(errno.EIO, "disk error"),
                                  OSError(errno.EINVAL, "not a short footer"),
                                  TimeoutError("timeout"), MemoryError("allocation"),
                                  UnsupportedCompressionError("zstd")])
def test_summary_operational_failures_are_never_quarantined(tmp_path, monkeypatch, error):
    import visio_schema.reader.session as module

    path = _part(tmp_path / "part.mcap")

    class Reader:
        def get_summary(self):
            raise error

    monkeypatch.setattr(module, "make_reader", lambda _file: Reader())
    with pytest.raises(type(error)) as raised:
        Session(path, best_effort=True)
    assert raised.value is error


def test_index_source_distinguishes_summary_and_prefix(tmp_path):
    intact = _part(tmp_path / "intact.mcap")
    truncated = _part(tmp_path / "truncated.mcap", t0=T0 + 100 * FRAME_DT)
    _chop_tail(truncated)
    scanned = unindexed_mcap(tmp_path / "unindexed.mcap")
    assert _FileIndex(intact).index_source == IndexSource.MCAP_SUMMARY
    assert _FileIndex(scanned).index_source == IndexSource.LINEAR_SCAN
    session = Session([intact, truncated])
    summaries = {item.path: item for item in session.stream_summaries()[0].files}
    assert summaries[str(intact)].index_source == IndexSource.MCAP_SUMMARY
    assert summaries[str(truncated)].index_source == IndexSource.LINEAR_SCAN


def test_runtime_corruption_preserves_summary_bounds_and_skip_is_idempotent(tmp_path):
    path = _part(tmp_path / "part.mcap")
    events = []
    session = Session(path, best_effort=True, on_event=events.append)
    before = session.stream_summaries()[0].files[0]
    session._skip_shard(path, RecordingCorruption("body framing"), last_good_ns=T0)
    session._skip_shard(path, RecordingCorruption("same shard"))
    after = session.stream_summaries()[0].files[0]
    assert after.status == "corrupt" and after.index_source == IndexSource.MCAP_SUMMARY
    assert (after.start_ns, after.end_ns) == (before.start_ns, before.end_ns)
    assert len(events) == 1
    assert after.start_ns == T0
    assert after.key == events[0].part
    assert events[0].last_good_timestamp.ToNanoseconds() == T0


def test_scanned_prefix_retains_prefix_inventory_after_skip(tmp_path):
    path = _part(tmp_path / "truncated.mcap")
    _chop_tail(path)
    events = []
    session = Session(path, best_effort=True, on_event=events.append)
    session._skip_shard(path, RecordingCorruption("missing channel"))
    skipped = [event for event in events if event.code == CorruptEvent.MCAP_SHARD_SKIPPED]
    assert len(skipped) == 1
    part = session.stream_summaries()[0].files[0]
    assert part.status == "corrupt" and part.index_source == IndexSource.LINEAR_SCAN
    assert part.key == skipped[0].part
    assert part.start_ns == T0 and part.end_ns is not None


@pytest.mark.parametrize("failure", [McapError("callback"), KeyError("callback")])
def test_skip_callback_failure_keeps_identity(tmp_path, failure):
    path = tmp_path / "bad.mcap"
    path.write_bytes(b"broken")

    def callback(_event):
        raise failure

    with pytest.raises(type(failure)) as raised:
        Session(path, best_effort=True, on_event=callback)
    assert raised.value is failure


def test_tail_event_preserves_prefix_and_callback_failure(tmp_path):
    path = _part(tmp_path / "tail.mcap")
    _chop_tail(path)
    events = []
    session = Session(path, best_effort=True, on_event=events.append)
    assert session.topics()[0].message_count == 2
    assert any(event.code == CorruptEvent.MCAP_TAIL_TRUNCATED for event in events)
    failure = KeyError("callback is not an unresolved MCAP channel")

    def callback(_event):
        raise failure

    with pytest.raises(KeyError) as raised:
        Session(path, best_effort=True, on_event=callback)
    assert raised.value is failure


def test_capture_failure_discards_partial_answer_and_uses_next_shard(tmp_path, monkeypatch):
    first = _part(tmp_path / "first.mcap", capture={"session_name": "first"})
    second = _part(tmp_path / "second.mcap", t0=T0 + 100 * FRAME_DT,
                   capture={"session_name": "second"})
    events = []
    session = Session([first, second], best_effort=True, on_event=events.append)
    original = session._iter_file_metadata

    def records(path):
        if path == first:
            yield Metadata(name="visio.capture", metadata={"session_name": "partial"})
            raise McapError("metadata record damaged")
        yield from original(path)

    monkeypatch.setattr(session, "_iter_file_metadata", records)
    assert session.metadata.capture == {"session_name": "second"}
    assert first in session._corrupt
    assert any(event.code == CorruptEvent.METADATA_FALLBACK for event in events)


def test_calibration_failure_discards_the_whole_shard_answer(tmp_path, monkeypatch):
    first = _part(tmp_path / "first.mcap", calibration=True)
    second = _part(tmp_path / "second.mcap", t0=T0 + 100 * FRAME_DT, calibration=True)
    events = []
    session = Session([first, second], best_effort=True, on_event=events.append)
    original = session._read_messages

    def messages(path, **kwargs):
        rows = original(path, **kwargs)
        if path == first:
            yield next(rows)
            raise DecodeError("second calibration is damaged")
        yield from rows

    monkeypatch.setattr(session, "_read_messages", messages)
    calibration = session.calibration
    assert sorted(calibration.cams) == ["/ego/camera/0", "/ego/camera/1"]
    assert first in session._corrupt
    assert any(event.code == CorruptEvent.METADATA_FALLBACK for event in events)


@pytest.mark.parametrize("field", ["metadata", "calibration"])
def test_absent_metadata_retains_strict_empty_semantics(tmp_path, field):
    path = _part(tmp_path / "part.mcap")
    strict = getattr(Session(path), field)
    tolerant = getattr(Session(path, best_effort=True), field)
    if field == "metadata":
        assert strict == tolerant
        assert not tolerant.capture
    else:
        assert strict.cams == tolerant.cams == {}
        assert strict.T_cam_imu is tolerant.T_cam_imu is None


def _semantic_calibration_part(path, damage=None):
    builder = stereo_calib_builder(path)
    for i, (topic, schema, timestamp, payload) in enumerate(builder._rows):
        proto = message_class(schema).FromString(payload)
        if topic == "/ego/camera/0/intrinsics" and damage is not None:
            proto.K[0] = 111.0
        if topic == "/ego/camera/1/intrinsics":
            if damage in ("K_length", "R_length", "P_length"):
                field = damage[0]
                del getattr(proto, field)[:]
                getattr(proto, field).extend([1.0] * (8 if field != "P" else 11))
            elif damage in ("K_nan", "D_inf", "R_nan", "P_nan"):
                field = damage[0]
                if not getattr(proto, field):
                    getattr(proto, field).extend([0.0] * (9 if field == "R" else 12))
                getattr(proto, field)[0] = float("inf" if field == "D" else "nan")
        if topic == "/ego/camera/1/extrinsics":
            if damage == "empty_transform":
                proto.Clear()
            elif damage == "zero_quaternion":
                proto.rotation.Clear()
            elif damage in ("nan_quaternion", "inf_quaternion"):
                proto.rotation.x = float("nan" if damage.startswith("nan") else "inf")
            elif damage == "nan_translation":
                proto.translation.x = float("nan")
        if topic == "/ego/imu/0/info":
            if damage == "nan_imu_offset":
                proto.time_offset_to_cam0_s = float("nan")
            elif damage == "overflow_imu_offset":
                proto.time_offset_to_cam0_s = 1e308
        builder._rows[i] = (topic, schema, timestamp, proto.SerializeToString())
    return builder.write()


@pytest.mark.parametrize("damage", [
    "K_length", "R_length", "P_length", "K_nan", "D_inf", "R_nan", "P_nan",
    "empty_transform", "zero_quaternion", "nan_quaternion", "inf_quaternion",
    "nan_translation", "nan_imu_offset", "overflow_imu_offset",
])
@pytest.mark.parametrize("accessor", ["calibration", "calibrations"])
def test_semantic_calibration_damage_is_quarantined_before_commit(tmp_path, damage, accessor):
    first = _semantic_calibration_part(tmp_path / "first.mcap", damage)
    second = _semantic_calibration_part(tmp_path / "second.mcap")
    events = []
    session = Session([first, second], best_effort=True, on_event=events.append)
    actual = getattr(session, accessor)
    expected = getattr(Session(second), accessor)
    if accessor == "calibration":
        actual_cams, expected_cams = actual.cams, expected.cams
        np.testing.assert_array_equal(actual.T_cam_imu, expected.T_cam_imu)
    else:
        actual_cams, expected_cams = actual["/ego"].cameras, expected["/ego"].cameras
    assert actual_cams.keys() == expected_cams.keys()
    for key in actual_cams:
        np.testing.assert_array_equal(actual_cams[key].K, expected_cams[key].K)
    summaries = {item.path: item for item in session.stream_summaries()[0].files}
    assert summaries[str(first)].status == "corrupt"
    assert summaries[str(second)].status == "ok"
    skipped = [event for event in events if event.code == CorruptEvent.MCAP_SHARD_SKIPPED]
    assert len(skipped) == 1 and skipped[0].error_type == "RecordingCorruption"
    assert skipped[0].part == first.name
    assert any(event.code == CorruptEvent.METADATA_FALLBACK and event.part == second.name
               for event in events)


@pytest.mark.parametrize("damage", ["K_length", "empty_transform", "zero_quaternion"])
def test_strict_semantic_calibration_exception_is_unchanged(tmp_path, damage):
    path = _semantic_calibration_part(tmp_path / "part.mcap", damage)
    events = []
    with pytest.raises(ValueError) as raised:
        _ = Session(path, on_event=events.append).calibration
    assert not isinstance(raised.value, RecordingCorruption)
    assert events == []


@pytest.mark.parametrize("field", ["R", "P"])
def test_strict_optional_matrix_length_keeps_existing_none_semantics(tmp_path, field):
    path = _semantic_calibration_part(tmp_path / "part.mcap", field + "_length")
    calibration = Session(path).calibration
    assert getattr(calibration.cams["/ego/camera/1"], field) is None


@pytest.mark.parametrize("accessor", ["calibration", "calibrations"])
def test_best_effort_reference_camera_tombstone_remains_legal(tmp_path, accessor):
    builder = stereo_calib_builder(tmp_path / "part.mcap")
    from visio_schema.reader.domain import FRAME_TF_SCHEMA

    builder._rows.append(("/ego/camera/0/extrinsics", FRAME_TF_SCHEMA, T0,
                          message_class(FRAME_TF_SCHEMA)().SerializeToString()))
    path = builder.write()
    events = []
    session = Session(path, best_effort=True, on_event=events.append)
    getattr(session, accessor)
    assert session.stream_summaries()[0].files[0].status == "ok"
    assert not any(event.code == CorruptEvent.MCAP_SHARD_SKIPPED for event in events)


def test_metadata_fallback_refuses_another_device(tmp_path):
    first = _part(tmp_path / "first.mcap", device="GILABS-00000001")
    second = _part(tmp_path / "second.mcap", device="GILABS-00000002",
                   t0=T0 + 100 * FRAME_DT, capture={"session_name": "other"})
    with pytest.raises(RecordingReadError, match="different devices or recordings"):
        _ = Session([first, second], best_effort=True).metadata


def test_metadata_fallback_refuses_another_recording(tmp_path):
    builder = RecBuilder(tmp_path / "unused.mcap").add_poses("/pose/x", n=2)
    rows = [(*row, i) for i, row in enumerate(builder._rows)]
    first = write_rows(tmp_path / "first.mcap", rows, 0, recording="first")
    second = write_rows(tmp_path / "second.mcap", rows, 1, recording="second")
    with pytest.raises(RecordingReadError, match="different devices or recordings"):
        _ = Session([first, second], best_effort=True).metadata
