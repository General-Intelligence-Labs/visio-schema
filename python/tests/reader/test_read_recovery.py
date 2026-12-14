"""Transactional sparse reads and bounded isolation of damaged recording parts."""
from __future__ import annotations

import threading

import pytest
from _helpers import FRAME_DT, T0, indexed_frames
from mcap.exceptions import McapError

from visio_schema.reader import Session, ShardBoundary
from visio_schema.v1.corrupt_event_pb2 import CorruptEvent

CAM = "/ego/camera/0"


def _parts(rec):
    paths = []
    for i in range(3):
        b = rec(f"part-{i}.mcap")
        b.add_camera(CAM, indexed_frames(3), t0=T0 + i * 10 * FRAME_DT)
        paths.append(b.write())
    return paths


def _break_body(monkeypatch, paths, bad, *, error=None):
    original = Session._read_messages

    def read(self, path, **kwargs):
        for n, row in enumerate(original(self, path, **kwargs)):
            if path == paths[bad] and n == 2:
                raise error if error is not None else McapError("damaged record boundary")
            yield row

    monkeypatch.setattr(Session, "_read_messages", read)


@pytest.mark.parametrize("bad", [0, 1, 2])
def test_sparse_abort_rolls_back_phase_and_boundaries(rec, monkeypatch, bad):
    paths = _parts(rec)
    trace = []
    pending = []
    committed = []
    coordinator = threading.get_ident()

    def observe(event):
        assert threading.get_ident() == coordinator
        if isinstance(event, ShardBoundary):
            trace.append((event.source, event.phase))
            if event.phase == "start":
                pending.clear()
            elif event.phase == "complete":
                committed.extend(pending)
        else:
            if event.code == CorruptEvent.MCAP_SHARD_SKIPPED:
                assert not any(event.HasField(field) for field in (
                    "sequence", "record_start_offset", "inner_offset"))
            trace.append((event.part, event.code))

    session = Session(paths, best_effort=True, on_event=observe)
    _break_body(monkeypatch, paths, bad)
    for frame in session.keyframe_stream(CAM, every_n=2, attach_exposure=False):
        trace.append((frame.t_ns, "frame"))
        pending.append(frame.t_ns)
    healthy = [T0 + i * 10 * FRAME_DT + j * FRAME_DT
               for i in range(3) if i != bad for j in range(3)]
    assert committed == healthy[::2]
    source = paths[bad].name
    aborted = trace.index((source, "abort"))
    assert trace[aborted + 1] == (source, CorruptEvent.MCAP_SHARD_SKIPPED)
    assert (source, "complete") not in trace
    assert session.stream_summaries()[0].files[bad].status == "corrupt"


def test_filtered_tail_observation_keeps_global_trusted_prefix_boundary(rec):
    from test_truncated import _chop_tail

    b = rec().add_camera(CAM, indexed_frames(8)).add_camera_calib(CAM + "/intrinsics")
    path = b.write()
    _chop_tail(path)
    events = []
    session = Session(path, best_effort=True, on_event=events.append)
    assert session.calibration.cams
    frames = list(session.keyframe_stream(CAM, every_n=2, attach_exposure=False))
    observations = [e for e in events if isinstance(e, CorruptEvent)]
    assert any(e.code == e.MCAP_TAIL_TRUNCATED for e in observations)
    assert {e.part for e in observations} == {path.name}
    assert [frame.t_ns for frame in frames] == [T0 + i * FRAME_DT for i in (0, 2, 4, 6)]
    assert all(event.last_good_timestamp.ToNanoseconds() == T0 + 7 * FRAME_DT
               for event in observations)


@pytest.mark.parametrize("ondemand", [False, True])
def test_event_and_boundary_sources_use_logical_keys_not_materialization_paths(rec, ondemand):
    paths = _parts(rec)
    paths[1].write_bytes(b"")
    events = []
    session = _tolerant_session(paths, ondemand, events.append)
    frames = list(session.keyframe_stream(CAM, attach_exposure=False))
    assert len(frames) == 6
    assert {e.part for e in events if isinstance(e, CorruptEvent)} == {paths[1].name}
    boundaries = [e for e in events if isinstance(e, ShardBoundary)]
    assert {e.source for e in boundaries} == {paths[0].name, paths[2].name}
    assert all(str(paths[0].parent) not in e.SerializeToString().decode("latin1")
               for e in events if isinstance(e, CorruptEvent))
    assert {s.path for s in session.stream_summaries()[0].files} == (
        {p.name for p in paths} if ondemand else {str(p) for p in paths})


def test_duplicate_local_basenames_have_distinct_controlled_keys(rec, tmp_path, monkeypatch):
    paths = []
    for directory in ("download-a", "download-b"):
        (tmp_path / directory).mkdir()
        paths.append(rec(f"{directory}/part.mcap").add_camera(CAM, indexed_frames(2)).write())
    events = []
    session = Session([paths[0], paths[1]], best_effort=True, on_event=events.append)
    original = session._read_messages

    def read(path, **kwargs):
        yield from original(path, **kwargs)
        if path == paths[1]:
            raise McapError(f"{path}: damaged body")

    monkeypatch.setattr(session, "_read_messages", read)
    assert len(list(session.keyframe_stream(CAM, attach_exposure=False))) == 4
    boundaries = [e for e in events if isinstance(e, ShardBoundary)]
    assert [e.source for e in boundaries if e.phase == "start"] == [
        "stream-0/part-0/part.mcap", "stream-0/part-1/part.mcap"]
    skipped = [e for e in events if isinstance(e, CorruptEvent)]
    assert len(skipped) == 1 and skipped[0].part == "stream-0/part-1/part.mcap"
    assert ShardBoundary(skipped[0].part, "abort") in boundaries
    assert all("download-" not in e.source and str(tmp_path) not in e.source for e in boundaries)
    assert str(tmp_path) not in skipped[0].detail
    inventory = session.stream_summaries()[0].files
    assert [part.key for part in inventory] == [
        "stream-0/part-0/part.mcap", "stream-0/part-1/part.mcap"]
    assert next(part.key for part in inventory if part.status == "corrupt") == skipped[0].part


def test_ondemand_forwards_controlled_child_keys_to_provider_keys(rec, tmp_path):
    from test_sharding import LocalProvider

    from visio_schema.reader import OnDemandSession, ShardCatalogBuilder

    paths = []
    for directory in ("cache-a", "cache-b"):
        (tmp_path / directory).mkdir()
        paths.append(rec(f"{directory}/part.mcap").add_camera(CAM, indexed_frames(2)).write())
    provider = LocalProvider()
    provider.paths = {f"recording/part-{i}.mcap": path for i, path in enumerate(paths)}
    catalog = ShardCatalogBuilder.from_provider(provider)
    events = []
    session = OnDemandSession(catalog, provider, best_effort=True, on_event=events.append)
    source = {str(path): key for key, path in provider.paths.items()}
    local = session._local(paths, source=source)
    for path in paths:
        local._shard_recovery(path).event(CorruptEvent.METADATA_FALLBACK)
    assert [e.part for e in events] == list(provider.paths)
    assert all("cache-" not in e.part for e in events)


@pytest.mark.parametrize("parallel", [False, True])
def test_actual_message_sequence_survives_equal_timestamps(rec, parallel):
    b = rec().add_camera(CAM, indexed_frames(4))
    b._rows = [(topic, schema, T0, b"\x80" if i in (0, 2) else payload)
               for i, (topic, schema, _stamp, payload) in enumerate(b._rows)]
    events = []
    session = Session(b.write(), best_effort=True, on_event=events.append)
    frames = list(session.stream([CAM], attach_exposure=False, parallel_decode=parallel))
    assert len(frames) == 2
    assert [e.sequence for e in events] == [0, 0, 1, 2, 2, 3]
    assert [e.code for e in events] == [CorruptEvent.VIDEO_AU_PROTOBUF_DROPPED,
        CorruptEvent.VIDEO_AU_DECODE_RESET, CorruptEvent.VIDEO_AU_DECODE_RECOVERED] * 2
    assert all(e.HasField("sequence") and e.timestamp.ToNanoseconds() == T0 for e in events)
    assert all(not e.HasField("record_start_offset") and not e.HasField("inner_offset")
               for e in events)


def test_sparse_protobuf_failure_uses_complete_source_header_sequence(rec):
    b = rec().add_camera(CAM, indexed_frames(3))
    b._rows = [(topic, schema, T0, b"\x80" if i == 0 else payload)
               for i, (topic, schema, _stamp, payload) in enumerate(b._rows)]
    events = []
    session = Session(b.write(), best_effort=True, on_event=events.append)
    assert len(list(session.keyframe_stream(CAM, attach_exposure=False))) == 2
    dropped = [e for e in events if isinstance(e, CorruptEvent)]
    assert len(dropped) == 1 and dropped[0].HasField("sequence") and dropped[0].sequence == 0


def test_reader_event_rejects_inner_location_without_outer():
    from visio_schema.reader.errors import ReadRecovery

    events = []
    recovery = ReadRecovery("part.mcap", on_event=events.append)
    with pytest.raises(ValueError, match="record_start_offset"):
        recovery.event(CorruptEvent.VIDEO_AU_DECODE_RESET, inner_offset=0)
    assert events == []
    event = recovery.event(CorruptEvent.VIDEO_AU_DECODE_RESET, sequence=0,
                           record_start_offset=0, inner_offset=0)
    assert event.part == "part.mcap"
    assert all(event.HasField(field) for field in (
        "sequence", "record_start_offset", "inner_offset"))


def test_empty_original_group_with_a_healthy_sidecar_is_not_all_corrupt(rec, tmp_path):
    original = tmp_path / "empty-recording"
    original.mkdir()
    sidecar = rec("completed-steps.mcap").add_poses("/derived/steps", n=2).write()
    strict = Session.open(original, sidecars=[sidecar])
    tolerant = Session.open(original, sidecars=[sidecar], best_effort=True)
    assert tolerant.metadata == strict.metadata
    assert tolerant.stream_summaries()[0].origin == 1
    assert [(row.topic, row.t_ns, row.data) for row in tolerant.stream(raw=True)] == [
        (row.topic, row.t_ns, row.data) for row in strict.stream(raw=True)]
    assert not tolerant._corrupt


@pytest.mark.parametrize("with_rotation", [False, True])
def test_parts_identity_is_from_rotation_not_the_filename(rec, with_rotation):
    from test_rotation_continuation import write_rows
    from test_sharding import LocalProvider

    from visio_schema.reader import OnDemandSession, ShardCatalogBuilder

    b = rec("ego_9999.mcap").add_camera(CAM, indexed_frames(2))
    path = write_rows(b.path, [(*row, i) for i, row in enumerate(b._rows)], part=7,
                      recording="recording-token", metadata=with_rotation)
    provider = LocalProvider([path])
    catalog = ShardCatalogBuilder.from_provider(provider)
    eager = Session([path], best_effort=True)
    lazy = OnDemandSession(catalog, provider, best_effort=True)
    for session in (eager, lazy):
        part = session.stream_summaries()[0].files[0]
        assert part.key == path.name
        assert part.recording_id == ("recording-token" if with_rotation else None)
        assert part.part_index == (7 if with_rotation else None)
        assert part.index_source.name == "MCAP_SUMMARY"
    eager._skip_shard(path, McapError("runtime structural error"))
    lazy._skip(catalog.shards[0], McapError("runtime structural error"))
    for session in (eager, lazy):
        part = session.stream_summaries()[0].files[0]
        assert part.status == "corrupt"
        assert part.key == path.name
        assert part.part_index == (7 if with_rotation else None)
        assert part.recording_id == ("recording-token" if with_rotation else None)
    assert eager.stream_summaries()[0].files[0].path == str(path)
    assert lazy.stream_summaries()[0].files[0].path == path.name


@pytest.mark.parametrize("unknown_count", [1, 2])
def test_inventory_unknown_slots_do_not_change_active_recording_order(rec, unknown_count):
    from test_rotation_continuation import write_rows
    from test_sharding import LocalProvider

    from visio_schema.reader import OnDemandSession, ShardCatalog, ShardCatalogBuilder

    first = rec("z-first.mcap").add_camera(CAM, indexed_frames(2), t0=T0 + 20 * FRAME_DT)
    last = rec("a-last.mcap").add_camera(CAM, indexed_frames(2), t0=T0)
    first_path = write_rows(first.path, [(*row, i) for i, row in enumerate(first._rows)], part=0)
    last_path = write_rows(last.path, [(*row, i) for i, row in enumerate(last._rows)], part=2)
    unknown = []
    for i in range(unknown_count):
        path = rec(f"unknown-{i}.mcap").path
        path.write_bytes(b"")
        unknown.append(path)
    inputs = [last_path, *unknown, first_path]
    expected = [first_path.name, *(p.name for p in unknown), last_path.name]
    eager = Session(inputs, best_effort=True)
    control = Session([last_path, first_path], best_effort=True)
    provider = LocalProvider(inputs)
    catalog = ShardCatalogBuilder.from_provider(provider, best_effort=True)
    assert [entry.key for entry in catalog.shards] == expected
    assert ShardCatalog.from_json(catalog.to_json()) == catalog
    lazy = OnDemandSession(catalog, provider, best_effort=True)
    for session in (eager, lazy):
        inventory = session.stream_summaries()[0].files
        assert [part.key for part in inventory] == expected
        assert [part.part_index for part in inventory] == [0, *([None] * unknown_count), 2]
        assert [part.recording_id for part in inventory] == [
            "test-recording", *([None] * unknown_count), "test-recording"]
    assert eager._files == control._files == [first_path, last_path]
    def signature(session):
        return [(f.t_ns, f.image.tobytes()) for f in
                session.keyframe_stream(CAM, attach_exposure=False)]

    assert signature(eager) == signature(control) == signature(lazy)
    assert not provider.pinned
    assert all(p.name not in [key for kind, key in provider.events if kind == "acquire"]
               for p in unknown)


def test_sparse_early_close_is_not_abort(rec):
    paths = _parts(rec)
    events = []
    session = Session(paths, best_effort=True, on_event=events.append)
    frames = session.keyframe_stream(CAM, attach_exposure=False)
    next(frames)
    frames.close()
    assert events == [ShardBoundary(paths[0].name, "start")]


@pytest.mark.parametrize("error", [OSError("disk"), MemoryError("allocation"),
                                    RuntimeError("programming"), ValueError("application")])
def test_non_recording_failure_is_not_quarantined(rec, monkeypatch, error):
    paths = _parts(rec)
    events = []
    session = Session(paths, best_effort=True, on_event=events.append)
    _break_body(monkeypatch, paths, 0, error=error)
    with pytest.raises(type(error)) as caught:
        list(session.keyframe_stream(CAM, attach_exposure=False))
    assert caught.value is error
    assert not any(isinstance(e, CorruptEvent) for e in events)
    assert ShardBoundary(paths[0].name, "abort") not in events


def test_callback_data_shaped_exception_is_not_quarantined(rec):
    paths = _parts(rec)
    error = McapError("callback failed, not damaged data")

    def callback(event):
        if isinstance(event, ShardBoundary) and event.phase == "complete":
            raise error

    session = Session(paths, best_effort=True, on_event=callback)
    with pytest.raises(McapError) as caught:
        list(session.keyframe_stream(CAM, attach_exposure=False))
    assert caught.value is error
    assert not session._corrupt


@pytest.mark.parametrize("entrypoint", ["stream", "keyframe_stream"])
def test_exposure_opt_out_never_looks_up_frame_info(rec, monkeypatch, entrypoint):
    b = rec()
    b.add_camera(CAM, indexed_frames(3))
    session = Session(b.write())

    def forbidden(*args, **kwargs):
        pytest.fail("exposure opt-out consulted frame_info")

    for name in ("_exposure_cams", "_exposure_tracks", "_exposure_at"):
        monkeypatch.setattr(session, name, forbidden)
    stream = (session.stream([CAM], attach_exposure=False) if entrypoint == "stream"
              else session.keyframe_stream(CAM, attach_exposure=False))
    frames = list(stream)
    assert len(frames) == 3
    assert all(f.exposure is None for f in frames)


def test_windowed_reads_never_reopen_a_quarantined_part(rec, monkeypatch):
    paths = _parts(rec)
    session = Session(paths, best_effort=True)
    session._skip_shard(paths[0], McapError("known bad part"))
    session._skip_shard(paths[1], McapError("known bad part"))
    original = session._read_messages
    reads = []

    def read(path, **kwargs):
        assert path not in session._corrupt
        reads.append(path)
        yield from original(path, **kwargs)

    monkeypatch.setattr(session, "_read_messages", read)
    frames = list(session.stream([CAM], start_ns=T0 + 20 * FRAME_DT,
                                 end_ns=T0 + 23 * FRAME_DT, attach_exposure=False))
    assert len(frames) == 3
    assert reads and set(reads) == {paths[2]}


def test_quarantined_shards_cannot_reopen_via_sparse_or_part_session(rec):
    from visio_schema.reader import RecordingReadError

    paths = _parts(rec)
    session = Session(paths, best_effort=True)
    session._skip_shard(paths[1], McapError("bad body"))
    bad = next(s for s in session.stream_summaries()[0].files if s.status == "corrupt")
    with pytest.raises(RecordingReadError):
        with session.part_session(bad):
            pytest.fail("quarantined part was reopened")
    with pytest.raises(RecordingReadError):
        session.require_chunk_indexes()
    with pytest.raises(RecordingReadError):
        session.keyframe_records([CAM], start_ns=T0, end_ns=T0 + 30 * FRAME_DT)
    with pytest.raises(RecordingReadError):
        session.keyframe_records([CAM], start_ns=T0, end_ns=T0 + 3 * FRAME_DT)


@pytest.mark.parametrize("ondemand", [False, True])
def test_sparse_query_after_corrupt_scanned_prefix_still_refuses(rec, ondemand):
    from test_truncated import _chop_tail

    from visio_schema.reader import RecordingReadError

    paths = _parts(rec)
    _chop_tail(paths[0])
    session = _tolerant_session(paths, ondemand)
    if ondemand:
        entry = next(e for e in session.catalog.shards if e.key == paths[0].name)
        session._skip(entry, McapError("corrupt scanned prefix"))
    else:
        session._skip_shard(paths[0], McapError("corrupt scanned prefix"))
    with pytest.raises(RecordingReadError):
        session.keyframe_records([CAM], start_ns=T0 + 20 * FRAME_DT,
                                 end_ns=T0 + 23 * FRAME_DT)


def test_declared_calibration_only_in_quarantined_shard_is_not_empty_success(rec):
    from visio_schema.reader import RecordingReadError

    b = rec("bad-calibration.mcap").add_camera_calib(CAM + "/intrinsics")
    path = b.write()
    # Invalid rotation quarantines a part after its trustworthy Summary was indexed.
    from mcap.writer import Writer

    with path.open("wb") as stream:
        writer = Writer(stream)
        writer.start()
        writer.add_metadata("visio.rotation", {"version": "wrong"})
        from visio_schema import make_channel

        channel = make_channel(CAM + "/intrinsics", b._rows[0][1], stream_id=0)
        schema = writer.register_schema(name=channel.schema_name, encoding="protobuf",
                                        data=channel.schema)
        cid = writer.register_channel(topic=channel.topic, message_encoding="protobuf",
                                      schema_id=schema)
        writer.add_message(cid, log_time=T0, publish_time=T0, data=b._rows[0][3])
        writer.finish()
    healthy = rec("healthy.mcap").add_camera(CAM, indexed_frames(2)).write()
    session = Session([path, healthy], best_effort=True)
    assert session._calib_topics() == [CAM + "/intrinsics"]
    with pytest.raises(RecordingReadError, match="calibration"):
        _ = session.calibration


@pytest.mark.parametrize("as_sidecar", [False, True])
def test_all_matching_camera_shards_failed_is_not_an_empty_success(rec, monkeypatch, as_sidecar):
    from visio_schema.reader import RecordingReadError

    bad = rec("camera.mcap").add_camera(CAM, indexed_frames(3)).write()
    healthy = rec("imu.mcap").add_imu_bundle("/ego/imu/0/raw", T0, [0]).write()
    streams = ([bad], [healthy]) if as_sidecar else ([bad, healthy],)
    session = Session(*streams, best_effort=True)
    original = session._read_messages

    def read(path, **kwargs):
        if path == bad:
            raise McapError("camera body failed")
        yield from original(path, **kwargs)

    monkeypatch.setattr(session, "_read_messages", read)
    with pytest.raises(RecordingReadError, match="matching"):
        list(session.keyframe_stream(CAM, attach_exposure=False))
    assert healthy not in session._corrupt


def _recording_with_quarantined_calibration(rec, kind):
    from test_rotation_continuation import write_rows

    first = rec("first.mcap", capture={"id": "same-recording"}).add_camera(CAM, indexed_frames(2))
    bad = rec("bad.mcap")
    if kind == "camera":
        first.add_camera_calib(CAM + "/intrinsics")
        missing = "/ego/camera/1/intrinsics"
        bad.add_camera_calib(missing)
    elif kind == "imu_info":
        missing = "/ego/imu/0/info"
        bad.add_imu_calib(missing)
    else:
        missing = "/ego/imu/0/extrinsics"
        bad.add_extrinsics(missing, T=(0, 0, 0), child="imu0")
    bad_path = write_rows(bad.path, [(*row, i) for i, row in enumerate(bad._rows)], part=-1)
    return [first.write(), bad_path], missing


@pytest.mark.parametrize("kind", ["camera", "imu_info", "extrinsics"])
@pytest.mark.parametrize("ondemand, accessor", [
    (False, "calibration"), (False, "calibrations"), (True, "calibration"),
])
def test_calibration_coverage_refuses_quarantined_declarations(rec, kind, ondemand, accessor):
    from visio_schema.reader import RecordingReadError

    paths, missing = _recording_with_quarantined_calibration(rec, kind)
    session = _tolerant_session(paths, ondemand)
    with pytest.raises(RecordingReadError, match=missing):
        getattr(session, accessor)
    summary = next(s for s in session.stream_summaries()[0].files
                   if s.path == (paths[0].name if ondemand else str(paths[0])))
    assert summary.status == "ok"


@pytest.mark.parametrize("ondemand, accessor", [
    (False, "calibration"), (False, "calibrations"), (True, "calibration"),
])
def test_calibration_coverage_preserves_undeclared_empty_values(rec, ondemand, accessor):
    path = rec().add_camera(CAM, indexed_frames(2)).write()
    session = _tolerant_session([path], ondemand)
    calibration = getattr(session, accessor)
    if accessor == "calibrations":
        assert calibration == {}
    else:
        assert calibration.cams == {} and calibration.T_cam_imu is None
    assert session.metadata.capture == {}


def test_ondemand_calibration_coverage_continues_after_nonempty_first_camera(rec):
    first = (rec("first.mcap", capture={"id": "same-recording"})
             .add_camera(CAM, indexed_frames(2)).add_camera_calib(CAM + "/intrinsics").write())
    second = (rec("second.mcap", capture={"id": "same-recording"})
              .add_camera_calib("/ego/camera/1/intrinsics")
              .add_imu_calib("/ego/imu/0/info")
              .add_extrinsics("/ego/imu/0/extrinsics", T=(0, 0, 0), child="imu0").write())
    events = []
    lazy = _tolerant_session([first, second], True, events.append)
    calibration = lazy.calibration
    assert sorted(calibration.cams) == [CAM, "/ego/camera/1"]
    assert calibration.imu_rate_hz == 200
    assert calibration.T_cam_imu is not None
    assert all(s.status == "ok" for s in lazy.stream_summaries()[0].files)
    assert not lazy._provider.pinned and lazy._provider.peak == 1
    assert all(e.code == CorruptEvent.METADATA_FALLBACK for e in events)


@pytest.mark.parametrize("complete_sibling", [False, True])
def test_ondemand_calibration_coverage_tracks_actual_records(rec, tmp_path, complete_sibling):
    from _helpers import CAM_CALIB
    from test_rotation_continuation import write_rows

    from visio_schema.reader import RecordingReadError

    builder = rec().add_camera_calib(CAM + "/intrinsics")
    missing = "/ego/camera/1/intrinsics"
    path = write_rows(tmp_path / "declared.mcap",
                      [(*row, i) for i, row in enumerate(builder._rows)], part=0,
                      declared=[(missing, CAM_CALIB)])
    paths = [path]
    if complete_sibling:
        sibling = rec().add_camera_calib(missing)
        paths.append(write_rows(tmp_path / "sibling.mcap",
                                [(*row, i) for i, row in enumerate(sibling._rows)], part=1))
    session = _tolerant_session(paths, True)
    if complete_sibling:
        assert sorted(session.calibration.cams) == [CAM, "/ego/camera/1"]
    else:
        with pytest.raises(RecordingReadError, match=missing):
            _ = session.calibration
    assert all(s.status == "ok" for s in session.stream_summaries()[0].files)


def test_stream_continues_after_structural_failure_without_flushing(rec, monkeypatch):
    paths = _parts(rec)
    events = []
    session = Session(paths, best_effort=True, on_event=events.append)
    _break_body(monkeypatch, paths, 1)
    frames = list(session.stream([CAM], attach_exposure=False))
    assert [f.t_ns for f in frames][-3:] == [T0 + (20 + i) * FRAME_DT for i in range(3)]
    assert session.stream_summaries()[0].files[1].status == "corrupt"
    assert any(e.code == CorruptEvent.MCAP_SHARD_SKIPPED for e in events)


@pytest.mark.parametrize("ondemand", [False, True])
def test_best_effort_sparse_keeps_public_frame_type_and_pixels(rec, ondemand):
    paths = _parts(rec)
    strict = list(Session(paths).keyframe_stream(CAM, attach_exposure=False))
    session = _tolerant_session(paths, ondemand)
    tolerant = list(session.keyframe_stream(CAM, attach_exposure=False))
    assert len(strict) == len(tolerant) == 9
    assert [(f.t_ns, f.image.tobytes()) for f in tolerant] == [
        (f.t_ns, f.image.tobytes()) for f in strict]
    assert all(type(f) is type(strict[0]) for f in tolerant)


@pytest.mark.parametrize("mode", ["emit", "flush", "duplicate", "overflow"])
def test_gpu_delayed_recovery_preserves_only_unambiguous_source_sequence(rec, monkeypatch, mode):
    import numpy as np

    from visio_schema import message_class
    from visio_schema.reader import _gpu_decode
    from visio_schema.reader import session as session_module
    from visio_schema.reader._decode import VideoBitstreamError
    from visio_schema.reader.domain import VIDEO_SCHEMA

    class Decoder:
        def __init__(self, fmt):
            self.pending = []

        def decode(self, data, stamp):
            if data == b"bad":
                raise VideoBitstreamError("bad AU")
            self.pending.append(stamp)
            if mode in ("emit", "duplicate") and len(self.pending) >= 2:
                return [(self.pending.pop(0), np.zeros((2, 2, 3), dtype=np.uint8), None)]
            return []

        def flush(self):
            pending, self.pending = self.pending, []
            return [(stamp, np.zeros((2, 2, 3), dtype=np.uint8), None) for stamp in pending]

    monkeypatch.setattr(_gpu_decode, "NvDecoder", Decoder)
    monkeypatch.setattr(session_module, "is_keyframe", lambda *_args: True)
    path = rec().add_camera(CAM, indexed_frames(2)).write()
    events = []
    session = Session(path, best_effort=True, on_event=events.append)
    context = session._shard_recovery(path)
    state = {}
    video = message_class(VIDEO_SCHEMA)(format="h265", frame_id="camera", data=b"bad")
    emit, _ = session._gpu_video_decoders(video, state=state, attach_exposure=False,
                                          recovery=context)
    context.message_sequence = 7
    assert list(emit(CAM, T0)) == []
    video.data = b"good"
    context.message_sequence = 0
    assert list(emit(CAM, T0 + FRAME_DT)) == []
    if mode in ("emit", "flush"):
        later = session._recovery.for_shard("next-part.mcap")
        later.message_sequence = 99
        emit, flush = session._gpu_video_decoders(video, state=state, attach_exposure=False,
                                                  recovery=later)
        frames = list(emit(CAM, T0 + 2 * FRAME_DT) if mode == "emit" else flush())
    elif mode == "duplicate":
        context.message_sequence = 99
        frames = list(emit(CAM, T0 + FRAME_DT))
    else:
        for i in range(1, 65):
            context.message_sequence = i
            assert list(emit(CAM, T0 + (i + 1) * FRAME_DT)) == []
        context.message_sequence = 99
        _emit, flush = session._gpu_video_decoders(video, state=state, attach_exposure=False,
                                                   recovery=context)
        frames = list(flush())
        assert len(state["message_sources"][CAM]) <= 64
    assert frames[0][0] == T0 + FRAME_DT
    reset, recovered = events
    assert reset.code == CorruptEvent.VIDEO_AU_DECODE_RESET and reset.sequence == 7
    assert recovered.code == CorruptEvent.VIDEO_AU_DECODE_RECOVERED
    if mode in ("emit", "flush"):
        assert recovered.part == path.name
        assert recovered.HasField("sequence") and recovered.sequence == 0
    else:
        assert not recovered.HasField("sequence")
    assert not recovered.HasField("record_start_offset") and not recovered.HasField("inner_offset")


@pytest.mark.parametrize("failure", ["protobuf", "bitstream"])
def test_gpu_av1_cannot_wait_forever_after_an_unrecoverable_reset(rec, monkeypatch, failure):
    import numpy as np
    from google.protobuf.message import DecodeError

    from visio_schema import message_class
    from visio_schema.reader import _gpu_decode
    from visio_schema.reader._decode import VideoBitstreamError, VideoCodecError
    from visio_schema.reader.domain import VIDEO_SCHEMA

    class Decoder:
        def __init__(self, fmt):
            assert fmt == "av1"

        def decode(self, data, timestamp):
            if data == b"corrupt":
                raise VideoBitstreamError("explicit bitstream failure")
            return [(timestamp, np.zeros((2, 2, 3), dtype=np.uint8), None)]

        def flush(self):
            return []

    monkeypatch.setattr(_gpu_decode, "NvDecoder", Decoder)
    path = rec().add_camera(CAM, indexed_frames(2)).write()
    events = []
    session = Session(path, best_effort=True, on_event=events.append)
    video = message_class(VIDEO_SCHEMA)(format="av1", data=b"valid", frame_id="camera")
    emit, _flush = session._gpu_video_decoders(
        video, attach_exposure=False, recovery=session._shard_recovery(path))
    assert len(list(emit(CAM, T0))) == 1
    if failure == "protobuf":
        assert list(emit.drop(CAM, T0 + FRAME_DT, DecodeError("bad video protobuf"))) == []
    else:
        video.data = b"corrupt"
        assert list(emit(CAM, T0 + FRAME_DT)) == []
    video.data = b"valid"
    with pytest.raises(VideoCodecError, match="independent-keyframe"):
        list(emit(CAM, T0 + 2 * FRAME_DT))
    assert all(e.code != CorruptEvent.VIDEO_AU_DECODE_RECOVERED for e in events)


@pytest.mark.parametrize("ondemand", [False, True])
def test_intact_footer_with_broken_summary_is_not_tail_recovery(rec, ondemand):
    import struct

    from test_truncated import _summary_start

    paths = _parts(rec)
    data = bytearray(paths[1].read_bytes())
    offset = _summary_start(paths[1])
    struct.pack_into("<Q", data, offset + 1, 1 << 63)
    paths[1].write_bytes(data)
    session = _tolerant_session(paths, ondemand)
    frames = list(session.keyframe_stream(CAM, attach_exposure=False))
    assert len(frames) == 6
    bad = next(s for s in session.stream_summaries()[0].files if s.status == "corrupt")
    assert bad.index_source is None
    assert bad.start_ns is bad.end_ns is None
    if ondemand:
        from visio_schema.reader import ShardCatalog

        catalog = ShardCatalog.from_json(session.catalog.to_json())
        assert next(e for e in catalog.shards if e.status == "corrupt").index_source is None


def _tolerant_session(paths, ondemand, on_event=None):
    if not ondemand:
        return Session(paths, best_effort=True, on_event=on_event)
    from test_sharding import LocalProvider

    from visio_schema.reader import OnDemandSession, ShardCatalogBuilder

    provider = LocalProvider(paths)
    catalog = ShardCatalogBuilder.from_provider(provider, best_effort=True)
    return OnDemandSession(catalog, provider, best_effort=True, on_event=on_event)


@pytest.mark.parametrize("ondemand", [False, True])
def test_lz4_body_damage_isolated_without_catching_generic_runtime(rec, monkeypatch, ondemand):
    from functools import partial

    import _helpers
    from mcap.writer import CompressionType, Writer

    pytest.importorskip("lz4.frame")
    monkeypatch.setattr(_helpers, "Writer", partial(Writer, compression=CompressionType.LZ4))
    paths = _parts(rec)
    data = bytearray(paths[1].read_bytes())
    offset = data.find(b"\x04\x22\x4d\x18")
    assert offset > 0
    data[offset] ^= 1
    paths[1].write_bytes(data)
    events = []
    session = _tolerant_session(paths, ondemand, events.append)
    frames = list(session.keyframe_stream(CAM, attach_exposure=False))
    assert len(frames) == 6
    assert (paths[1].name if ondemand else paths[1]) in session._corrupt
    assert any(isinstance(e, CorruptEvent) and e.code == e.MCAP_SHARD_SKIPPED for e in events)


def test_lz4_shaped_runtime_from_other_code_is_not_recording_corruption(tmp_path):
    from visio_schema.reader.session import _checked_mcap_messages

    error = RuntimeError("LZ4F_getFrameInfo failed with code: ERROR_frameType_unknown")

    def rows():
        raise error
        yield

    with pytest.raises(RuntimeError) as caught:
        list(_checked_mcap_messages(rows(), tmp_path / "source.mcap"))
    assert caught.value is error


@pytest.mark.parametrize("ondemand", [False, True])
def test_bad_chunk_crc_is_not_a_healthy_best_effort_shard(rec, ondemand):
    import struct

    from mcap.records import Chunk
    from mcap.stream_reader import StreamReader

    paths = _parts(rec)
    with paths[1].open("rb") as stream:
        chunk = next(r for r in StreamReader(stream, emit_chunks=True).records
                     if isinstance(r, Chunk))
    data = paths[1].read_bytes()
    crc = struct.pack("<I", chunk.uncompressed_crc)
    assert chunk.uncompressed_crc and data.count(crc) == 1
    paths[1].write_bytes(data.replace(crc, struct.pack("<I", chunk.uncompressed_crc ^ 1)))
    session = _tolerant_session(paths, ondemand)
    frames = list(session.keyframe_stream(CAM, attach_exposure=False))
    assert len(frames) == 6
    assert (paths[1].name if ondemand else paths[1]) in session._corrupt
