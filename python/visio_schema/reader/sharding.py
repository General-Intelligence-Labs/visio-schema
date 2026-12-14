"""Storage-independent catalogs and bounded, provider-backed MCAP sessions."""

from __future__ import annotations

import io
import json
import logging
import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import asdict, dataclass, fields, replace
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

from mcap.exceptions import McapError
from mcap.reader import make_reader

from visio_schema.v1.corrupt_event_pb2 import CorruptEvent

from .domain import (
    VIDEO_SCHEMA,
    Calibration,
    FileSummary,
    Frame,
    KeyframeCadence,
    Record,
    SessionMeta,
    StreamSummary,
    TopicInfo,
)
from .errors import (
    DATA_ERRORS,
    ReadRecovery,
    RecordingCorruption,
    RecordingReadError,
    ShardBoundary,
)
from .session import (
    CAPTURE_METADATA,
    ROTATION_METADATA,
    Session,
    SummaryUnavailableError,
    _detect_device,
    _FileIndex,
    _inventory_order,
    _is_calibration_topic,
    _KeyframeProgress,
    _linear_metadata,
    _logical_shard_keys,
    _rotation_from_metadata,
    _RotationIdentity,
    _validate_calib_record,
    strip_device_topic_prefix,
)


class UnsupportedOperationError(NotImplementedError):
    """This access path is intentionally unavailable for on-demand sessions."""


class ProviderError(RuntimeError):
    """A provider failure whose original type could be mistaken for corrupt data."""

    def __init__(self, operation, key, *, body_error=None, release_error=None):
        self.operation, self.key = operation, key
        self.body_error, self.release_error = body_error, release_error
        super().__init__(f'provider {operation} failed for {key!r}')


def _provider_call(operation, key, call, *args):
    try:
        return call(*args)
    except DATA_ERRORS as exc:
        if isinstance(exc, (RuntimeError, OSError)):
            raise
        raise ProviderError(
            operation, key, release_error=exc if operation == 'acquire_exit' else None,
        ) from exc


class _ProviderAcquire(AbstractContextManager):
    def __init__(self, provider, shard, recovery):
        self._provider, self._shard, self._recovery = provider, shard, recovery

    def __enter__(self):
        self._context = _provider_call(
            'acquire', self._shard.key, self._provider.acquire, self._shard,
        )
        return _provider_call('acquire_enter', self._shard.key, self._context.__enter__)

    def __exit__(self, exc_type, body, traceback):
        released = False
        try:
            _provider_call(
                'acquire_exit', self._shard.key, self._context.__exit__,
                exc_type, body, traceback,
            )
            released = True
            # The provider manages pins; it cannot suppress parser or callback failures.
            return False
        finally:
            if not released and body is not None:
                release = sys.exc_info()[1]
                if isinstance(body, GeneratorExit) or self._recovery.is_data_error(body):
                    # Recovery and generator.close() must not swallow release failures.
                    release.body_error = body
                    release.operation, release.key = 'acquire_exit', self._shard.key
                    if not isinstance(release, ProviderError):
                        release.release_error = release
                    raise release from body
                body.release_error = (release.release_error
                                      if isinstance(release, ProviderError) else release)
                body.operation, body.key = 'acquire_exit', self._shard.key
                raise body.with_traceback(traceback) from release


class _ShardReaderIO(io.BufferedIOBase):
    """Bind one provider shard to MCAP's read/seek/tell interface.

    This adapter owns only a byte cursor, not a download or connection. MCAP's
    parser chooses the offsets; an outer BufferedReader coalesces small reads.
    Use the buffered interface without read-ahead: mcap wraps RawIOBase in
    temporary BufferedReaders whose destruction would close the shared source.
    """

    def __init__(self, provider: ShardProvider, shard: ShardRef):
        super().__init__()
        if type(shard.size) is not int or shard.size < 0:
            raise ValueError('ShardRef.size must be a nonnegative integer')
        self._provider, self._shard = provider, shard
        self._position = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        self._checkClosed()
        return self._position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        self._checkClosed()
        if whence == io.SEEK_CUR:
            offset += self._position
        elif whence == io.SEEK_END:
            offset += self._shard.size
        elif whence != io.SEEK_SET:
            raise ValueError(f'invalid seek whence: {whence}')
        if offset < 0:
            raise McapError('MCAP seek before the start of the shard')
        self._position = offset
        return offset

    def read(self, size: int = -1) -> bytes:
        self._checkClosed()
        remaining = max(0, self._shard.size - self._position)
        size = remaining if size is None or size < 0 else min(size, remaining)
        if not size:
            return b''
        data = _provider_call(
            'read_at', self._shard.key, self._provider.read_at,
            self._shard, self._position, size,
        )
        if len(data) != size:
            raise OSError(
                f'{self._shard.key}: short read at {self._position}: wanted {size}, got {len(data)}'
            )
        self._position += size
        return data

    def readinto(self, buffer) -> int:
        data = self.read(len(buffer))
        buffer[: len(data)] = data
        return len(data)


@dataclass(frozen=True, slots=True)
class ShardRef:
    """Object identity and expected size for provider acquire; no parsed MCAP data."""

    key: str
    size: int


class IndexSource(str, Enum):
    """How the shard's inventory was obtained; not its current storage location."""

    MCAP_SUMMARY = 'range_summary'
    LINEAR_SCAN = 'download_scan'


@dataclass(frozen=True, slots=True)
class ShardRotation:
    """Recording file-rotation identity and ordering, not a spatial rotation."""

    recording_id: str
    part_index: int
    video_continuation: bool

    def _identity(self) -> _RotationIdentity:
        return self.recording_id, self.part_index, self.video_continuation


@dataclass(frozen=True, slots=True)
class ShardEntry:
    """Serializable inventory for one shard, containing topics and optional rotation.

    Unlike _FileIndex, this holds no channel IDs or protobuf schema records needed
    by local decoders. Its ref property supplies only the provider-facing key/size.
    """

    key: str
    size: int
    start_ns: int | None
    end_ns: int | None
    chunk_indexed: bool
    truncated: bool
    topic_info: tuple[TopicInfo, ...]
    metadata_names: tuple[str, ...] | None
    index_source: IndexSource | None
    messages: int
    rotation: ShardRotation | None = None
    status: str = 'ok'

    def __post_init__(self):
        if self.status not in ('ok', 'corrupt'):
            raise ValueError(f'invalid shard status: {self.status!r}')

    @property
    def ref(self) -> ShardRef:
        return ShardRef(self.key, self.size)


def _ordered(entries: Sequence[ShardEntry]) -> tuple[ShardEntry, ...]:
    return tuple(
        entries[i]
        for i in _inventory_order(
            [e.start_ns for e in entries], [e.end_ns for e in entries],
            [e.rotation._identity() if e.rotation else None for e in entries],
            [0] * len(entries),
        )
    )


def _fields(data, required, optional=()):
    if not isinstance(data, dict):
        raise ValueError('catalog object must be a JSON object')
    missing, unknown = set(required) - data.keys(), data.keys() - set(required) - set(optional)
    if missing or unknown:
        raise ValueError(
            f'invalid catalog fields: missing={sorted(missing)}, unknown={sorted(unknown)}'
        )


def _typed(value, kind, name):
    if type(value) is not kind:
        raise ValueError(f'{name} must be {kind.__name__}')
    return value


def _nonnegative(value, name):
    value = _typed(value, int, name)
    if value < 0:
        raise ValueError(f'{name} must be nonnegative')
    return value


@dataclass(frozen=True, slots=True)
class ShardCatalog:
    """Versioned ordered shard inventory, independent of local materialization."""

    version: int
    shards: tuple[ShardEntry, ...]

    def __post_init__(self):
        if type(self.version) is not int or self.version != 1:
            raise ValueError(f'unsupported shard catalog version: {self.version!r}')
        keys = [e.key for e in self.shards]
        if len(set(keys)) != len(keys):
            raise ValueError('duplicate shard keys in catalog')
        if self.shards != _ordered(self.shards):
            raise ValueError('catalog shards must be in recording/part time order')

    def to_json(self) -> dict[str, Any]:
        shards = []
        for entry in self.shards:
            row = asdict(entry)
            row['index_source'] = entry.index_source.value if entry.index_source else None
            row['topic_info'] = [
                dict(topic=t.topic, schema_name=t.schema_name, messages=t.message_count)
                for t in entry.topic_info
            ]
            row['metadata_names'] = (
                list(entry.metadata_names) if entry.metadata_names is not None else None
            )
            shards.append(row)
        return dict(version=self.version, shards=shards)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> ShardCatalog:
        _fields(data, ('version', 'shards'))
        _typed(data['shards'], list, 'shards')
        entries = []
        for row in data['shards']:
            _fields(
                row,
                (
                    'key',
                    'size',
                    'start_ns',
                    'end_ns',
                    'chunk_indexed',
                    'truncated',
                    'topic_info',
                    'metadata_names',
                    'index_source',
                    'messages',
                ),
                ('rotation', 'status'),
            )
            status = _typed(row.get('status', 'ok'), str, 'status')
            if status not in ('ok', 'corrupt'):
                raise ValueError(f'invalid shard status: {status!r}')
            _typed(row['key'], str, 'key')
            if not row['key']:
                raise ValueError('shard key cannot be empty')
            for name in ('size', 'messages'):
                _nonnegative(row[name], name)
            for name in ('start_ns', 'end_ns'):
                if row[name] is not None:
                    _nonnegative(row[name], name)
            if (row['start_ns'] is None) != (row['end_ns'] is None):
                raise ValueError('shard time bounds must both be known or unknown')
            if row['start_ns'] is not None and row['start_ns'] > row['end_ns']:
                raise ValueError('shard start_ns exceeds end_ns')
            for name in ('chunk_indexed', 'truncated'):
                _typed(row[name], bool, name)
            source = (IndexSource(row['index_source'])
                      if row['index_source'] is not None else None)
            if source is None and status != 'corrupt':
                raise ValueError('a healthy shard must have an index source')
            if source == IndexSource.LINEAR_SCAN and row['chunk_indexed']:
                raise ValueError('a scan cannot manufacture chunk indexes')
            topics = []
            for topic in _typed(row['topic_info'], list, 'topic_info'):
                _fields(topic, ('topic', 'schema_name', 'messages'))
                topics.append(
                    TopicInfo(
                        _typed(topic['topic'], str, 'topic'),
                        _typed(topic['schema_name'], str, 'schema_name'),
                        _nonnegative(topic['messages'], 'topic messages'),
                    )
                )
            names = row['metadata_names']
            if names is not None:
                names = tuple(
                    _typed(n, str, 'metadata name') for n in _typed(names, list, 'metadata_names')
                )
            rotation = row.get('rotation')
            if rotation is not None:
                _fields(rotation, ('recording_id', 'part_index', 'video_continuation'))
                rotation = ShardRotation(
                    _typed(rotation['recording_id'], str, 'recording_id'),
                    _nonnegative(rotation['part_index'], 'part_index'),
                    _typed(rotation['video_continuation'], bool, 'video_continuation'),
                )
                if not rotation.recording_id:
                    raise ValueError('recording_id cannot be empty')
            values = dict(row)
            values.update(
                topic_info=tuple(topics),
                metadata_names=names,
                rotation=rotation,
                index_source=source,
                status=status,
            )
            entries.append(ShardEntry(**values))
        return cls(data['version'], tuple(entries))


class ShardProvider(Protocol):
    """Describe input shards, read remote ranges, and pin complete local files.

    read_at must return the requested bytes exactly. acquire keeps a complete,
    seekable local file available until context exit. Both identify the same shard.
    """

    def list_shards(self) -> Sequence[ShardRef]: ...

    def read_at(self, shard: ShardRef, offset: int, size: int) -> bytes: ...

    def acquire(self, shard: ShardRef) -> AbstractContextManager[Path]: ...

    def prefetch(self, shard: ShardRef) -> None: ...


class BaseSession(Protocol):
    @property
    def metadata(self) -> SessionMeta: ...

    @property
    def calibration(self) -> Calibration: ...

    @property
    def device(self) -> str | None: ...

    def topics(self) -> list[TopicInfo]: ...

    def stream_summaries(self) -> list[StreamSummary]: ...

    def part_session(
        self, part: FileSummary, *, require_index: bool = True
    ) -> AbstractContextManager[Session]: ...


_log = logging.getLogger(__name__)


class ShardCatalogBuilder:
    def __init__(self, *, best_effort: bool = False, on_event=None,
                 require_index: bool = False) -> None:
        self._entries: list[ShardEntry] = []
        self._built = False
        self._recovery = ReadRecovery(best_effort=best_effort, on_event=on_event)
        self._require_index = require_index

    @classmethod
    def from_provider(cls, provider: ShardProvider, *, best_effort: bool = False,
                      on_event=None, require_index: bool = False) -> ShardCatalog:
        """Build a catalog from a self-describing provider, including per-shard recovery."""
        builder = cls(best_effort=best_effort, on_event=on_event, require_index=require_index)
        for shard in _provider_call('list_shards', None, provider.list_shards):
            builder.index_remote_shard(shard, provider=provider)
        return builder.build()

    def _require_open(self) -> None:
        if self._built:
            raise ValueError('ShardCatalogBuilder: cannot index shards after build()')

    def index_remote_shard(
        self,
        shard: ShardRef,
        *,
        provider: ShardProvider,
    ) -> None:
        """Index provider ranges, acquiring one local shard only if its summary is unavailable."""
        self._require_open()
        local_path = None
        try:
            if shard.size == 0:
                raise RecordingCorruption('empty MCAP shard')
            try:
                entry = self._entry_from_provider(shard, provider)
            except SummaryUnavailableError as exc:
                if self._require_index:
                    raise
                _log.warning(
                    '%s: remote summary unavailable; acquiring shard for download_scan', shard.key
                )
                with _ProviderAcquire(provider, shard, self._recovery) as path:
                    local_path = path
                    if path.stat().st_size != shard.size:
                        raise ValueError(
                            f'{shard.key}: acquired file size differs from shard size'
                        ) from exc
                    entry = self._entry_from_path(shard.key, path)
        except DATA_ERRORS as exc:
            entry = self._quarantine(shard, exc, path=local_path)
        self._entries.append(entry)

    def _quarantine(self, shard, exc, entry=None, *, path=None):
        recovery = self._recovery.for_shard(shard.key)
        if not recovery.best_effort or not recovery.is_data_error(exc):
            raise exc
        entry = replace(entry, status='corrupt') if entry else self._corrupt_entry(shard)
        recovery.event(CorruptEvent.MCAP_SHARD_SKIPPED, exc=exc,
                       detail=str(exc).replace(str(path), shard.key) if path is not None else '')
        return entry

    @staticmethod
    def _corrupt_entry(shard):
        return ShardEntry(shard.key, shard.size, None, None, False, False, (), None,
                          None, 0, status='corrupt')

    def index_local_shard(self, key: str, path: Path) -> None:
        """Index a local MCAP, scanning its recoverable prefix when necessary."""
        self._require_open()
        path = Path(path)
        shard = ShardRef(key, path.stat().st_size)
        try:
            if shard.size == 0:
                raise RecordingCorruption('empty MCAP shard')
            entry = self._entry_from_path(key, path, require_index=self._require_index)
        except DATA_ERRORS as exc:
            entry = self._quarantine(shard, exc, path=path)
        self._entries.append(entry)

    def _entry_from_provider(self, shard: ShardRef, provider: ShardProvider) -> ShardEntry:
        with io.BufferedReader(_ShardReaderIO(provider, shard)) as file:
            idx = _FileIndex(file, label=shard.key, require_index=True)
            rows = []
            try:
                if ROTATION_METADATA in (idx.metadata_names or ()):
                    file.seek(0)
                    indexed_reader = make_reader(file)
                    if indexed_reader.get_summary() is None:
                        raise SummaryUnavailableError(
                            f'{shard.key}: no MCAP summary for metadata lookup'
                        )
                    rows = [
                        m.metadata
                        for m in indexed_reader.iter_metadata()
                        if m.name == ROTATION_METADATA
                    ]
            except SummaryUnavailableError:
                raise
            except DATA_ERRORS as exc:
                entry = self._entry(shard.key, shard.size, idx, ())
                return self._quarantine(shard, exc, entry)
            return self._entry(
                shard.key,
                shard.size,
                idx,
                rows,
            )

    def _entry_from_path(self, key: str, path: Path, *, require_index=False) -> ShardEntry:
        path = Path(path)
        idx = _FileIndex(path, require_index=require_index,
                         recovery=self._recovery.for_shard(key))
        rows = []
        try:
            if idx.metadata_names is None or ROTATION_METADATA in idx.metadata_names:
                if idx.truncated:
                    rows = [
                        m.metadata for m in _linear_metadata(path) if m.name == ROTATION_METADATA
                    ]
                else:
                    with path.open('rb') as file:
                        rows = [
                            m.metadata
                            for m in make_reader(file).iter_metadata()
                            if m.name == ROTATION_METADATA
                        ]
        except DATA_ERRORS as exc:
            shard = ShardRef(key, path.stat().st_size)
            entry = self._entry(key, shard.size, idx, ())
            return self._quarantine(shard, exc, entry, path=path)
        return self._entry(key, path.stat().st_size, idx, rows)

    def _entry(
        self,
        key: str,
        size: int,
        idx: _FileIndex,
        rows: Sequence[Mapping[str, str]],
    ) -> ShardEntry:
        topics = tuple(TopicInfo(t, s, n) for t, s, n in idx.topics())
        rotation_error = None
        try:
            rotation = _rotation_from_metadata(rows, key)
        except ValueError as exc:
            rotation_error = RecordingCorruption(str(exc))
            if not self._recovery.best_effort:
                raise rotation_error from exc
            rotation = None
        entry = ShardEntry(
            key,
            size,
            idx.start_ns,
            idx.end_ns,
            idx.chunk_indexed,
            idx.truncated,
            topics,
            idx.metadata_names,
            idx.index_source,
            sum(idx.counts.values()),
            ShardRotation(*rotation) if rotation else None,
        )
        if rotation_error is not None:
            return self._quarantine(ShardRef(key, size), rotation_error, entry)
        if self._recovery.best_effort and idx.truncated and not idx.counts:
            return self._quarantine(
                ShardRef(key, size), RecordingReadError(key, 'no recoverable messages'), entry)
        if self._recovery.best_effort and idx.missing_schema:
            return self._quarantine(
                ShardRef(key, size),
                RecordingCorruption(f'{key}: channel references an undefined schema'),
                entry,
            )
        return entry

    def build(self) -> ShardCatalog:
        catalog = ShardCatalog(1, _ordered(self._entries))
        self._built = True
        return catalog


class OnDemandSession:
    """Sequential decoded sampling and indexed windows over provider-pinned shards.

    Catalog inventory never pins local paths. Metadata/calibration load one healthy
    part lazily; pixel sampling pins one part at a time; sparse queries pin only
    the parts intersecting their half-open window. Closing generators releases pins.
    """

    def __init__(
        self,
        catalog: ShardCatalog,
        provider: ShardProvider,
        *,
        device: str | None = None,
        reorder_ns: int = 50_000_000,
        topic_mode: str = 'auto',
        sidecars: Sequence[Path | str] = (),
        require_index: bool = False,
        best_effort: bool = False,
        on_event=None,
    ):
        self._recovery = ReadRecovery(best_effort=best_effort, on_event=on_event)
        self._corrupt: set[str] = set()
        if sidecars:
            raise UnsupportedOperationError('OnDemandSession does not support sidecars')
        if not catalog.shards:
            raise ValueError('OnDemandSession: no MCAP shards in catalog')
        if topic_mode not in ('auto', 'preserve'):
            raise ValueError("topic_mode must be 'auto' or 'preserve'")
        if topic_mode == 'preserve' and device is not None:
            raise ValueError("topic_mode='preserve' cannot filter a device")
        for entry in catalog.shards:
            exc = None
            if entry.status == 'corrupt' or entry.size == 0:
                exc = RecordingCorruption('catalog marks shard corrupt or empty')
            elif require_index and (
                entry.index_source != IndexSource.MCAP_SUMMARY or entry.truncated
            ):
                exc = SummaryUnavailableError(f'{entry.key}: no MCAP summary for strict session')
            if exc is not None:
                if not best_effort:
                    raise exc
                self._skip(entry, exc)
        if len(self._corrupt) == len(catalog.shards):
            raise RecordingReadError('', 'no readable MCAP shards in catalog')
        self.catalog, self._provider = catalog, provider
        self._entries = {entry.key: entry for entry in catalog.shards}
        devices = {
            d
            for e in catalog.shards
            if e.key not in self._corrupt
            and (d := _detect_device(t.topic for t in e.topic_info)) is not None
        }
        if topic_mode == 'preserve':
            self._device = None
        elif device is not None:
            self._device = device
        else:
            self._device = next(iter(devices)) if len(devices) == 1 else None
        self._reorder_ns = reorder_ns
        self._require_index = require_index
        self._initial_metadata: SessionMeta | None = None
        self._calibration: Calibration | None = None
        self._cadence: dict[str, KeyframeCadence | None] = {}
        self._sparse_stats: dict[str, int] = {}

    @classmethod
    def open(cls, catalog_path: Path | str, provider: ShardProvider, **kwargs) -> OnDemandSession:
        catalog = ShardCatalog.from_json(json.loads(Path(catalog_path).read_text()))
        return cls(catalog, provider, **kwargs)

    def _skip(self, entry, exc, *, path=None):
        self._corrupt.add(entry.key)
        self._recovery.for_shard(entry.key).event(
            CorruptEvent.MCAP_SHARD_SKIPPED, exc=exc,
            detail=str(exc).replace(str(path), entry.key) if path is not None else '',
        )

    def _forward(self, source, event):
        if not isinstance(event, ShardBoundary):
            logical = CorruptEvent()
            logical.CopyFrom(event)
            logical.part = (source.get(event.part, event.part)
                             if isinstance(source, dict) else source)
            self._recovery.notify(logical)

    def _local(self, paths, *, require_index=None, source=None):
        paths = [Path(path) for path in paths]
        if isinstance(source, dict):
            keys = _logical_shard_keys([paths])
            source = {keys[path]: source[str(path)] for path in paths}
        return Session(
            paths,
            device=self.device,
            reorder_ns=self._reorder_ns,
            topic_mode='preserve' if self.device is None else 'auto',
            require_index=self._require_index if require_index is None else require_index,
            best_effort=False,
            on_event=(lambda event: self._forward(source, event)) if source is not None else None,
        )

    @property
    def device(self) -> str | None:
        return self._device

    def topics(self) -> list[TopicInfo]:
        agg = {}
        for entry in self.catalog.shards:
            if entry.key in self._corrupt:
                continue
            for row in entry.topic_info:
                topic = strip_device_topic_prefix(row.topic, self.device)
                if topic is not None:
                    schema, count = agg.get(topic, (row.schema_name, 0))
                    agg[topic] = (row.schema_name or schema, count + row.message_count)
        return [TopicInfo(t, s, n) for t, (s, n) in sorted(agg.items())]

    def stream_summaries(self) -> list[StreamSummary]:
        return [
            StreamSummary(
                0,
                tuple(
                    FileSummary(
                        path=e.key,
                        size=e.size,
                        status=('corrupt' if e.key in self._corrupt
                                else 'truncated' if e.truncated else 'ok'),
                        messages=e.messages,
                        start_ns=e.start_ns,
                        end_ns=e.end_ns,
                        metadata_names=e.metadata_names,
                        index_source=e.index_source, key=e.key,
                        recording_id=e.rotation.recording_id if e.rotation else None,
                        part_index=e.rotation.part_index if e.rotation else None,
                    )
                    for e in self.catalog.shards
                ),
            )
        ]

    def _load_initial(self):
        if self._initial_metadata is not None:
            return
        entries = sorted(self._matching(), key=lambda e: e.truncated)
        declared = {topic.topic for entry in self.catalog.shards for topic in entry.topic_info
                    if _is_calibration_topic(topic.topic, topic.schema_name)}
        covered: set[str] = set()
        declared_capture = any(CAPTURE_METADATA in (entry.metadata_names or ())
                               for entry in self.catalog.shards)
        capture_names_known = all(entry.metadata_names is not None
                                  for entry in self.catalog.shards)
        metadata = calibration = None
        recording = None
        device = self.device
        for index, entry in enumerate(entries):
            entry_recording = entry.rotation.recording_id if entry.rotation else None
            entry_device = _detect_device(t.topic for t in entry.topic_info)
            if metadata is not None and entry_recording != recording:
                continue
            if device is not None and entry_device is not None and entry_device != device:
                continue
            path = None
            try:
                with _ProviderAcquire(self._provider, entry.ref, self._recovery) as path:
                    session = self._local([path], source=entry.key)
                    candidate_meta = session.metadata
                    candidate_covered: set[str] = set()
                    if self._recovery.best_effort:
                        records = list(session._iter_calib(session._calib_topics()))
                        for schema, topic, proto in records:
                            canon = strip_device_topic_prefix(topic, session.device)
                            if canon is not None:
                                _validate_calib_record(schema, canon, proto)
                        candidate_calib = session._read_calibration(records)
                        candidate_covered = {topic for _schema, topic, _proto in records}
                    else:
                        candidate_calib = session.calibration
            except DATA_ERRORS as exc:
                if not self._recovery.best_effort or not self._recovery.is_data_error(exc):
                    raise
                self._skip(entry, exc, path=path)
                continue
            new_topics = candidate_covered - covered
            filled_capture = bool(candidate_meta.capture and
                                  (metadata is None or not metadata.capture))
            if metadata is None:
                metadata, calibration = candidate_meta, candidate_calib
                recording, device = entry_recording, candidate_meta.device or entry_device or device
            else:
                if (metadata.capture.get('id') and candidate_meta.capture.get('id')
                        and metadata.capture['id'] != candidate_meta.capture['id']):
                    continue
                metadata = replace(metadata, capture={**candidate_meta.capture, **metadata.capture})
                updates = {f.name: getattr(candidate_calib, f.name)
                           for f in fields(calibration) if f.name != 'cams'
                           and getattr(calibration, f.name) is None}
                calibration = replace(calibration, **updates,
                                      cams={**candidate_calib.cams, **calibration.cams})
            covered.update(candidate_covered)
            if index and (filled_capture or new_topics):
                self._recovery.for_shard(entry.key).event(CorruptEvent.METADATA_FALLBACK)
            if not self._recovery.best_effort or (
                covered == declared and (metadata.capture or (
                    capture_names_known and not declared_capture))
            ):
                break
        if metadata is None:
            raise RecordingReadError('', 'no readable metadata candidates in recording')
        if self._recovery.best_effort:
            if declared_capture and not metadata.capture:
                raise RecordingReadError('', 'declared capture metadata is unavailable')
            if covered != declared:
                missing = sorted(declared - covered)
                raise RecordingReadError(
                    '', f'declared calibration topics are unavailable: {missing}')
        self._initial_metadata, self._calibration = metadata, calibration

    @property
    def metadata(self) -> SessionMeta:
        self._load_initial()
        starts = [e.start_ns for e in self._matching() if e.start_ns is not None]
        ends = [e.end_ns for e in self._matching() if e.end_ns is not None]
        return replace(
            self._initial_metadata,
            device=self.device,
            start_ns=min(starts) if starts else None,
            end_ns=max(ends) if ends else None,
        )

    @property
    def calibration(self) -> Calibration:
        self._load_initial()
        return self._calibration

    def _require_video_topic(self, topic):
        info = next((t for t in self.topics() if t.topic == topic), None)
        if info is None or info.schema_name != VIDEO_SCHEMA:
            raise ValueError(f'{topic!r} is not a video topic in this session')

    def _matching(self, topic=None, start_ns=None, end_ns=None):
        for entry in self.catalog.shards:
            if entry.key in self._corrupt:
                continue
            if start_ns is not None and entry.end_ns is not None and entry.end_ns < start_ns:
                continue
            if end_ns is not None and entry.start_ns is not None and entry.start_ns >= end_ns:
                continue
            if topic is not None and not any(
                t.schema_name == VIDEO_SCHEMA
                and strip_device_topic_prefix(t.topic, self.device) == topic
                for t in entry.topic_info
            ):
                continue
            yield entry

    def keyframe_cadence(self, topic: str) -> KeyframeCadence | None:
        self._require_video_topic(topic)
        if topic not in self._cadence:
            cadence = None
            for entry in self._matching(topic):
                path = None
                try:
                    with _ProviderAcquire(self._provider, entry.ref, self._recovery) as path:
                        local = self._local([path], source=entry.key)
                        cadence = local._measure_cadence(
                            topic, recovery=self._recovery.for_shard(entry.key))
                except DATA_ERRORS as exc:
                    if not self._recovery.best_effort or not self._recovery.is_data_error(exc):
                        raise
                    self._skip(entry, exc, path=path)
                    continue
                if cadence is not None:
                    break
            self._cadence[topic] = cadence
        return self._cadence[topic]

    def keyframe_stream(
        self,
        topic: str,
        *,
        every_n: int = 1,
        start_ns: int | None = None,
        end_ns: int | None = None,
        gray: bool = False,
        gpu: bool = False,
        attach_exposure: bool = True,
    ) -> Iterator[Frame]:
        if every_n < 1:
            raise ValueError(f'keyframe_stream: every_n must be >= 1, got {every_n}')
        self._require_video_topic(topic)
        return self._keyframe_frames(topic, every_n, start_ns, end_ns, gray, gpu, attach_exposure)

    def _keyframe_frames(self, topic, every_n, start_ns, end_ns, gray, gpu, attach_exposure):
        progress = _KeyframeProgress()
        attempted = completed = False
        for entry in self._matching(topic, start_ns, end_ns):
            attempted = True
            recovery = self._recovery.for_shard(entry.key)
            child_recovery = recovery.for_shard(entry.key)
            child_recovery.on_event = lambda event, source=entry.key: self._forward(source, event)
            snapshot = progress.seen, progress.aus
            recovery.notify(ShardBoundary(entry.key, 'start'))
            path = None
            try:
                with _ProviderAcquire(self._provider, entry.ref, recovery) as path:
                    session = self._local([path], source=entry.key)
                    yield from session._keyframe_frames(
                        topic,
                        every_n=every_n,
                        start_ns=start_ns,
                        end_ns=end_ns,
                        make_decoders=session._decoder_binder(
                            gray, gpu, 'keyframe_stream', attach_exposure=attach_exposure,
                            recovery=child_recovery,
                        ),
                        progress=progress,
                        recovery=child_recovery,
                    )
            except DATA_ERRORS as exc:
                if not recovery.best_effort or not recovery.is_data_error(exc):
                    raise
                progress.seen, progress.aus = snapshot
                recovery.notify(ShardBoundary(entry.key, 'abort'))
                self._skip(entry, exc, path=path)
                continue
            recovery.notify(ShardBoundary(entry.key, 'complete'))
            completed = True
        if attempted and not completed and self._recovery.best_effort:
            raise RecordingReadError('', 'no readable matching MCAP shards')
        progress.require_keyframes(topic)

    def require_chunk_indexes(self) -> None:
        for entry in self.catalog.shards:
            if entry.key in self._corrupt:
                raise RecordingReadError(entry.key, 'sparse reads cannot skip corrupt shards')
            if not entry.chunk_indexed:
                raise ValueError(f'{entry.key}: sparse reads require MCAP chunk indexes')

    def keyframe_records(
        self,
        topics: Sequence[str],
        *,
        start_ns: int,
        end_ns: int,
    ) -> Iterator[Record]:
        if isinstance(topics, str) or not topics or len(set(topics)) != len(topics):
            raise ValueError('keyframe_records: need distinct video topics')
        if start_ns >= end_ns:
            raise ValueError('keyframe_records: require start_ns < end_ns')
        self.require_chunk_indexes()
        candidates = list(self._matching(start_ns=start_ns, end_ns=end_ns))
        for topic in topics:
            self._require_video_topic(topic)
        entries = [
            e
            for e in candidates
            if any(
                t.schema_name == VIDEO_SCHEMA
                and strip_device_topic_prefix(t.topic, self.device) in topics
                for t in e.topic_info
            )
        ]
        return self._keyframe_records(entries, topics, start_ns, end_ns)

    def _keyframe_records(self, entries, topics, start_ns, end_ns):
        if not entries:
            return
        with ExitStack() as stack:
            paths = [stack.enter_context(_ProviderAcquire(self._provider, e.ref, self._recovery))
                     for e in entries]
            source = {str(path): entry.key for path, entry in zip(paths, entries, strict=True)}
            session = self._local(paths, require_index=True, source=source)
            rows = session.keyframe_records(topics, start_ns=start_ns, end_ns=end_ns)
            try:
                yield from rows
            finally:
                rows.close()
                for key, value in session.sparse_read_stats.items():
                    self._sparse_stats[key] = self._sparse_stats.get(key, 0) + value

    @property
    def sparse_read_stats(self) -> dict[str, int]:
        return dict(self._sparse_stats)

    @contextmanager
    def part_session(self, part: FileSummary, *, require_index: bool = True):
        entry = self._entries[part.path]
        if entry.key in self._corrupt:
            raise RecordingReadError(entry.key, 'cannot open a corrupt shard')
        with _ProviderAcquire(self._provider, entry.ref, self._recovery) as path:
            yield self._local([path], require_index=require_index, source=entry.key)

    def stream(self, *args, **kwargs):
        raise UnsupportedOperationError('OnDemandSession does not support full stream() reads')
