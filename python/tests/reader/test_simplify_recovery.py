"""Regression coverage for recovery ownership and bounded metadata work."""
from __future__ import annotations

import gc
import io
import weakref
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from _helpers import FRAME_DT, T0, indexed_frames, unindexed_mcap
from mcap.writer import Writer
from test_rotation_continuation import write_rows
from test_sharding import CAM, LocalProvider

from visio_schema import make_channel
from visio_schema.reader import IndexSource, OnDemandSession, Session, ShardCatalogBuilder, ShardRef
from visio_schema.reader import sharding as sharding_module
from visio_schema.reader.errors import RecordingCorruption, RecordingReadError
from visio_schema.v1.corrupt_event_pb2 import CorruptEvent


def test_skipped_part_does_not_retain_traceback_buffers(rec, monkeypatch):
    bad = rec('bad.mcap').add_camera(CAM, indexed_frames(2)).write()
    good = rec('good.mcap').add_camera(CAM, indexed_frames(2), t0=T0 + 10 * FRAME_DT).write()
    session = Session([bad, good], best_effort=True)
    original = session._read_messages
    buffers = []

    def read(path, **kwargs):
        if path == bad:
            buffer = np.empty(8 * 1024 * 1024, dtype=np.uint8)
            buffers.append(weakref.ref(buffer))
            raise RecordingCorruption('broken chunk')
        yield from original(path, **kwargs)

    monkeypatch.setattr(session, '_read_messages', read)
    assert len(list(session.keyframe_stream(CAM, attach_exposure=False))) == 2
    gc.collect()
    assert buffers and all(ref() is None for ref in buffers)
    assert session._corrupt == {bad}


def _truncate_before_first_message(path):
    channel = make_channel(CAM, 'foxglove.CompressedVideo', stream_id=0)
    output = io.BytesIO()
    writer = Writer(output, use_chunking=False)
    writer.start()
    schema = writer.register_schema(channel.schema_name, 'protobuf', channel.schema)
    stream = writer.register_channel(CAM, 'protobuf', schema)
    prefix_end = len(output.getvalue())
    writer.add_message(stream, T0, b'payload', T0)
    writer.finish()
    path.write_bytes(output.getvalue()[:prefix_end + 5])
    return path


@pytest.mark.parametrize('remote', [False, True])
def test_zero_message_truncated_part_is_corrupt_in_both_inventories(rec, remote):
    bad = _truncate_before_first_message(rec('incomplete.mcap').path)
    good = rec('healthy.mcap').add_camera(CAM, indexed_frames(2)).write()
    key = 'recording/logical-part.mcap'
    provider = LocalProvider()
    provider.paths = {key: bad, good.name: good}
    events = []
    builder = ShardCatalogBuilder(best_effort=True, on_event=events.append)
    for logical, path in provider.paths.items():
        if remote:
            builder.index_remote_shard(ShardRef(logical, path.stat().st_size), provider=provider)
        else:
            builder.index_local_shard(logical, path)
    catalog = builder.build()
    entry = next(e for e in catalog.shards if e.key == key)
    assert entry.status == 'corrupt' and entry.messages == 0
    assert entry.index_source == IndexSource.LINEAR_SCAN
    skipped = [e for e in events if e.code == CorruptEvent.MCAP_SHARD_SKIPPED]
    assert len(skipped) == 1 and skipped[0].part == key
    eager = Session([bad, good], best_effort=True)
    lazy = OnDemandSession(catalog, provider, best_effort=True)
    assert [f.t_ns for f in lazy.keyframe_stream(CAM, attach_exposure=False)] == [
        f.t_ns for f in eager.keyframe_stream(CAM, attach_exposure=False)]
    sole = replace(catalog, shards=(entry,))
    with pytest.raises(RecordingReadError, match='no readable'):
        OnDemandSession(sole, provider, best_effort=True)
    with pytest.raises(RecordingReadError, match='all recording'):
        Session([bad], best_effort=True)
    assert not provider.pinned


@pytest.mark.parametrize('remote', [False, True])
@pytest.mark.parametrize('best_effort', [False, True])
def test_catalog_diagnostics_redact_materialized_paths(rec, monkeypatch, remote, best_effort):
    path = unindexed_mcap(rec('materialized.mcap').path)
    key = 'recording/logical-part.mcap'
    provider = LocalProvider()
    provider.paths = {key: path}
    original = sharding_module._FileIndex
    error = RecordingCorruption(f'{path}: local parse failure')

    def index(source, **kwargs):
        if isinstance(source, Path):
            raise error
        return original(source, **kwargs)

    monkeypatch.setattr(sharding_module, '_FileIndex', index)
    events = []
    builder = ShardCatalogBuilder(best_effort=best_effort, on_event=events.append)

    def run():
        if remote:
            builder.index_remote_shard(ShardRef(key, path.stat().st_size), provider=provider)
        else:
            builder.index_local_shard(key, path)

    if best_effort:
        run()
        assert builder.build().shards[0].status == 'corrupt'
        assert len(events) == 1
        assert events[0].part == key and events[0].error_type == 'RecordingCorruption'
        assert key in events[0].detail and str(path) not in events[0].detail
        assert str(path.parent) not in events[0].detail
    else:
        with pytest.raises(RecordingCorruption) as caught:
            run()
        assert caught.value is error
        assert events == []
    assert not provider.pinned
    assert provider.events == ([('acquire', key), ('release', key)] if remote else [])


def test_runtime_skip_diagnostics_redact_materialized_paths(rec, monkeypatch):
    bad = rec('bad-materialized.mcap').add_camera(CAM, indexed_frames(2)).write()
    good = rec('healthy.mcap').add_camera(CAM, indexed_frames(2), t0=T0 + 10 * FRAME_DT).write()
    key = 'recording/logical-part.mcap'
    provider = LocalProvider()
    provider.paths = {key: bad, good.name: good}
    catalog = ShardCatalogBuilder.from_provider(provider)
    events = []
    lazy = OnDemandSession(catalog, provider, best_effort=True, on_event=events.append)
    original = Session._keyframe_frames

    def frames(local, *args, **kwargs):
        if Path(local.stream_summaries()[0].files[0].path) == bad:
            raise RecordingCorruption(f'{bad}: framing failed')
        yield from original(local, *args, **kwargs)

    monkeypatch.setattr(Session, '_keyframe_frames', frames)
    assert len(list(lazy.keyframe_stream(CAM, attach_exposure=False))) == 2
    skipped = [e for e in events if isinstance(e, CorruptEvent)
               and e.code == CorruptEvent.MCAP_SHARD_SKIPPED]
    assert len(skipped) == 1 and skipped[0].part == key
    assert key in skipped[0].detail and str(bad.parent) not in skipped[0].detail
    assert skipped[0].error_type == 'RecordingCorruption'
    assert not provider.pinned


def test_rotation_validation_keeps_strict_cause_and_one_quarantine_event(rec):
    builder = rec('rotation.mcap').add_camera(CAM, indexed_frames(2))
    path = write_rows(builder.path, [(*row, i) for i, row in enumerate(builder._rows)],
                      0, continuation='invalid')
    strict = ShardCatalogBuilder()
    with pytest.raises(RecordingCorruption) as caught:
        strict.index_local_shard('logical.mcap', path)
    assert isinstance(caught.value.__cause__, ValueError)
    events = []
    tolerant = ShardCatalogBuilder(best_effort=True, on_event=events.append)
    tolerant.index_local_shard('logical.mcap', path)
    (entry,) = tolerant.build().shards
    assert entry.status == 'corrupt' and entry.messages == 2
    assert entry.index_source == IndexSource.MCAP_SUMMARY
    assert (entry.start_ns, entry.end_ns) == (T0, T0 + FRAME_DT)
    assert len(events) == 1 and events[0].part == 'logical.mcap'
    assert events[0].code == CorruptEvent.MCAP_SHARD_SKIPPED
    assert events[0].error_type == type(caught.value).__name__


@pytest.mark.parametrize('metadata_known', [False, True])
def test_capture_absence_only_shortcuts_known_metadata_inventory(rec, metadata_known):
    paths = [rec(f'part-{i}.mcap').add_camera(
        CAM, indexed_frames(2), t0=T0 + i * 10 * FRAME_DT,
    ).add_camera_calib(CAM).write() for i in range(3)]
    provider = LocalProvider(paths)
    catalog = ShardCatalogBuilder.from_provider(provider)
    if not metadata_known:
        catalog = replace(catalog, shards=tuple(
            replace(e, metadata_names=None) for e in catalog.shards))
    provider.events.clear()
    lazy = OnDemandSession(catalog, provider, best_effort=True)
    eager = Session(paths, best_effort=True)
    assert lazy.metadata.capture == eager.metadata.capture == {}
    assert lazy.calibration.cams.keys() == eager.calibration.cams.keys()
    for topic in eager.calibration.cams:
        np.testing.assert_array_equal(lazy.calibration.cams[topic].K,
                                      eager.calibration.cams[topic].K)
    acquired = [key for op, key in provider.events if op == 'acquire']
    assert acquired == [p.name for p in paths[:1 if metadata_known else 3]]
    assert not provider.pinned
