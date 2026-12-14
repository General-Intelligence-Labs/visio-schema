"""On-demand reads preserve eager semantics without retaining unpinned files."""

from __future__ import annotations

import io
import json
from contextlib import contextmanager
from dataclasses import replace

import numpy as np
import pytest
from _helpers import FRAME_DT, T0, indexed_frames, unindexed_mcap
from google.protobuf.message import DecodeError
from mcap.exceptions import InvalidMagic, McapError
from mcap.writer import IndexType, Writer
from test_rotation_continuation import write_rows
from test_truncated import _chop_tail, _summary_start

from visio_schema import make_channel
from visio_schema.reader import (
    IndexSource,
    OnDemandSession,
    Session,
    ShardCatalog,
    ShardCatalogBuilder,
    ShardRef,
    SummaryUnavailableError,
    TopicInfo,
    UnsupportedOperationError,
)
from visio_schema.reader.errors import RecordingCorruption, RecordingReadError, ShardBoundary
from visio_schema.reader.session import _FileIndex
from visio_schema.reader.sharding import ProviderError, ShardRotation, _ShardReaderIO
from visio_schema.v1.corrupt_event_pb2 import CorruptEvent

CAM = '/ego/camera/0'


class LocalProvider:
    def __init__(self, paths=(), *, remote=None):
        self.paths = {p.name: p for p in paths}
        self.remote = remote or {}
        self.pinned, self.events, self.ranges = set(), [], []
        self.peak = self.list_calls = 0

    def list_shards(self):
        self.list_calls += 1
        refs = {key: ShardRef(key, path.stat().st_size) for key, path in self.paths.items()}
        refs.update({key: ShardRef(key, len(data)) for key, data in self.remote.items()})
        return list(refs.values())

    def read_at(self, shard, offset, size):
        self.ranges.append((shard.key, offset, size))
        if shard.key in self.remote:
            return self.remote[shard.key][offset : offset + size]
        with self.paths[shard.key].open('rb') as file:
            file.seek(offset)
            return file.read(size)

    @contextmanager
    def acquire(self, shard):
        assert shard.size == self.paths[shard.key].stat().st_size
        assert shard.key not in self.pinned
        self.pinned.add(shard.key)
        self.peak = max(self.peak, len(self.pinned))
        self.events.append(('acquire', shard.key))
        try:
            yield self.paths[shard.key]
        finally:
            self.pinned.remove(shard.key)
            self.events.append(('release', shard.key))

    def prefetch(self, shard):
        self.events.append(('prefetch', shard.key))


@pytest.fixture
def builder():
    return ShardCatalogBuilder()


@pytest.fixture
def shards(rec):
    paths = []
    for i in range(3):
        b = rec(f'{2 - i}.mcap', device='GILABS-test', capture={'id': 'episode'})
        b.add_camera(CAM, indexed_frames(15), t0=T0 + i * 15 * FRAME_DT, keyint=5)
        b.add_camera(
            '/ego/camera/1', indexed_frames(15), t0=T0 + i * 15 * FRAME_DT + 1000, keyint=5
        )
        b.add_frame_info(CAM, n=15, t0=T0 + i * 15 * FRAME_DT)
        paths.append(b.write(chunk_size=400))
    return paths


def sessions(builder, shards, **kwargs):
    provider = LocalProvider(shards)
    for path in reversed(shards):
        builder.index_remote_shard(ShardRef(path.name, path.stat().st_size), provider=provider)
    catalog = builder.build()
    return Session(shards, **kwargs), OnDemandSession(catalog, provider, **kwargs), provider


def test_from_provider_accepts_empty_inventory():
    provider = LocalProvider()
    catalog = ShardCatalogBuilder.from_provider(provider)
    assert catalog == ShardCatalog(version=1, shards=())
    assert provider.list_calls == 1
    assert provider.ranges == provider.events == []
    with pytest.raises(ValueError, match='no MCAP shards'):
        OnDemandSession(catalog, provider)


def test_from_provider_indexes_and_orders_all_shards(builder, shards):
    provider = LocalProvider(reversed(shards))
    catalog = ShardCatalogBuilder.from_provider(provider)
    for path in shards:
        builder.index_local_shard(path.name, path)
    assert catalog == builder.build()
    assert [entry.key for entry in catalog.shards] == [path.name for path in shards]
    assert {key for key, _offset, _size in provider.ranges} == {path.name for path in shards}
    assert provider.events == []
    session = OnDemandSession(catalog, provider)
    assert session.topics() == Session(shards).topics()
    assert session.metadata == Session(shards).metadata
    assert provider.list_calls == 1
    assert not provider.pinned


def test_from_provider_reuses_single_shard_fallback(rec, tmp_path, monkeypatch):
    healthy = rec('healthy.mcap').add_camera(CAM, indexed_frames(3)).write()
    unindexed = unindexed_mcap(tmp_path / 'unindexed.mcap')
    provider = LocalProvider([healthy, unindexed])
    calls = []
    index_remote_shard = ShardCatalogBuilder.index_remote_shard

    def record_index(self, shard, *, provider):
        calls.append(shard)
        return index_remote_shard(self, shard, provider=provider)

    monkeypatch.setattr(ShardCatalogBuilder, 'index_remote_shard', record_index)
    catalog = ShardCatalogBuilder.from_provider(provider)
    assert [ref.key for ref in calls] == [healthy.name, unindexed.name]
    entries = {entry.key: entry for entry in catalog.shards}
    assert entries[healthy.name].index_source == IndexSource.MCAP_SUMMARY
    assert entries[unindexed.name].index_source == IndexSource.LINEAR_SCAN
    assert not entries[unindexed.name].chunk_indexed
    assert provider.list_calls == 1
    assert provider.events == [('acquire', unindexed.name), ('release', unindexed.name)]
    assert not provider.pinned


def test_from_provider_propagates_listing_failure():
    class FailingProvider(LocalProvider):
        def list_shards(self):
            raise OSError('listing failed')

    provider = FailingProvider()
    with pytest.raises(OSError, match='listing failed'):
        ShardCatalogBuilder.from_provider(provider)
    assert provider.ranges == provider.events == []


def test_from_provider_handles_5000_shards(builder, rec):
    path = rec().add_camera(CAM, indexed_frames(1)).write()
    builder.index_local_shard(path.name, path)
    (template,) = builder.build().shards
    refs = tuple(ShardRef(f'{i:04}.mcap', template.size) for i in range(5000))
    calls = []

    class ListingProvider(LocalProvider):
        def list_shards(self):
            self.list_calls += 1
            return refs

    class InventoryBuilder(ShardCatalogBuilder):
        def index_remote_shard(self, shard, *, provider):
            calls.append(shard)
            self._entries.append(replace(template, key=shard.key, size=shard.size))

    provider = ListingProvider()
    catalog = InventoryBuilder.from_provider(provider)
    assert len(catalog.shards) == 5000
    assert tuple(calls) == refs
    assert tuple(entry.ref for entry in catalog.shards) == refs
    assert provider.list_calls == 1
    assert provider.ranges == provider.events == []


def test_catalog_roundtrip_and_inventory(builder, shards, tmp_path):
    eager, lazy, provider = sessions(builder, shards)
    catalog = ShardCatalog.from_json(json.loads(json.dumps(lazy.catalog.to_json())))
    assert catalog == lazy.catalog
    assert set(catalog.to_json()) == {'version', 'shards'}
    assert isinstance(catalog.shards[0].index_source, IndexSource)
    assert isinstance(catalog.shards[0].topic_info[0], TopicInfo)
    topic_row = catalog.to_json()['shards'][0]['topic_info'][0]
    assert topic_row['messages'] == catalog.shards[0].topic_info[0].message_count
    assert [s.key for s in catalog.shards] == [p.name for p in shards]
    assert catalog.shards[0].ref == ShardRef(shards[0].name, shards[0].stat().st_size)
    assert lazy.topics() == eager.topics()
    actual, expected = lazy.stream_summaries()[0], eager.stream_summaries()[0]
    assert actual.origin == expected.origin == 0
    assert [
        replace(f, path=e.path) for f, e in zip(actual.files, expected.files, strict=True)
    ] == list(expected.files)
    assert provider.events == []
    assert lazy.metadata == eager.metadata
    assert provider.peak == 1 and not provider.pinned
    assert lazy.calibration.cams == eager.calibration.cams == {}
    assert len(provider.events) == 2
    path = tmp_path / 'catalog.json'
    path.write_text(json.dumps(catalog.to_json()))
    assert OnDemandSession.open(path, provider=provider, sidecars=[]).topics() == eager.topics()


@pytest.mark.parametrize('where', ['catalog', 'shard', 'topic', 'rotation'])
def test_catalog_rejects_storage_fields(builder, shards, where):
    builder.index_local_shard(shards[0].name, shards[0])
    data = builder.build().to_json()
    row = data if where == 'catalog' else data['shards'][0]
    if where == 'topic':
        row = row['topic_info'][0]
    if where == 'rotation':
        row['rotation'] = {'recording_id': 'r', 'part_index': 0, 'video_continuation': False}
        row = row['rotation']
    row['etag'] = 'not-public'
    with pytest.raises(ValueError, match='unknown'):
        ShardCatalog.from_json(data)


@pytest.mark.parametrize('version', [0, 2, True, '1'])
def test_catalog_version_checked(builder, version):
    data = builder.build().to_json()
    data['version'] = version
    with pytest.raises(ValueError, match='version'):
        ShardCatalog.from_json(data)


def test_builder_registers_shards_and_freezes_after_build(builder, shards):
    assert builder.index_local_shard(shards[0].name, shards[0]) is None
    provider = LocalProvider([shards[1]])
    assert (
        builder.index_remote_shard(
            ShardRef(shards[1].name, shards[1].stat().st_size),
            provider=provider,
        )
        is None
    )
    catalog = builder.build()
    assert [entry.key for entry in catalog.shards] == [p.name for p in shards[:2]]
    assert builder.build() == catalog
    with pytest.raises(ValueError, match='after build'):
        builder.index_local_shard(shards[2].name, shards[2])
    with pytest.raises(ValueError, match='after build'):
        builder.index_remote_shard(
            ShardRef(shards[2].name, shards[2].stat().st_size),
            provider=provider,
        )
    assert builder.build() == catalog
    assert provider.events == []


@pytest.mark.parametrize('size', [-1, True, 1.5])
def test_invalid_remote_shard_size_is_fatal(builder, size):
    provider = LocalProvider()
    with pytest.raises(ValueError, match='ShardRef.size'):
        builder.index_remote_shard(ShardRef('part.mcap', size), provider=provider)
    assert provider.ranges == provider.events == []
    assert builder.build().shards == ()


def test_fallback_size_mismatch_releases_handle(builder, tmp_path):
    path = unindexed_mcap(tmp_path / 'part.mcap')
    data = path.read_bytes()

    class WrongSizeProvider(LocalProvider):
        @contextmanager
        def acquire(self, shard):
            self.pinned = True
            try:
                yield tmp_path / 'wrong.mcap'
            finally:
                self.pinned = False

    (tmp_path / 'wrong.mcap').write_bytes(b'wrong')
    provider = WrongSizeProvider(remote={path.name: data})
    with pytest.raises(ValueError, match='acquired file size'):
        builder.index_remote_shard(
            ShardRef(path.name, len(data)),
            provider=provider,
        )
    assert not provider.pinned
    assert builder.build().shards == ()


def test_fallback_parse_failure_releases_handle(builder, tmp_path):
    path = unindexed_mcap(tmp_path / 'part.mcap')
    data = path.read_bytes()
    path.write_bytes(b'x' * len(data))
    provider = LocalProvider([path], remote={path.name: data})
    with pytest.raises(InvalidMagic):
        builder.index_remote_shard(
            ShardRef(path.name, len(data)),
            provider=provider,
        )
    assert not provider.pinned
    assert provider.events == [('acquire', path.name), ('release', path.name)]
    assert builder.build().shards == ()


def test_shard_adapter_seek_and_close():
    shard = ShardRef('part.mcap', 8)
    provider = LocalProvider(remote={shard.key: b'abcdefgh'})
    with _ShardReaderIO(provider, shard) as file:
        assert file.read(2) == b'ab'
        assert file.seek(-1, io.SEEK_CUR) == 1
        buf = bytearray(2)
        assert file.readinto(buf) == 2 and buf == b'bc'
        assert file.seek(-2, io.SEEK_END) == 6
        assert file.read() == b'gh'
        file.seek(20)
        assert file.read() == b''
    with pytest.raises(ValueError, match='closed'):
        file.tell()


def test_shared_provider_keeps_shard_cursors_independent():
    provider = LocalProvider(remote={'first': b'abcdefgh', 'second': b'12345678'})
    first_ref, second_ref = ShardRef('first', 8), ShardRef('second', 8)
    with (
        _ShardReaderIO(provider, first_ref) as first,
        _ShardReaderIO(provider, second_ref) as second,
    ):
        assert first.read(2) == b'ab'
        assert second.read(3) == b'123'
        assert first.tell() == 2 and second.tell() == 3
        assert first.read(2) == b'cd'
        assert second.read(2) == b'45'
        first.seek(8)
        calls = len(provider.ranges)
        assert first.read(1) == b'' and len(provider.ranges) == calls
    assert provider.ranges == [('first', 0, 2), ('second', 0, 3), ('first', 2, 2), ('second', 3, 2)]
    assert provider.events == []


def test_reader_adapters_are_not_public_api():
    from visio_schema import reader
    from visio_schema.reader import sharding

    for name in ('BlobReader', 'BlobReaderIO'):
        assert not hasattr(reader, name)
        assert not hasattr(sharding, name)
        assert name not in reader.__all__
    assert '_ShardReaderIO' not in reader.__all__


def test_range_summary_uses_bounded_reads(builder, rec):
    path = rec().add_camera(CAM, indexed_frames(20)).write(chunk_size=200)
    data = path.read_bytes()
    provider = LocalProvider(remote={'remote.mcap': data})
    builder.index_remote_shard(ShardRef('remote.mcap', len(data)), provider=provider)
    (entry,) = builder.build().shards
    assert provider.events == []
    assert entry.index_source == 'range_summary'
    assert entry.messages == 20 and entry.chunk_indexed and not entry.truncated
    assert entry.start_ns == T0 and entry.end_ns == T0 + 19 * FRAME_DT
    assert entry.topic_info[0].schema_name == 'foxglove.CompressedVideo'
    cut = _summary_start(path)
    assert all(offset < 8 or offset >= cut for _key, offset, _size in provider.ranges)
    assert sum(size for _key, _offset, size in provider.ranges) < len(data) // 2
    assert len(provider.ranges) < 20
    assert {key for key, _offset, _size in provider.ranges} == {'remote.mcap'}


def test_filelike_index_does_not_close_caller_stream(builder, shards):
    file = io.BytesIO(shards[0].read_bytes())
    idx = _FileIndex(file, label='remote-part', require_index=True)
    assert not file.closed and idx.path == 'remote-part'
    assert idx.topics() == _FileIndex(shards[0]).topics()
    with io.FileIO(shards[0], 'r') as raw:
        assert _FileIndex(raw, label='raw-part').topics() == idx.topics()
        assert not raw.closed
    with pytest.raises(SummaryUnavailableError, match='diagnostic-label'):
        _FileIndex(io.BytesIO(shards[0].read_bytes()[:-30]), label='diagnostic-label')


def test_missing_summary_acquires_local_fallback(builder, tmp_path, caplog):
    path = unindexed_mcap(tmp_path / 'no-summary.mcap')
    provider = LocalProvider([path])
    builder.index_remote_shard(
        ShardRef(path.name, path.stat().st_size),
        provider=provider,
    )
    (entry,) = builder.build().shards
    assert entry.index_source == 'download_scan'
    assert not entry.chunk_indexed and not entry.truncated
    assert entry.metadata_names is None and entry.messages > 0
    assert provider.events == [('acquire', path.name), ('release', path.name)]
    assert not provider.pinned
    assert path.name in caplog.text and 'download_scan' in caplog.text


def test_unreadable_summary_and_truncated_prefix(builder, rec):
    path = rec().add_camera(CAM, indexed_frames(10)).write(chunk_size=200)
    _chop_tail(path)
    provider = LocalProvider([path])
    builder.index_remote_shard(
        ShardRef(path.name, path.stat().st_size),
        provider=provider,
    )
    catalog = builder.build()
    (entry,) = catalog.shards
    assert entry.truncated and not entry.chunk_indexed
    assert entry.index_source == 'download_scan' and entry.messages == 10
    assert not provider.pinned
    lazy = OnDemandSession(catalog, provider)
    assert len(list(lazy.keyframe_stream(CAM))) == 10
    with pytest.raises(ValueError, match='chunk indexes'):
        lazy.require_chunk_indexes()
    with pytest.raises(SummaryUnavailableError):
        OnDemandSession(lazy.catalog, provider, require_index=True)
    assert not provider.pinned


def test_invalid_magic_and_network_error_do_not_trigger_fallback(builder):
    provider = LocalProvider(remote={'not.mcap': b'not mcap' * 10})
    with pytest.raises(InvalidMagic):
        builder.index_remote_shard(ShardRef('not.mcap', 80), provider=provider)
    assert provider.events == []

    class FailingProvider(LocalProvider):
        def read_at(self, shard, offset, size):
            if offset > 8:
                raise PermissionError('denied')
            return super().read_at(shard, offset, size)

    failing = FailingProvider(remote={'network.mcap': b'\x89MCAP0\r\n' + b'x' * 100})
    with pytest.raises(PermissionError, match='denied'):
        builder.index_remote_shard(ShardRef('network.mcap', 108), provider=failing)
    assert failing.events == []
    assert builder.build().shards == ()


def test_corrupt_summary_acquires_local_fallback(builder, rec):
    path = rec().add_camera(CAM, indexed_frames(4)).write()
    data = bytearray(path.read_bytes())
    start = _summary_start(path)
    data[start + 1 : start + 9] = (2**63).to_bytes(8, 'little')
    path.write_bytes(data)
    provider = LocalProvider([path])
    builder.index_remote_shard(
        ShardRef(path.name, path.stat().st_size),
        provider=provider,
    )
    (entry,) = builder.build().shards
    assert not provider.pinned
    assert provider.events == [('acquire', path.name), ('release', path.name)]
    assert entry.index_source == 'download_scan'
    assert entry.truncated and not entry.chunk_indexed and entry.messages == 4


def test_short_remote_read_is_an_io_error_not_summary_fallback(builder, shards):
    class ShortProvider(LocalProvider):
        def read_at(self, shard, offset, size):
            return super().read_at(shard, offset, size)[:-1]

    provider = ShortProvider(remote={'short.mcap': shards[0].read_bytes()})
    with pytest.raises(OSError, match='short read'):
        builder.index_remote_shard(
            ShardRef('short.mcap', shards[0].stat().st_size),
            provider=provider,
        )
    assert provider.events == []
    assert builder.build().shards == ()


def test_no_chunk_index_is_not_fabricated(builder, rec):
    b = rec().add_camera(CAM, indexed_frames(2))
    channel = make_channel(CAM, 'foxglove.CompressedVideo', stream_id=0)
    with b.path.open('wb') as file:
        writer = Writer(file, index_types=IndexType.MESSAGE)
        writer.start()
        sid = writer.register_schema(
            name=channel.schema_name, encoding='protobuf', data=channel.schema
        )
        cid = writer.register_channel(topic=CAM, message_encoding='protobuf', schema_id=sid)
        for _, _, t, data in b._rows:
            writer.add_message(channel_id=cid, log_time=t, publish_time=t, data=data)
        writer.finish()
    builder.index_remote_shard(
        ShardRef(b.path.name, b.path.stat().st_size),
        provider=LocalProvider([b.path]),
    )
    catalog = builder.build()
    (entry,) = catalog.shards
    assert entry.index_source == 'range_summary' and not entry.chunk_indexed
    lazy = OnDemandSession(catalog, LocalProvider([b.path]), require_index=True)
    with pytest.raises(ValueError, match='chunk indexes'):
        lazy.keyframe_records([CAM], start_ns=T0, end_ns=T0 + FRAME_DT)


@pytest.mark.parametrize('every_n', [1, 2, 4])
@pytest.mark.parametrize('window', [False, True])
def test_three_shard_decoded_parity_and_phase(builder, shards, every_n, window):
    eager, lazy, provider = sessions(builder, shards)
    kwargs = {'every_n': every_n, 'gray': True}
    if window:
        kwargs.update(start_ns=T0 + 6 * FRAME_DT, end_ns=T0 + 36 * FRAME_DT)
    expected, actual = (
        list(eager.keyframe_stream(CAM, **kwargs)),
        list(lazy.keyframe_stream(CAM, **kwargs)),
    )
    assert [f.t_ns for f in actual] == [f.t_ns for f in expected]
    for a, b in zip(actual, expected, strict=True):
        assert a.topic == b.topic and a.frame_id == b.frame_id and a.exposure == b.exposure
        np.testing.assert_array_equal(a.image, b.image)
    assert provider.peak == 1 and not provider.pinned
    assert lazy.keyframe_cadence(CAM) == eager.keyframe_cadence(CAM)


def test_keyframe_stream_close_releases_current_part(builder, shards):
    _, lazy, provider = sessions(builder, shards)
    frames = lazy.keyframe_stream(CAM)
    next(frames)
    assert provider.pinned == {shards[0].name}
    frames.close()
    assert not provider.pinned
    assert provider.events == [('acquire', shards[0].name), ('release', shards[0].name)]


def test_sparse_cross_shard_parity_and_release(builder, shards):
    eager, lazy, provider = sessions(builder, shards, require_index=True)
    kwargs = {'start_ns': T0 + 10 * FRAME_DT, 'end_ns': T0 + 22 * FRAME_DT}
    topics = [CAM, '/ego/camera/1']
    actual, expected = (
        list(lazy.keyframe_records(topics, **kwargs)),
        list(eager.keyframe_records(topics, **kwargs)),
    )
    assert [(r.topic, r.t_ns, r.data) for r in actual] == [
        (r.topic, r.t_ns, r.data) for r in expected
    ]
    assert provider.peak == 2 and not provider.pinned
    assert lazy.sparse_read_stats == eager.sparse_read_stats
    rows = lazy.keyframe_records(topics, **kwargs)
    next(rows)
    assert provider.pinned == {p.name for p in shards[:2]}
    rows.close()
    assert not provider.pinned
    assert lazy.sparse_read_stats['files_read'] == 4


def test_acquire_failure_releases_previous_handles(builder, shards):
    _, lazy, provider = sessions(builder, shards)
    del provider.paths[shards[1].name]
    with pytest.raises(KeyError):
        list(lazy.keyframe_records([CAM], start_ns=T0, end_ns=T0 + 45 * FRAME_DT))
    assert not provider.pinned


def test_part_session_is_context_managed_on_both_sessions(builder, shards):
    eager, lazy, provider = sessions(builder, shards)
    part = lazy.stream_summaries()[0].files[1]
    with lazy.part_session(part) as other:
        assert provider.pinned == {shards[1].name}
        other.require_chunk_indexes()
        assert other.topics() == Session(shards[1]).topics()
    assert not provider.pinned
    with eager.part_session(eager.stream_summaries()[0].files[1]) as other:
        assert other.metadata == Session(shards[1]).metadata


def test_part_session_reads_a_truncated_part_without_index(builder, rec):
    """require_index=False opens a truncated part by linear scan, on both transports."""
    path = rec().add_camera(CAM, indexed_frames(10)).write(chunk_size=200)
    _chop_tail(path)
    provider = LocalProvider([path])
    builder.index_remote_shard(
        ShardRef(path.name, path.stat().st_size), provider=provider
    )
    lazy = OnDemandSession(builder.build(), provider)
    part = lazy.stream_summaries()[0].files[0]
    with pytest.raises(ValueError, match='truncated'):
        with lazy.part_session(part):
            pass
    with lazy.part_session(part, require_index=False) as child:
        assert len(list(child.keyframe_stream(CAM))) == 10
    assert not provider.pinned
    eager = Session([path])
    with eager.part_session(
        eager.stream_summaries()[0].files[0], require_index=False
    ) as child:
        assert len(list(child.keyframe_stream(CAM))) == 10


def test_rotation_metadata_range_reads_are_bounded(builder, rec):
    recording = rec().add_camera(CAM, indexed_frames(20), keyint=5)
    path = write_rows(recording.path, [(*r, i) for i, r in enumerate(recording._rows)], 0)
    provider = LocalProvider([path])
    builder.index_remote_shard(ShardRef(path.name, path.stat().st_size), provider=provider)
    (entry,) = builder.build().shards
    assert entry.rotation.recording_id == 'test-recording'
    assert entry.rotation.part_index == 0
    assert provider.events == []
    assert all(size <= io.DEFAULT_BUFFER_SIZE for _key, _offset, size in provider.ranges)
    assert len(provider.ranges) < 20


def test_remote_metadata_without_summary_never_scans(builder, rec, monkeypatch):
    from visio_schema.reader import sharding

    recording = rec().add_camera(CAM, indexed_frames(3))
    path = write_rows(recording.path, [(*r, i) for i, r in enumerate(recording._rows)], 0)
    provider = LocalProvider([path])
    make_reader = sharding.make_reader
    calls = []

    class SummaryDisappeared:
        def get_summary(self):
            return None

        def iter_metadata(self):
            pytest.fail('remote metadata lookup attempted a summary-less linear scan')

    def metadata_reader(file):
        calls.append(file)
        return SummaryDisappeared() if len(calls) == 1 else make_reader(file)

    monkeypatch.setattr(sharding, 'make_reader', metadata_reader)
    builder.index_remote_shard(
        ShardRef(path.name, path.stat().st_size),
        provider=provider,
    )
    assert builder.build().shards[0].rotation.part_index == 0
    assert provider.events == [('acquire', path.name), ('release', path.name)]
    assert not provider.pinned


@pytest.mark.parametrize('conflict', [False, True])
def test_sparse_overlap_and_out_of_order_seam_parity(builder, rec, conflict):
    first = rec('first.mcap').add_camera(CAM, indexed_frames(20))
    second = rec('second.mcap').add_camera(CAM, indexed_frames(5), t0=T0 + 20 * FRAME_DT)
    second._rows = list(first._rows[-5:]) + second._rows
    if conflict:
        topic, schema, stamp, payload = second._rows[0]
        second._rows[0] = topic, schema, stamp, payload + b'\x98\x06\x01'
    second._rows[0], second._rows[1] = second._rows[1], second._rows[0]
    eager, lazy, provider = sessions(builder, [first.write(), second.write(sort=False)])
    kwargs = dict(start_ns=T0 + 14 * FRAME_DT, end_ns=T0 + 23 * FRAME_DT)
    if conflict:
        for session in (eager, lazy):
            with pytest.raises(ValueError, match='conflicting keyframes'):
                list(session.keyframe_records([CAM], **kwargs))
    else:
        expected = list(eager.keyframe_records([CAM], **kwargs))
        actual = list(lazy.keyframe_records([CAM], **kwargs))
        assert [(r.t_ns, r.data) for r in actual] == [(r.t_ns, r.data) for r in expected]
        assert [r.t_ns for r in actual] == [T0 + i * FRAME_DT for i in range(14, 23)]
    assert not provider.pinned


def test_rotation_order_matches_eager_despite_backlog(builder, rec):
    a = rec('first.mcap').add_camera(CAM, indexed_frames(15), t0=T0 + 100 * FRAME_DT, keyint=5)
    b = rec('second.mcap').add_camera(CAM, indexed_frames(15), t0=T0, keyint=5)
    paths = [
        write_rows(part.path, [(*r, i) for i, r in enumerate(part._rows)], n)
        for n, part in enumerate((a, b))
    ]
    eager, lazy, provider = sessions(builder, paths)
    assert [e.key for e in lazy.catalog.shards] == [p.name for p in paths]
    assert [f.t_ns for f in lazy.keyframe_stream(CAM, every_n=2)] == [
        f.t_ns for f in eager.keyframe_stream(CAM, every_n=2)
    ]
    assert lazy.catalog.shards[1].rotation.part_index == 1
    assert not provider.pinned


@pytest.mark.parametrize('empty_part_first', [True, False])
def test_keyframe_free_part_does_not_fail_a_healthy_session(builder, rec, empty_part_first):
    empty_start = T0 if empty_part_first else T0 + 6 * FRAME_DT
    healthy_start = T0 + 5 * FRAME_DT if empty_part_first else T0
    first = rec('first.mcap').add_camera(
        CAM,
        indexed_frames(5),
        keyint=5,
        drop=(0,),
        t0=empty_start,
    )
    last = rec('last.mcap').add_camera(CAM, indexed_frames(6), keyint=5, t0=healthy_start)
    eager, lazy, provider = sessions(builder, [first.write(), last.write()])
    assert [f.t_ns for f in lazy.keyframe_stream(CAM, every_n=2)] == [
        f.t_ns for f in eager.keyframe_stream(CAM, every_n=2)
    ]
    assert not provider.pinned
    new_builder = ShardCatalogBuilder()
    _, empty, provider = sessions(new_builder, [first.path])
    for session in (Session(first.path), empty):
        with pytest.raises(ValueError, match='no keyframe'):
            list(session.keyframe_stream(CAM))
    assert not provider.pinned


def test_video_failure_releases_the_shard(builder, rec):
    path = rec().add_camera(CAM, indexed_frames(3), fmt='av1').write()
    _, lazy, provider = sessions(builder, [path])
    with pytest.raises(ValueError, match='cannot locate keyframes'):
        list(lazy.keyframe_stream(CAM))
    assert not provider.pinned
    with pytest.raises(ValueError, match='unsupported sparse video codec'):
        list(lazy.keyframe_records([CAM], start_ns=T0, end_ns=T0 + 4 * FRAME_DT))
    assert not provider.pinned


def test_calibration_from_first_healthy_part(builder, stereo_calib_rec):
    paths = [stereo_calib_rec(n_frames=3, name=f'{i}.mcap')[0] for i in range(3)]
    eager, lazy, provider = sessions(builder, paths)
    assert lazy.metadata == eager.metadata
    assert sorted(lazy.calibration.cams) == sorted(eager.calibration.cams)
    for topic, cam in lazy.calibration.cams.items():
        expected = eager.calibration.cams[topic]
        np.testing.assert_array_equal(cam.K, expected.K)
        np.testing.assert_array_equal(cam.D, expected.D)
    np.testing.assert_array_equal(lazy.calibration.stereo_R, eager.calibration.stereo_R)
    np.testing.assert_array_equal(lazy.calibration.stereo_T, eager.calibration.stereo_T)
    for part in lazy.stream_summaries()[0].files:
        with lazy.part_session(part) as session:
            session.require_chunk_indexes()
            assert session.device == lazy.device
    assert not provider.pinned


@pytest.mark.parametrize('kwargs', [{'topic_mode': 'preserve'}, {'device': 'GILABS-other'}])
def test_preserved_topics_and_device_filter_parity(builder, shards, kwargs):
    eager, lazy, provider = sessions(builder, shards, **kwargs)
    assert lazy.device == eager.device and lazy.topics() == eager.topics()
    part = lazy.stream_summaries()[0].files[0]
    with lazy.part_session(part) as local:
        assert local.device == lazy.device
        assert [t.topic for t in local.topics()] == [t.topic for t in lazy.topics()]
    assert not provider.pinned


def test_part_session_keeps_ambiguous_parent_topics_unmodified(builder, rec):
    paths = [
        rec(f'{i}.mcap', device=f'GILABS-{i}')
        .add_camera(CAM, indexed_frames(2), t0=T0 + i * 3 * FRAME_DT)
        .write()
        for i in range(2)
    ]
    eager, lazy, provider = sessions(builder, paths)
    assert eager.device is lazy.device is None
    for parent in (eager, lazy):
        for i, part in enumerate(parent.stream_summaries()[0].files):
            with parent.part_session(part) as child:
                assert child.device is None
                assert [t.topic for t in child.topics()] == [f'/GILABS-{i}{CAM}']
    assert not provider.pinned


def test_explicit_unsupported_and_invalid_queries(builder, shards):
    eager, lazy, provider = sessions(builder, shards)
    with pytest.raises(UnsupportedOperationError, match='sidecars'):
        OnDemandSession(lazy.catalog, provider, sidecars=['anything'])
    with pytest.raises(UnsupportedOperationError, match='stream'):
        lazy.stream()
    for session in (eager, lazy):
        with pytest.raises(ValueError):
            session.keyframe_stream('/missing')
        with pytest.raises(ValueError):
            session.keyframe_stream(CAM, every_n=0)
        with pytest.raises(ValueError):
            session.keyframe_records([CAM], start_ns=5, end_ns=5)
    assert provider.events == []


@pytest.mark.parametrize('local', [False, True])
@pytest.mark.parametrize('damage', ['empty', 'magic'])
def test_best_effort_catalog_retains_corrupt_inventory(rec, tmp_path, local, damage):
    healthy = rec('healthy.mcap').add_camera(CAM, indexed_frames(3)).write()
    broken = tmp_path / 'broken.mcap'
    broken.write_bytes(b'' if damage == 'empty' else b'not MCAP' * 10)
    provider = LocalProvider([healthy, broken])
    events = []
    builder = ShardCatalogBuilder(best_effort=True, on_event=events.append)
    for path in (broken, healthy):
        if local:
            builder.index_local_shard(path.name, path)
        else:
            builder.index_remote_shard(ShardRef(path.name, path.stat().st_size), provider=provider)
    catalog = builder.build()
    assert len(catalog.shards) == 2
    bad = next(e for e in catalog.shards if e.key == broken.name)
    assert bad.status == 'corrupt' and bad.size == broken.stat().st_size
    assert bad.start_ns is bad.end_ns is None
    assert events[0].code == CorruptEvent.MCAP_SHARD_SKIPPED
    assert events[0].part == broken.name
    assert provider.events == []
    if damage == 'empty':
        assert all(key != broken.name for key, *_ in provider.ranges)
    assert ShardCatalog.from_json(catalog.to_json()) == catalog
    lazy = OnDemandSession(catalog, provider, best_effort=True)
    assert len(list(lazy.keyframe_stream(CAM))) == 3
    assert not provider.pinned
    assert all(key != broken.name for _, key in provider.events)
    part = next(p for p in lazy.stream_summaries()[0].files if p.path == broken.name)
    assert part.status == 'corrupt'
    assert part.start_ns is part.end_ns is part.index_source is None
    assert part.key == events[0].part
    with pytest.raises(RecordingReadError, match='corrupt'):
        with lazy.part_session(part):
            pytest.fail('corrupt shard was opened')
    with pytest.raises(RecordingReadError, match='corrupt'):
        lazy.keyframe_records([CAM], start_ns=T0, end_ns=T0 + 20 * FRAME_DT)


def test_catalog_status_is_optional_but_strictly_validated(builder, shards):
    builder.index_local_shard(shards[0].name, shards[0])
    catalog = builder.build()
    data = catalog.to_json()
    del data['shards'][0]['status']
    assert ShardCatalog.from_json(data) == catalog
    for invalid in (None, True, [], 'truncated', 'CORRUPT'):
        data['shards'][0]['status'] = invalid
        with pytest.raises(ValueError, match='status'):
            ShardCatalog.from_json(data)


def test_all_corrupt_catalog_is_not_a_healthy_empty_session(tmp_path):
    empty = tmp_path / 'empty.mcap'
    empty.touch()
    provider = LocalProvider([empty])
    catalog = ShardCatalogBuilder.from_provider(provider, best_effort=True)
    with pytest.raises(RecordingReadError, match='no readable'):
        OnDemandSession(catalog, provider, best_effort=True)
    with pytest.raises(RecordingCorruption):
        OnDemandSession(catalog, provider)
    assert provider.events == provider.ranges == []


@pytest.mark.parametrize('local', [False, True])
def test_best_effort_require_index_never_acquires_or_scans(rec, tmp_path, local):
    good = rec('good.mcap').add_camera(CAM, indexed_frames(2)).write()
    unindexed = unindexed_mcap(tmp_path / 'unindexed.mcap')
    provider = LocalProvider([good, unindexed])
    events = []
    builder = ShardCatalogBuilder(best_effort=True, require_index=True, on_event=events.append)
    for path in (unindexed, good):
        if local:
            builder.index_local_shard(path.name, path)
        else:
            builder.index_remote_shard(ShardRef(path.name, path.stat().st_size), provider=provider)
    catalog = builder.build()
    assert next(e for e in catalog.shards if e.key == unindexed.name).status == 'corrupt'
    assert len(events) == 1 and events[0].code == CorruptEvent.MCAP_SHARD_SKIPPED
    assert provider.events == []
    lazy = OnDemandSession(catalog, provider, best_effort=True, require_index=True)
    assert len(list(lazy.keyframe_stream(CAM))) == 2
    assert not provider.pinned
    assert all(key != unindexed.name for _, key in provider.events)


@pytest.mark.parametrize('error', [OSError('network'), MemoryError('memory'),
                                   ImportError('backend'), ValueError('programming')])
def test_best_effort_builder_does_not_swallow_non_data_errors(rec, error):
    path = rec().add_camera(CAM, indexed_frames(1)).write()

    class FailingProvider(LocalProvider):
        def read_at(self, shard, offset, size):
            raise error

    provider = FailingProvider([path])
    events = []
    with pytest.raises(type(error)) as caught:
        ShardCatalogBuilder.from_provider(provider, best_effort=True, on_event=events.append)
    assert caught.value is error
    assert events == provider.events == []


def test_best_effort_callback_data_error_is_not_swallowed(rec, tmp_path):
    empty = tmp_path / 'empty.mcap'
    empty.touch()
    error = RecordingCorruption('callback failure')

    def fail(event):
        raise error

    with pytest.raises(RecordingCorruption) as caught:
        ShardCatalogBuilder.from_provider(LocalProvider([empty]), best_effort=True, on_event=fail)
    assert caught.value is error


@pytest.mark.parametrize('bad_index', [0, 1, 2])
def test_ondemand_abort_rolls_back_phase_and_keeps_logical_boundaries(
    builder, shards, monkeypatch, bad_index,
):
    _, strict, provider = sessions(builder, shards)
    events = []
    lazy = OnDemandSession(strict.catalog, provider, best_effort=True, on_event=events.append)
    original = Session._keyframe_frames
    broken = shards[bad_index]
    yielded = []

    def fail_after_first(session, *args, **kwargs):
        rows = original(session, *args, **kwargs)
        try:
            for row in rows:
                yield row
                if any(part.path == str(broken)
                       for s in session.stream_summaries() for part in s.files):
                    raise RecordingCorruption('injected structural failure')
        finally:
            rows.close()

    monkeypatch.setattr(Session, '_keyframe_frames', fail_after_first)
    for row in lazy.keyframe_stream(CAM, every_n=2, attach_exposure=False):
        yielded.append((events[-1].source if isinstance(events[-1], ShardBoundary) else None, row))
    committed = [row for key, row in yielded if key != broken.name]
    expected = list(Session([p for p in shards if p != broken]).keyframe_stream(
        CAM, every_n=2, attach_exposure=False,
    ))
    assert [f.t_ns for f in committed] == [f.t_ns for f in expected]
    boundaries = [e for e in events if isinstance(e, ShardBoundary)]
    assert boundaries == [e for i, path in enumerate(shards) for e in (
        ShardBoundary(path.name, 'start'),
        ShardBoundary(path.name, 'abort' if i == bad_index else 'complete'),
    )]
    skipped = [e for e in events if isinstance(e, CorruptEvent)]
    assert len(skipped) == 1 and skipped[0].part == broken.name
    assert skipped[0].code == CorruptEvent.MCAP_SHARD_SKIPPED
    assert not provider.pinned and provider.peak == 1
    part = next(p for p in lazy.stream_summaries()[0].files if p.path == broken.name)
    assert part.status == 'corrupt' and part.index_source == IndexSource.MCAP_SUMMARY
    original_entry = next(e for e in strict.catalog.shards if e.key == broken.name)
    assert (part.start_ns, part.end_ns) == (original_entry.start_ns, original_entry.end_ns)
    assert part.key == skipped[0].part
    before = list(provider.events)
    list(lazy.keyframe_stream(CAM, attach_exposure=False))
    assert all(key != broken.name for _, key in provider.events[len(before):])


def test_ondemand_early_close_has_no_corrupt_abort(builder, shards):
    _, strict, provider = sessions(builder, shards)
    events = []
    lazy = OnDemandSession(strict.catalog, provider, best_effort=True, on_event=events.append)
    rows = lazy.keyframe_stream(CAM, attach_exposure=False)
    next(rows)
    rows.close()
    assert events == [ShardBoundary(shards[0].name, 'start')]
    assert not provider.pinned


@pytest.mark.parametrize('error', [OSError('network'), MemoryError('memory'),
                                   ImportError('backend'), ValueError('programming'),
                                   RecordingCorruption('callback')])
def test_ondemand_callback_errors_release_pins_without_abort(builder, shards, error):
    _, strict, provider = sessions(builder, shards)
    events = []

    def on_event(event):
        events.append(event)
        if isinstance(event, ShardBoundary) and event.phase == 'complete':
            raise error

    lazy = OnDemandSession(strict.catalog, provider, best_effort=True, on_event=on_event)
    with pytest.raises(type(error)) as caught:
        list(lazy.keyframe_stream(CAM, attach_exposure=False))
    assert caught.value is error
    assert events == [ShardBoundary(shards[0].name, 'start'),
                      ShardBoundary(shards[0].name, 'complete')]
    assert not provider.pinned


def test_ondemand_child_events_use_logical_key_and_callback_identity(builder, shards, monkeypatch):
    _, strict, provider = sessions(builder, shards)
    events = []
    original = Session._keyframe_frames

    def observe(session, *args, **kwargs):
        source = session.stream_summaries()[0].files[0].path
        session._recovery.for_shard(source).event(CorruptEvent.VIDEO_AU_CODEC_DROPPED)
        yield from original(session, *args, **kwargs)

    monkeypatch.setattr(Session, '_keyframe_frames', observe)
    lazy = OnDemandSession(strict.catalog, provider, best_effort=True, on_event=events.append)
    list(lazy.keyframe_stream(CAM, attach_exposure=False))
    corrupt = [e for e in events if isinstance(e, CorruptEvent)]
    assert [e.part for e in corrupt] == [p.name for p in shards]
    assert all('/' not in e.part for e in corrupt)
    error = RecordingCorruption('callback data exception')

    def fail(event):
        if isinstance(event, CorruptEvent):
            raise error

    lazy = OnDemandSession(strict.catalog, provider, best_effort=True, on_event=fail)
    with pytest.raises(RecordingCorruption) as caught:
        list(lazy.keyframe_stream(CAM, attach_exposure=False))
    assert caught.value is error
    assert not provider.pinned
    assert not lazy._corrupt


def test_ondemand_cadence_falls_back_and_releases_pin(builder, shards, monkeypatch):
    _, strict, provider = sessions(builder, shards)
    events = []
    original = Session._measure_cadence

    def fail_first(session, topic, *, recovery=None):
        if session.stream_summaries()[0].files[0].path == str(shards[0]):
            raise RecordingCorruption('broken cadence records')
        return original(session, topic, recovery=recovery)

    monkeypatch.setattr(Session, '_measure_cadence', fail_first)
    lazy = OnDemandSession(strict.catalog, provider, best_effort=True, on_event=events.append)
    assert lazy.keyframe_cadence(CAM) == Session(shards[1]).keyframe_cadence(CAM)
    assert provider.events == [('acquire', shards[0].name), ('release', shards[0].name),
                               ('acquire', shards[1].name), ('release', shards[1].name)]
    assert len(events) == 1 and events[0].part == shards[0].name
    assert not provider.pinned


def test_ondemand_metadata_missing_capture_calibration_falls_back(rec):
    first = rec('first.mcap').add_camera(CAM, indexed_frames(2)).write()
    second = (rec('second.mcap', capture={'id': 'recording'})
              .add_camera(CAM, indexed_frames(2), t0=T0 + 5 * FRAME_DT)
              .add_camera_calib('/ego/camera/0/intrinsics').write())
    provider = LocalProvider([first, second])
    catalog = ShardCatalogBuilder.from_provider(provider)
    events = []
    lazy = OnDemandSession(catalog, provider, best_effort=True, on_event=events.append)
    assert lazy.metadata.capture == {'id': 'recording'}
    assert CAM in lazy.calibration.cams
    assert len(events) == 1 and events[0].code == CorruptEvent.METADATA_FALLBACK
    assert events[0].part == second.name
    assert not provider.pinned and provider.peak == 1


def test_ondemand_absent_calibration_keeps_legacy_empty_semantics(builder, shards):
    eager, strict, provider = sessions(builder, shards)
    lazy = OnDemandSession(strict.catalog, provider, best_effort=True)
    assert lazy.metadata.capture == eager.metadata.capture == {'id': 'episode'}
    assert lazy.calibration.cams == eager.calibration.cams == {}
    assert not provider.pinned


def test_ondemand_absent_capture_and_calibration_match_eager(rec):
    path = rec().add_camera(CAM, indexed_frames(2)).write()
    eager = Session(path, best_effort=True)
    provider = LocalProvider([path])
    catalog = ShardCatalogBuilder.from_provider(provider)
    lazy = OnDemandSession(catalog, provider, best_effort=True)
    assert lazy.metadata == eager.metadata
    assert lazy.metadata.capture == {}
    assert lazy.calibration.cams == eager.calibration.cams == {}
    assert not provider.pinned


def test_ondemand_metadata_does_not_mix_recordings(rec):
    first = (rec('first.mcap', capture={'id': 'episode-a'})
             .add_camera(CAM, indexed_frames(2)).write())
    second = (rec('second.mcap', capture={'id': 'episode-b'})
              .add_camera(CAM, indexed_frames(2), t0=T0 + 5 * FRAME_DT)
              .add_camera_calib('/ego/camera/0/intrinsics').write())
    provider = LocalProvider([first, second])
    catalog = ShardCatalogBuilder.from_provider(provider)
    catalog = replace(catalog, shards=tuple(
        replace(e, rotation=ShardRotation(f'episode-{i}', 0, False))
        for i, e in enumerate(catalog.shards)
    ))
    lazy = OnDemandSession(catalog, provider, best_effort=True)
    with pytest.raises(RecordingReadError, match='declared calibration topics'):
        _ = lazy.calibration
    assert provider.events == [('acquire', first.name), ('release', first.name)]


@pytest.mark.parametrize('local', [False, True])
def test_bad_rotation_retains_trusted_summary_inventory(rec, tmp_path, local):
    b = rec().add_camera(CAM, indexed_frames(3))
    path = write_rows(tmp_path / 'rotation.mcap', [(*r, i) for i, r in enumerate(b._rows)],
                      0, continuation='invalid')
    provider = LocalProvider([path])
    events = []
    builder = ShardCatalogBuilder(best_effort=True, on_event=events.append)
    if local:
        builder.index_local_shard(path.name, path)
    else:
        builder.index_remote_shard(ShardRef(path.name, path.stat().st_size), provider=provider)
    (entry,) = builder.build().shards
    assert entry.status == 'corrupt' and entry.index_source == IndexSource.MCAP_SUMMARY
    assert entry.messages == 3
    assert entry.start_ns == T0 and entry.end_ns == T0 + 2 * FRAME_DT
    assert entry.topic_info[0].topic == CAM
    assert len(events) == 1 and events[0].code == CorruptEvent.MCAP_SHARD_SKIPPED
    assert events[0].part == entry.key
    assert provider.events == []


def test_scan_inventory_bounds_remain_a_prefix_after_failure(builder, shards, monkeypatch):
    _, strict, provider = sessions(builder, shards)
    catalog = replace(strict.catalog, shards=tuple(
        replace(e, index_source=IndexSource.LINEAR_SCAN, chunk_indexed=False)
        for e in strict.catalog.shards
    ))
    events = []
    original = Session._measure_cadence

    def fail_first(session, topic, *, recovery=None):
        if session.stream_summaries()[0].files[0].path == str(shards[0]):
            raise RecordingCorruption('untrusted scan')
        return original(session, topic, recovery=recovery)

    monkeypatch.setattr(Session, '_measure_cadence', fail_first)
    lazy = OnDemandSession(catalog, provider, best_effort=True, on_event=events.append)
    assert lazy.keyframe_cadence(CAM) is not None
    assert len(events) == 1
    part = lazy.stream_summaries()[0].files[0]
    assert part.index_source == IndexSource.LINEAR_SCAN and part.status == 'corrupt'
    assert (part.start_ns, part.end_ns) == (catalog.shards[0].start_ns, catalog.shards[0].end_ns)
    assert part.key == events[0].part


@pytest.mark.parametrize('damage', ['protobuf', 'zero_exposure'])
def test_ondemand_exposure_opt_out_never_parses_frame_info(rec, damage):
    b = (rec().add_camera(CAM, indexed_frames(3))
         .add_frame_info(CAM, n=3, exposures_us=[0, 0, 0] if damage == 'zero_exposure' else None))
    if damage == 'protobuf':
        b._rows = [(topic, schema, t, b'\x80' if topic.endswith('/frame_info') else data)
                   for topic, schema, t, data in b._rows]
    path = b.write()
    provider = LocalProvider([path])
    catalog = ShardCatalogBuilder.from_provider(provider)
    lazy = OnDemandSession(catalog, provider, best_effort=True)
    frames = list(lazy.keyframe_stream(CAM, attach_exposure=False))
    assert len(frames) == 3 and all(frame.exposure is None for frame in frames)
    assert not provider.pinned
    strict = OnDemandSession(catalog, provider)
    with pytest.raises((DecodeError, ValueError)):
        list(strict.keyframe_stream(CAM))
    assert not provider.pinned


def test_ondemand_metadata_parse_failure_falls_back_transactionally(rec, monkeypatch):
    paths = [(rec(f'{i}.mcap', capture={'id': 'same-recording'})
              .add_camera(CAM, indexed_frames(2), t0=T0 + i * 5 * FRAME_DT)
              .add_camera_calib('/ego/camera/0/intrinsics').write()) for i in range(2)]
    provider = LocalProvider(paths)
    catalog = ShardCatalogBuilder.from_provider(provider)
    original = Session._read_messages

    def fail_first(session, path, **kwargs):
        if path == paths[0] and any(t.endswith('/intrinsics') for t in kwargs.get('topics') or ()):
            raise RecordingCorruption('calibration payload')
        yield from original(session, path, **kwargs)

    monkeypatch.setattr(Session, '_read_messages', fail_first)
    events = []
    lazy = OnDemandSession(catalog, provider, best_effort=True, on_event=events.append)
    assert CAM in lazy.calibration.cams
    assert lazy.metadata.capture == {'id': 'same-recording'}
    assert [e.code for e in events] == [CorruptEvent.MCAP_SHARD_SKIPPED,
                                      CorruptEvent.METADATA_FALLBACK]
    assert [e.part for e in events] == [p.name for p in paths]
    assert not provider.pinned
    assert lazy.stream_summaries()[0].files[0].status == 'corrupt'


def test_ondemand_metadata_does_not_mix_devices(rec):
    first = (rec('first.mcap', device='GILABS-a', capture={'id': 'recording'})
             .add_camera(CAM, indexed_frames(2)).write())
    second = (rec('second.mcap', device='GILABS-b', capture={'id': 'recording'})
              .add_camera(CAM, indexed_frames(2), t0=T0 + 5 * FRAME_DT)
              .add_camera_calib('/ego/camera/0/intrinsics').write())
    provider = LocalProvider([first, second])
    catalog = ShardCatalogBuilder.from_provider(provider)
    lazy = OnDemandSession(catalog, provider, best_effort=True)
    with pytest.raises(RecordingReadError, match='declared calibration topics'):
        _ = lazy.metadata
    assert provider.events == [('acquire', first.name), ('release', first.name)]


@pytest.mark.parametrize('error', [OSError('acquire'), MemoryError('memory'),
                                   ImportError('backend'), ValueError('programming')])
def test_ondemand_non_data_errors_propagate_without_corrupt_event(builder, shards, error):
    _, strict, _ = sessions(builder, shards)

    class FailingProvider(LocalProvider):
        @contextmanager
        def acquire(self, shard):
            with super().acquire(shard) as path:
                raise error
                yield path

    provider = FailingProvider(shards)
    events = []
    lazy = OnDemandSession(strict.catalog, provider, best_effort=True, on_event=events.append)
    with pytest.raises(type(error)) as caught:
        list(lazy.keyframe_stream(CAM, attach_exposure=False))
    assert caught.value is error
    assert events == [ShardBoundary(shards[0].name, 'start')]
    assert not provider.pinned and not lazy._corrupt


@pytest.mark.parametrize('local', [False, True], ids=['remote', 'local'])
@pytest.mark.parametrize('best_effort', [False, True], ids=['strict', 'best_effort'])
def test_catalog_undefined_schema_matches_eager_isolation(rec, local, best_effort):
    b = rec('undefined-schema.mcap').add_camera(CAM, indexed_frames(2))
    channel = make_channel(CAM, 'foxglove.CompressedVideo', stream_id=0)
    with b.path.open('wb') as file:
        writer = Writer(file)
        writer.start()
        schema_id = writer.register_schema(
            name=channel.schema_name, encoding='protobuf', data=channel.schema,
        )
        video_id = writer.register_channel(
            topic=CAM, message_encoding='protobuf', schema_id=schema_id,
        )
        undefined_id = writer.register_channel(
            topic='/undefined', message_encoding='protobuf', schema_id=777,
        )
        for _, _, timestamp, payload in b._rows:
            writer.add_message(
                channel_id=video_id, log_time=timestamp, publish_time=timestamp, data=payload,
            )
        writer.add_message(
            channel_id=undefined_id, log_time=T0, publish_time=T0, data=b'undefined schema',
        )
        writer.finish()
    healthy = (rec('healthy.mcap').add_camera(
        CAM, indexed_frames(2), t0=T0 + 10 * FRAME_DT,
    ).write())
    provider = LocalProvider([b.path, healthy])
    events = []
    builder = ShardCatalogBuilder(best_effort=best_effort, on_event=events.append)
    for path in (b.path, healthy):
        if local:
            builder.index_local_shard(path.name, path)
        else:
            builder.index_remote_shard(ShardRef(path.name, path.stat().st_size), provider=provider)
    catalog = builder.build()
    entry = next(e for e in catalog.shards if e.key == b.path.name)
    assert entry.status == ('corrupt' if best_effort else 'ok')
    assert entry.index_source == IndexSource.MCAP_SUMMARY
    assert entry.start_ns == T0 and entry.end_ns == T0 + FRAME_DT
    assert entry.messages == 3 and entry.size == b.path.stat().st_size
    assert next(t for t in entry.topic_info if t.topic == '/undefined').schema_name == ''
    assert provider.events == []
    if best_effort:
        assert len(events) == 1 and events[0].code == CorruptEvent.MCAP_SHARD_SKIPPED
        assert events[0].part == b.path.name
        assert events[0].error_type == 'RecordingCorruption'
        assert 'undefined schema' in events[0].detail
    else:
        assert events == []
    assert ShardCatalog.from_json(catalog.to_json()) == catalog
    eager = Session([b.path, healthy], best_effort=best_effort)
    lazy = OnDemandSession(catalog, provider, best_effort=best_effort)
    actual = list(lazy.keyframe_stream(CAM, attach_exposure=False))
    expected = list(eager.keyframe_stream(CAM, attach_exposure=False))
    assert [frame.t_ns for frame in actual] == [frame.t_ns for frame in expected]
    assert len(actual) == (2 if best_effort else 4)
    eager_bad = next(part for s in eager.stream_summaries() for part in s.files
                     if part.path == str(b.path))
    assert eager_bad.status == entry.status
    assert eager_bad.index_source == entry.index_source
    assert (eager_bad.start_ns, eager_bad.end_ns) == (entry.start_ns, entry.end_ns)
    assert not provider.pinned
    if best_effort:
        assert all(key != b.path.name for _, key in provider.events)


class FaultyProvider(LocalProvider):
    def __init__(self, paths, failure, error):
        super().__init__(paths)
        self.failure, self.error = failure, error
        self.acquire_calls = 0

    def list_shards(self):
        if self.failure == 'list_shards':
            raise self.error
        return super().list_shards()

    def read_at(self, shard, offset, size):
        if self.failure == 'read_at':
            raise self.error
        return super().read_at(shard, offset, size)

    def acquire(self, shard):
        self.acquire_calls += 1
        if self.failure == 'acquire':
            raise self.error
        return self._pin(shard)

    @contextmanager
    def _pin(self, shard):
        with super().acquire(shard) as path:
            if self.failure == 'acquire_enter':
                raise self.error
            try:
                yield path
            finally:
                if self.failure == 'acquire_exit':
                    raise self.error


PROVIDER_DATA_ERRORS = [
    McapError('provider MCAP error'), DecodeError('provider protobuf error'),
    RecordingReadError('provider', 'read failed'),
    SummaryUnavailableError('provider summary failure'),
]


@pytest.mark.parametrize('error', PROVIDER_DATA_ERRORS)
@pytest.mark.parametrize('failure', ['list_shards', 'read_at', 'acquire',
                                    'acquire_enter', 'acquire_exit'])
@pytest.mark.parametrize('best_effort', [False, True])
def test_provider_data_shaped_builder_errors_never_skip_or_fallback(
    rec, tmp_path, error, failure, best_effort,
):
    if failure.startswith('acquire'):
        path = unindexed_mcap(tmp_path / 'unindexed.mcap')
    else:
        path = rec().add_camera(CAM, indexed_frames(1)).write()
    provider = FaultyProvider([path], failure, error)
    events = []
    with pytest.raises(ProviderError) as caught:
        ShardCatalogBuilder.from_provider(
            provider, best_effort=best_effort, on_event=events.append,
        )
    assert caught.value.__cause__ is error
    assert caught.value.operation == failure
    assert caught.value.key == (None if failure == 'list_shards' else path.name)
    assert events == []
    assert provider.acquire_calls == int(failure.startswith('acquire'))
    assert not provider.pinned
    if failure == 'acquire_exit':
        assert caught.value.release_error is error


@pytest.mark.parametrize('error', PROVIDER_DATA_ERRORS)
def test_provider_failure_at_each_range_never_becomes_parser_fallback(rec, tmp_path, error):
    recording = rec().add_camera(CAM, indexed_frames(2))
    path = write_rows(tmp_path / 'rotation.mcap',
                      [(*row, i) for i, row in enumerate(recording._rows)], 0)
    baseline = LocalProvider([path])
    ShardCatalogBuilder.from_provider(baseline)
    assert len(baseline.ranges) > 2
    class FailingRangeProvider(LocalProvider):
        def __init__(self, paths, failure_index):
            super().__init__(paths)
            self.failure_index = failure_index

        def read_at(self, shard, offset, size):
            if len(self.ranges) == self.failure_index:
                raise error
            return super().read_at(shard, offset, size)

    for failure_index in range(len(baseline.ranges)):
        provider = FailingRangeProvider([path], failure_index)
        events = []
        with pytest.raises(ProviderError) as caught:
            ShardCatalogBuilder.from_provider(provider, best_effort=True, on_event=events.append)
        assert caught.value.__cause__ is error
        assert caught.value.operation == 'read_at' and caught.value.key == path.name
        assert provider.events == events == []
        assert not provider.pinned


def _read_ondemand(session, operation):
    if operation == 'metadata':
        return session.metadata
    if operation == 'calibration':
        return session.calibration
    if operation == 'cadence':
        return session.keyframe_cadence(CAM)
    if operation == 'frames':
        return list(session.keyframe_stream(CAM, attach_exposure=False))
    if operation == 'part':
        with session.part_session(session.stream_summaries()[0].files[0]):
            return
    if operation == 'sparse':
        return list(session.keyframe_records([CAM], start_ns=T0, end_ns=T0 + FRAME_DT))
    raise AssertionError(operation)


@pytest.mark.parametrize('error', PROVIDER_DATA_ERRORS)
@pytest.mark.parametrize('failure', ['acquire', 'acquire_enter', 'acquire_exit'])
@pytest.mark.parametrize('operation', ['metadata', 'calibration', 'cadence', 'frames',
                                      'part', 'sparse'])
def test_provider_data_shaped_ondemand_errors_never_skip(
    builder, shards, error, failure, operation,
):
    _, strict, _ = sessions(builder, shards)
    provider = FaultyProvider(shards, failure, error)
    events = []
    lazy = OnDemandSession(strict.catalog, provider, best_effort=True, on_event=events.append)
    with pytest.raises(ProviderError) as caught:
        _read_ondemand(lazy, operation)
    assert caught.value.__cause__ is error
    assert caught.value.operation == failure and caught.value.key == shards[0].name
    assert provider.acquire_calls == 1
    assert not provider.pinned and not lazy._corrupt
    assert not any(isinstance(event, CorruptEvent) for event in events)


@pytest.mark.parametrize('error', [OSError('I/O'), RuntimeError('transport'), MemoryError('OOM')])
@pytest.mark.parametrize('failure', ['list_shards', 'read_at', 'acquire',
                                    'acquire_enter', 'acquire_exit'])
def test_provider_fatal_errors_keep_original_type_and_identity(rec, tmp_path, error, failure):
    path = (unindexed_mcap(tmp_path / 'unindexed.mcap') if failure.startswith('acquire')
            else rec().add_camera(CAM, indexed_frames(1)).write())
    provider = FaultyProvider([path], failure, error)
    events = []
    with pytest.raises(type(error)) as caught:
        ShardCatalogBuilder.from_provider(provider, best_effort=True, on_event=events.append)
    assert caught.value is error
    assert events == [] and not provider.pinned
    assert provider.acquire_calls == int(failure.startswith('acquire'))


@pytest.mark.parametrize('release', [McapError('release data-shaped'),
                                    OSError('release I/O'), RuntimeError('release transport'),
                                    MemoryError('release OOM')])
def test_early_close_does_not_hide_release_failure(builder, shards, release):
    _, strict, _ = sessions(builder, shards)
    provider = FaultyProvider(shards, 'acquire_exit', release)
    events = []
    lazy = OnDemandSession(strict.catalog, provider, best_effort=True, on_event=events.append)
    rows = lazy.keyframe_stream(CAM, attach_exposure=False)
    next(rows)
    expected = ProviderError if isinstance(release, McapError) else type(release)
    with pytest.raises(expected) as caught:
        rows.close()
    assert caught.value.release_error is release
    assert isinstance(caught.value.__cause__, GeneratorExit)
    assert caught.value.body_error is caught.value.__cause__
    assert caught.value.operation == 'acquire_exit' and caught.value.key == shards[0].name
    assert events == [ShardBoundary(shards[0].name, 'start')]
    assert not lazy._corrupt and not provider.pinned and provider.acquire_calls == 1


@pytest.mark.parametrize('body', [McapError('parser'), DecodeError('protobuf'),
                                 RecordingReadError('local', 'parser'),
                                 OSError('body I/O'), MemoryError('body OOM'),
                                 RuntimeError('body fatal'), ValueError('body bug')])
@pytest.mark.parametrize('release', [McapError('release data-shaped'),
                                    OSError('release I/O'), RuntimeError('release transport'),
                                    MemoryError('release OOM')])
def test_body_and_release_failures_are_both_visible_without_skip(
    builder, shards, monkeypatch, body, release,
):
    _, strict, _ = sessions(builder, shards)
    provider = FaultyProvider(shards, 'acquire_exit', release)
    events = []

    def fail_cadence(session, topic, *, recovery=None):
        raise body

    monkeypatch.setattr(Session, '_measure_cadence', fail_cadence)
    lazy = OnDemandSession(strict.catalog, provider, best_effort=True, on_event=events.append)
    data_body = isinstance(body, (McapError, DecodeError, RecordingReadError))
    expected = (ProviderError if isinstance(release, McapError) else type(release))
    with pytest.raises(expected if data_body else type(body)) as caught:
        lazy.keyframe_cadence(CAM)
    if data_body:
        assert caught.value.__cause__ is body
        assert caught.value.body_error is body
        assert caught.value.release_error is release
    else:
        assert caught.value is body
        assert caught.value.release_error is release
    assert caught.value.operation == 'acquire_exit' and caught.value.key == shards[0].name
    assert events == [] and not lazy._corrupt and not provider.pinned
    assert provider.acquire_calls == 1


@pytest.mark.parametrize('error', PROVIDER_DATA_ERRORS)
@pytest.mark.parametrize('release_fails', [False, True])
def test_callback_data_error_with_release_failure_stays_callback(
    builder, shards, monkeypatch, error, release_fails,
):
    _, strict, _ = sessions(builder, shards)
    release = McapError('release failure')
    provider = FaultyProvider(shards, 'acquire_exit' if release_fails else None, release)
    original = Session._keyframe_frames

    def observe(session, *args, **kwargs):
        session._recovery.event(CorruptEvent.VIDEO_AU_CODEC_DROPPED)
        yield from original(session, *args, **kwargs)

    def fail(event):
        if isinstance(event, CorruptEvent):
            raise error

    monkeypatch.setattr(Session, '_keyframe_frames', observe)
    lazy = OnDemandSession(strict.catalog, provider, best_effort=True, on_event=fail)
    with pytest.raises(type(error)) as caught:
        _read_ondemand(lazy, 'frames')
    assert caught.value is error
    if release_fails:
        assert caught.value.release_error is release
        assert caught.value.operation == 'acquire_exit' and caught.value.key == shards[0].name
    assert not lazy._corrupt and not provider.pinned and provider.acquire_calls == 1


def test_provider_exit_cannot_suppress_a_parser_failure(builder, shards, monkeypatch):
    _, strict, _ = sessions(builder, shards)

    class SuppressingProvider(LocalProvider):
        @contextmanager
        def acquire(self, shard):
            with super().acquire(shard) as path:
                try:
                    yield path
                except McapError:
                    return

    provider = SuppressingProvider(shards)
    original = Session._read_messages

    def read(session, path, **kwargs):
        if path == shards[0]:
            raise McapError('parser body failure')
        yield from original(session, path, **kwargs)

    monkeypatch.setattr(Session, '_read_messages', read)
    events = []
    lazy = OnDemandSession(strict.catalog, provider, best_effort=True, on_event=events.append)
    frames = list(lazy.keyframe_stream(CAM, attach_exposure=False))
    assert len(frames) == 6
    assert lazy._corrupt == {shards[0].name}
    assert ShardBoundary(shards[0].name, 'abort') in events
    assert ShardBoundary(shards[0].name, 'complete') not in events
    assert not provider.pinned


@pytest.mark.parametrize('damage, error_type', [
    ('magic', 'InvalidMagic'), ('protobuf', 'DecodeError'),
    ('unindexed', 'SummaryUnavailableError'),
])
def test_real_local_parser_data_errors_still_skip_and_release(rec, tmp_path, damage, error_type):
    bad = rec('bad.mcap').add_camera(CAM, indexed_frames(2))
    if damage == 'protobuf':
        bad.add_frame_info(CAM, n=2)
        bad._rows = [(topic, schema, timestamp, b'\x80' if topic.endswith('/frame_info') else data)
                     for topic, schema, timestamp, data in bad._rows]
    path = bad.write()
    good = (rec('good.mcap').add_camera(
        CAM, indexed_frames(2), t0=T0 + 10 * FRAME_DT,
    ).write())
    provider = LocalProvider([path, good])
    catalog = ShardCatalogBuilder.from_provider(provider)
    if damage == 'magic':
        path.write_bytes(b'x' * path.stat().st_size)
    elif damage == 'unindexed':
        unindexed = unindexed_mcap(tmp_path / 'unindexed.mcap')
        path.write_bytes(unindexed.read_bytes())
        catalog = replace(catalog, shards=tuple(
            replace(entry, size=path.stat().st_size) if entry.key == path.name else entry
            for entry in catalog.shards
        ))
    events = []
    lazy = OnDemandSession(catalog, provider, best_effort=True, require_index=True,
                           on_event=events.append)
    frames = list(lazy.keyframe_stream(CAM))
    assert [frame.t_ns for frame in frames] == [T0 + 10 * FRAME_DT, T0 + 11 * FRAME_DT]
    skipped = [event for event in events if isinstance(event, CorruptEvent)
               and event.code == CorruptEvent.MCAP_SHARD_SKIPPED]
    assert len(skipped) == 1 and skipped[0].error_type == error_type
    assert skipped[0].part == path.name
    assert provider.events == [('acquire', path.name), ('release', path.name),
                               ('acquire', good.name), ('release', good.name)]
    assert not provider.pinned
