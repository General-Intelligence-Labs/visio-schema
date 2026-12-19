"""Local bounded adapters for mcap 1.4.x; no third-party globals are changed.

The queue, summary collector and topic/index selector are upstream private helpers.
Keep their ordering semantics, but validate references before the selector sees them.
"""

import io
import zlib

from mcap import reader as upstream
from mcap import stream_reader as streaming
from mcap.data_stream import ReadDataStream
from mcap.exceptions import McapError, UnsupportedCompressionError
from mcap.opcode import Opcode
from mcap.records import (
    Attachment,
    Channel,
    Chunk,
    ChunkIndex,
    Footer,
    Header,
    Message,
    Metadata,
    Schema,
)

from .errors import RecordingReadError, recording_parse_errors


class _OuterRecordError(RecordingReadError, McapError):
    """A top-level body may be an incomplete suffix in a truncated recording."""


def _bad(source, offset, declared, remaining, detail="record boundary"):
    raise RecordingReadError(
        f"{source}: offset={offset}, {detail}: declared={declared}, remaining={remaining}"
    )


class _Body(io.BytesIO):
    def __init__(self, data, source, offset):
        super().__init__(data)
        self.size, self.source, self.offset = len(data), source, offset

    def read(self, size=-1):
        remaining = self.size - self.tell()
        if size < 0 or size > remaining:
            _bad(self.source, self.offset + self.tell(), size, remaining)
        return super().read(size)


def _parse(opcode, data, source, offset):
    body = _Body(data, source, offset)
    check = ReadDataStream(body)
    # Array prefixes are not passed to read() by the upstream parsers.
    arrays = {
        Opcode.CHANNEL: (4, 2, 0),
        Opcode.METADATA: (0, 1, 0),
        Opcode.CHUNK_INDEX: (32, 0, 10),
        Opcode.MESSAGE_INDEX: (2, 0, 16),
        Opcode.STATISTICS: (42, 0, 10),
    }
    if opcode in arrays:
        fixed, strings, stride = arrays[opcode]
        check.read(fixed)
        for _ in range(strings):
            check.read_prefixed_string()
        length = check.read4()
        remaining = len(data) - body.tell()
        if length > remaining or (stride and length % stride):
            _bad(source, offset + body.tell(), length, remaining, "array length")
        if not stride:
            entry_offset = offset + body.tell()
            entries = ReadDataStream(_Body(check.read(length), source, entry_offset))
            while entries.count < length:
                entries.read_prefixed_string()
                entries.read_prefixed_string()
    if opcode == Opcode.MESSAGE and len(data) < 22:
        _bad(source, offset, 22, len(data), "Message header")
    body.seek(0)
    parser = streaming.StreamReader(body, skip_magic=True, emit_chunks=True)
    return parser._read_record(opcode, len(data))


def _chunk_records(chunk, source, offset, validate):
    data = chunk.data
    if chunk.compression:
        module = {"zstd": streaming.zstandard, "lz4": streaming.lz4}.get(chunk.compression)
        if module is None:
            raise UnsupportedCompressionError(chunk.compression)
        decode_error = module.ZstdError if chunk.compression == "zstd" else RuntimeError
        args = (
            (chunk.data, chunk.uncompressed_size) if chunk.compression == "zstd" else (chunk.data,)
        )
        # Only the decompressor call translates its decoder-specific corruption exception.
        try:
            data = module.decompress(*args)
        except decode_error as exc:
            raise RecordingReadError(
                f"{source}: offset={offset}, invalid {chunk.compression} chunk"
            ) from exc
    size = len(data)
    if size != chunk.uncompressed_size:
        _bad(source, offset, chunk.uncompressed_size, size, "uncompressed_size")
    if validate and chunk.uncompressed_crc:
        actual = zlib.crc32(data)
        if actual != chunk.uncompressed_crc:
            raise streaming.CRCValidationError(chunk.uncompressed_crc, actual, chunk)
    stream = ReadDataStream(io.BytesIO(data))
    while stream.count < size:
        position = stream.count
        remaining = size - position
        if remaining < 9:
            _bad(source, offset, 9, remaining, f"chunk header at +{position}")
        opcode, length = stream.read1(), stream.read8()
        remaining = size - stream.count
        if length > remaining:
            _bad(source, offset, length, remaining, f"chunk record at +{position}")
        data = stream.read(length)
        if opcode in (Opcode.SCHEMA, Opcode.CHANNEL, Opcode.MESSAGE):
            location = f"{source}: chunk_offset={offset}, uncompressed bytes"
            with recording_parse_errors(f"{location}, record_offset={position}"):
                yield _parse(opcode, data, location, position + 9)


class _Borrowed:
    """Avoid BufferedReader ownership of a caller's RawIOBase."""

    def __init__(self, stream):
        self.stream = stream

    def __getattr__(self, name):
        return getattr(self.stream, name)


class StreamReader(streaming.StreamReader):
    def __init__(
        self,
        input,
        skip_magic=False,
        emit_chunks=False,
        validate_crcs=False,
        record_size_limit=4 * 2**30,
    ):
        super().__init__(
            input if isinstance(input, str) else _Borrowed(input),
            skip_magic,
            True,
            validate_crcs,
            record_size_limit,
        )
        self._expand_chunks = not emit_chunks
        self.source = getattr(self._stream._stream, "name", "<stream>")
        self.offset = 0

    def _read_record(self, opcode, length):
        raw = self._stream._stream
        self.offset = (raw.tell() if raw.seekable() else self._stream.count) - 9
        # Read a physically present body before interpreting any inner lengths.
        data = bytearray()
        while len(data) < length:
            part = self._stream.read(min(length - len(data), 65536))
            data.extend(part)
        if opcode == Opcode.CHUNK:
            with recording_parse_errors(f"{self.source}: chunk_offset={self.offset}"):
                return _parse(opcode, data, self.source, self.offset + 9)
        try:
            return _parse(opcode, data, self.source, self.offset + 9)
        except RecordingReadError as exc:
            # Preserve the legacy prefix recovery of malformed trailing outer
            # records; complete chunks with corrupt inner framing stay fatal.
            raise _OuterRecordError(str(exc)) from exc

    @property
    def records(self):
        for record in super().records:
            if isinstance(record, Chunk) and self._expand_chunks:
                yield from _chunk_records(record, self.source, self.offset, self._validate_crcs)
            else:
                yield record


def _resolve(channels, schemas, message, source, offset):
    if message.channel_id not in channels:
        _bad(source, offset, message.channel_id, len(channels), "missing channel id")
    channel = channels[message.channel_id]
    if channel.schema_id and channel.schema_id not in schemas:
        _bad(source, offset, channel.schema_id, len(schemas), "missing schema id")
    return schemas.get(channel.schema_id), channel, message


class NonSeekingReader(upstream.NonSeekingReader):
    def __init__(
        self, stream, validate_crcs=False, decoder_factories=(), record_size_limit=4 * 2**30
    ):
        upstream.McapReader.__init__(self, decoder_factories)
        self._stream_reader = StreamReader(
            stream, validate_crcs=validate_crcs, record_size_limit=record_size_limit
        )
        self._schemas, self._channels, self._spent = {}, {}, False

    def _iter_messages_internal(self, topics=None, start_time=None, end_time=None):
        self._check_spent()
        reader = self._stream_reader
        for record in reader.records:
            if isinstance(record, Schema):
                self._schemas[record.id] = record
            elif isinstance(record, Channel):
                if record.schema_id and record.schema_id not in self._schemas:
                    _bad(
                        reader.source,
                        reader.offset,
                        record.schema_id,
                        len(self._schemas),
                        "missing schema id",
                    )
                self._channels[record.id] = record
            elif isinstance(record, Message):
                row = _resolve(self._channels, self._schemas, record, reader.source, reader.offset)
                if topics is not None and row[1].topic not in topics:
                    continue
                if start_time is not None and record.log_time < start_time:
                    continue
                if end_time is not None and record.log_time >= end_time:
                    continue
                yield row


class SeekingReader(upstream.SeekingReader):
    def _reader(self, skip_magic=True, emit_chunks=False):
        return StreamReader(
            self._stream,
            skip_magic=skip_magic,
            emit_chunks=emit_chunks,
            validate_crcs=self._validate_crcs,
            record_size_limit=self._record_size_limit,
        )

    def _at(self, offset, expected, length=None):
        source = getattr(self._stream, "name", "<stream>")
        self._stream.seek(0, io.SEEK_END)
        size = self._stream.tell()
        if offset < 8 or offset > size - 9:
            _bad(source, offset, 9, max(0, size - offset), "indexed offset")
        self._stream.seek(offset)
        reader = self._reader()
        # Verify index claims before invoking the corresponding body parser.
        opcode, body_size = reader._stream.read1(), reader._stream.read8()
        if opcode != expected or (length is not None and body_size + 9 != length):
            _bad(source, offset, (opcode, body_size + 9), (expected, length), "indexed record")
        if body_size > size - offset - 9:
            _bad(source, offset, body_size, size - offset - 9, "indexed body")
        self._stream.seek(offset)
        return next(self._reader(emit_chunks=True).records)

    def get_header(self):
        self._stream.seek(0)
        header = next(self._reader(skip_magic=False).records)
        if not isinstance(header, Header):
            raise McapError(f"expected header, got {type(header)}")
        return header

    def get_summary(self):
        try:
            return self._read_summary()
        except _OuterRecordError:
            raise
        except RecordingReadError as exc:
            # An unreadable footer/summary still permits the Session's existing
            # local prefix scan. This does not make corrupt data chunks recoverable.
            raise _OuterRecordError(str(exc)) from exc

    def _read_summary(self):
        if self._summary is not None:
            return self._summary
        self._stream.seek(-(upstream.FOOTER_SIZE + streaming.MAGIC_SIZE), io.SEEK_END)
        footer = self._at(self._stream.tell(), Opcode.FOOTER, upstream.FOOTER_SIZE)
        if not isinstance(footer, Footer):
            raise McapError(f"expected footer, got {type(footer)}")
        if not footer.summary_start:
            return None
        self._stream.seek(0, io.SEEK_END)
        size = self._stream.tell()
        if not 8 <= footer.summary_start <= size - upstream.FOOTER_SIZE - streaming.MAGIC_SIZE:
            _bad(
                getattr(self._stream, "name", "<stream>"),
                footer.summary_start,
                footer.summary_start,
                size,
                "summary offset",
            )
        self._stream.seek(footer.summary_start)
        self._summary = upstream._read_summary_from_stream_reader(
            self._reader(emit_chunks=True)
        )
        return self._summary

    def iter_messages(
        self, topics=None, start_time=None, end_time=None, log_time_order=True, reverse=False
    ):
        if isinstance(topics, str):
            topics = [topics]
        summary = self.get_summary()
        if summary is None or not summary.chunk_indexes:
            self._stream.seek(0)
            yield from NonSeekingReader(
                self._stream, self._validate_crcs, self._decoder_factories, self._record_size_limit
            ).iter_messages(topics, start_time, end_time, log_time_order, reverse)
            return
        source = getattr(self._stream, "name", "<stream>")
        for channel in summary.channels.values():
            if channel.schema_id and channel.schema_id not in summary.schemas:
                _bad(source, 0, channel.schema_id, len(summary.schemas), "missing schema id")
        for index in summary.chunk_indexes:
            for channel_id in index.message_index_offsets:
                if channel_id not in summary.channels:
                    _bad(
                        source,
                        index.chunk_start_offset,
                        channel_id,
                        len(summary.channels),
                        "missing indexed channel id",
                    )
        queue = upstream.make_message_queue(log_time_order=log_time_order, reverse=reverse)
        for index in upstream._chunks_matching_topics(summary, topics, start_time, end_time):
            queue.push(index)
        while queue:
            item = queue.pop()
            if not isinstance(item, ChunkIndex):
                yield item[0]
                continue
            # emit_chunks prevents expansion before index/outer-record validation.
            chunk = self._at(item.chunk_start_offset, Opcode.CHUNK, item.chunk_length)
            for position, record in enumerate(
                _chunk_records(chunk, source, item.chunk_start_offset, self._validate_crcs)
            ):
                if not isinstance(record, Message):
                    continue
                row = _resolve(
                    summary.channels, summary.schemas, record, source, item.chunk_start_offset
                )
                if topics is not None and row[1].topic not in topics:
                    continue
                if start_time is not None and record.log_time < start_time:
                    continue
                if end_time is not None and record.log_time >= end_time:
                    continue
                queue.push((row, item.chunk_start_offset, position))

    def _iter_indexed(self, attr, expected, cls, fallback):
        summary = self.get_summary()
        if summary is None:
            self._stream.seek(0)
            linear = NonSeekingReader(
                self._stream, self._validate_crcs, self._decoder_factories, self._record_size_limit
            )
            yield from getattr(linear, fallback)()
        else:
            for index in getattr(summary, attr):
                record = self._at(index.offset, expected, index.length)
                if not isinstance(record, cls):
                    raise McapError(f"expected {cls.__name__}, got {type(record)}")
                yield record

    def iter_metadata(self):
        yield from self._iter_indexed(
            "metadata_indexes", Opcode.METADATA, Metadata, "iter_metadata"
        )

    def iter_attachments(self):
        yield from self._iter_indexed(
            "attachment_indexes", Opcode.ATTACHMENT, Attachment, "iter_attachments"
        )


def make_reader(stream, validate_crcs=False, decoder_factories=()):
    cls = SeekingReader if stream.seekable() else NonSeekingReader
    return cls(stream, validate_crcs=validate_crcs, decoder_factories=decoder_factories)
