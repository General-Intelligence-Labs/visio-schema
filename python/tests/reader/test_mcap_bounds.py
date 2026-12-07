"""Exercise bounded parsing with actual record bytes, not mocked record objects."""

import gc
import io
import struct

import pytest
from mcap import reader as upstream
from mcap import stream_reader as streaming
from mcap.data_stream import RecordBuilder
from mcap.exceptions import DecoderNotFoundError, McapError, UnsupportedCompressionError
from mcap.opcode import Opcode
from mcap.records import Channel, Chunk, DataEnd, Footer, Header, Message, Schema
from mcap.writer import CompressionType, Writer

from visio_schema.reader import _mcap
from visio_schema.reader.errors import RecordingReadError

MAGIC = b"\x89MCAP0\r\n"


def wire(record):
    builder = RecordBuilder()
    record.write(builder)
    return builder.end()


def frame(opcode, body):
    return struct.pack("<BQ", opcode, len(body)) + body


def message(channel=1, time=10):
    return Message(channel_id=channel, sequence=0, log_time=time, publish_time=time, data=b"ok")


def chunk(data, **changes):
    fields = dict(
        compression="",
        data=data,
        message_start_time=0,
        message_end_time=100,
        uncompressed_crc=0,
        uncompressed_size=len(data),
    )
    fields.update(changes)
    return wire(Chunk(**fields))


def linear(*records):
    return (
        MAGIC
        + wire(Header("", "test"))
        + b"".join(records)
        + wire(DataEnd(0))
        + wire(Footer(0, 0, 0))
        + MAGIC
    )


def channel(schema=0):
    return wire(Channel(id=1, schema_id=schema, topic="a", message_encoding="raw", metadata={}))


def recording():
    out = io.BytesIO()
    writer = Writer(out, compression=CompressionType.NONE, chunk_size=80, enable_crcs=True)
    writer.start()
    schema = writer.register_schema("test", "raw", b"schema")
    a = writer.register_channel("a", "raw", schema)
    b = writer.register_channel("b", "raw", 0)
    for timestamp, cid in [(30, a), (10, b), (10, a), (40, b), (20, a)]:
        writer.add_message(cid, timestamp, str(timestamp).encode(), timestamp)
    writer.add_metadata("meta", {"key": "value"})
    writer.add_attachment(0, 0, "att", "text/plain", b"contents")
    writer.finish()
    return out.getvalue()


def offsets(data):
    offset = 8
    while offset < len(data) - 8:
        opcode, length = struct.unpack_from("<BQ", data, offset)
        yield offset, opcode, length
        offset += 9 + length


@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize(
    "kwargs",
    [
        dict(),
        dict(topics="a"),
        dict(topics=["a", "b"], start_time=10, end_time=30),
        dict(reverse=True),
        dict(log_time_order=False),
        dict(log_time_order=False, reverse=True),
    ],
)
def test_order_topic_and_window_parity(indexed, kwargs):
    data = recording()
    cls = _mcap.make_reader if indexed else _mcap.NonSeekingReader
    original = upstream.make_reader if indexed else upstream.NonSeekingReader
    if indexed and kwargs == dict(log_time_order=False, reverse=True):
        for factory in (cls, original):
            with pytest.raises(ValueError, match="reverse is only valid"):
                list(factory(io.BytesIO(data)).iter_messages(**kwargs))
    else:
        assert list(cls(io.BytesIO(data)).iter_messages(**kwargs)) == list(
            original(io.BytesIO(data)).iter_messages(**kwargs)
        )


def test_summary_header_metadata_and_attachments_parity():
    data = recording()
    safe, original = _mcap.make_reader(io.BytesIO(data)), upstream.make_reader(io.BytesIO(data))
    assert safe.get_header() == original.get_header()
    assert vars(safe.get_summary()) == vars(original.get_summary())
    assert list(safe.iter_metadata()) == list(original.iter_metadata())
    assert list(safe.iter_attachments()) == list(original.iter_attachments())


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("records", [lambda: wire(message(99)), lambda: channel(99)])
def test_linear_missing_references(records, wrapped):
    data = records()
    data = linear(chunk(data) if wrapped else data)
    with pytest.raises(RecordingReadError, match="missing.*id"):
        list(_mcap.NonSeekingReader(io.BytesIO(data)).iter_messages())


@pytest.mark.parametrize("kind", ["length", "header", "short-message", "size"])
def test_chunk_boundaries(kind):
    inner = {
        "length": struct.pack("<BQ", Opcode.MESSAGE, 2**63),
        "header": b"\x05",
        "short-message": frame(Opcode.MESSAGE, b"short"),
        "size": wire(message()),
    }[kind]
    changes = {"uncompressed_size": len(inner) + 1} if kind == "size" else {}
    with pytest.raises(RecordingReadError, match="declared=.*remaining="):
        list(_mcap.StreamReader(io.BytesIO(linear(chunk(inner, **changes)))).records)


@pytest.mark.parametrize("field", ["compression", "data", "utf8"])
def test_outer_chunk_length_fields(field):
    body = bytearray(chunk(b"")[9:])
    if field == "compression":
        struct.pack_into("<I", body, 28, 2**32 - 1)
    elif field == "data":
        struct.pack_into("<Q", body, 32, 2**64 - 1)
    else:
        body = body[:28] + struct.pack("<I", 1) + b"\xff" + struct.pack("<Q", 0)
    with pytest.raises(RecordingReadError):
        list(_mcap.StreamReader(io.BytesIO(linear(frame(Opcode.CHUNK, body)))).records)


@pytest.mark.parametrize(
    "opcode,body",
    [
        (Opcode.HEADER, struct.pack("<I", 2**32 - 1)),
        (Opcode.SCHEMA, struct.pack("<HIII", 1, 0, 0, 2**32 - 1)),
        (Opcode.CHANNEL, struct.pack("<HHIII", 1, 0, 0, 0, 2**32 - 1)),
        (Opcode.MESSAGE_INDEX, struct.pack("<HI", 1, 2**32 - 1)),
        (Opcode.CHUNK_INDEX, bytes(32) + struct.pack("<I", 2**32 - 1)),
        (Opcode.STATISTICS, bytes(42) + struct.pack("<I", 2**32 - 1)),
        (Opcode.METADATA, struct.pack("<II", 0, 2**32 - 1)),
        # A string pair may not consume bytes outside its array, even inside the record.
        (Opcode.METADATA, struct.pack("<III", 0, 4, 4) + b"extra bytes"),
    ],
)
def test_string_and_array_bounds(opcode, body):
    with pytest.raises(RecordingReadError):
        list(_mcap.StreamReader(io.BytesIO(linear(frame(opcode, body)))).records)


@pytest.mark.parametrize(
    "kind", ["inner-length", "data-length", "channel", "schema", "offset", "opcode", "outer-length"]
)
def test_indexed_corruption(kind):
    data = bytearray(recording())
    rows = list(offsets(data))
    off, _, length = next(row for row in rows if row[1] == Opcode.CHUNK)
    if kind in ("inner-length", "channel"):
        start = off + 9 + 40
        while start < off + 9 + length:
            opcode, size = struct.unpack_from("<BQ", data, start)
            if opcode == Opcode.MESSAGE:
                struct.pack_into(
                    "<Q" if kind == "inner-length" else "<H",
                    data,
                    start + (1 if kind == "inner-length" else 9),
                    2**63 if kind == "inner-length" else 999,
                )
                break
            start += 9 + size
        else:
            pytest.fail("first chunk must have a message")
    elif kind == "data-length":
        struct.pack_into("<Q", data, off + 9 + 32, 2**64 - 1)
    elif kind == "schema":
        chan, _, _ = next(row for row in rows if row[1] == Opcode.CHANNEL)
        struct.pack_into("<H", data, chan + 9 + 2, 999)
    elif kind == "offset":
        idx, _, _ = next(row for row in rows if row[1] == Opcode.CHUNK_INDEX)
        struct.pack_into("<Q", data, idx + 9 + 16, len(data) + 1)
    elif kind == "opcode":
        data[off] = Opcode.METADATA
    else:
        struct.pack_into("<Q", data, off + 1, length + 1)
    with pytest.raises(RecordingReadError):
        list(_mcap.make_reader(io.BytesIO(data)).iter_messages())


@pytest.mark.parametrize("bad_field", ["compression", "channel"])
def test_truncated_file_keeps_complete_chunk_utf8_corruption_fatal(tmp_path, bad_field):
    from visio_schema.reader import Session

    if bad_field == "compression":
        body = chunk(b"")[9:]
        body = body[:28] + struct.pack("<I", 1) + b"\xff" + struct.pack("<Q", 0)
        damaged = frame(Opcode.CHUNK, body)
    else:
        body = struct.pack("<HHI", 2, 0, 1) + b"\xff"
        body += struct.pack("<I", 3) + b"raw" + struct.pack("<I", 0)
        damaged = chunk(frame(Opcode.CHANNEL, body))
    path = tmp_path / "broken-tail.mcap"
    path.write_bytes(
        MAGIC + wire(Header("", "test")) + chunk(channel() + wire(message())) + damaged
    )
    with pytest.raises(RecordingReadError, match="UnicodeDecodeError"):
        Session.open(path)


def test_unknown_bounded_opcode_is_skipped():
    data = linear(channel(), chunk(frame(0x80, b"unknown") + wire(message())))
    assert len(list(_mcap.NonSeekingReader(io.BytesIO(data)).iter_messages())) == 1


@pytest.mark.parametrize(
    "data", [MAGIC + b"\x01", MAGIC + struct.pack("<BQ", Opcode.HEADER, 100) + b"short"]
)
def test_outer_truncation_stays_standard(data):
    with pytest.raises((McapError, struct.error)):
        list(_mcap.StreamReader(io.BytesIO(data)).records)


def test_bounds_checked_before_parser_read_allocation(monkeypatch):
    requests = []
    original = _mcap._Body.read

    def checked(self, size=-1):
        requests.append(size)
        return original(self, size)

    monkeypatch.setattr(_mcap._Body, "read", checked)
    body = chunk(b"")[9 : 32 + 9] + struct.pack("<Q", 2**64 - 1)
    with pytest.raises(RecordingReadError):
        list(_mcap.StreamReader(io.BytesIO(linear(frame(Opcode.CHUNK, body)))).records)
    assert 2**64 - 1 in requests
    # Reaching BytesIO.read with that integer would instead raise OverflowError.


@pytest.mark.parametrize("error", [MemoryError, OSError, OverflowError, KeyError])
def test_technical_parser_errors_escape(monkeypatch, error):
    def fail(*args):
        raise error("technical")

    monkeypatch.setattr(Schema, "read", fail)
    schema = wire(Schema(id=1, name="test", encoding="raw", data=b""))
    with pytest.raises(error, match="technical"):
        list(_mcap.StreamReader(io.BytesIO(linear(schema))).records)


@pytest.mark.parametrize("error", [MemoryError, OSError])
def test_io_errors_escape(error):
    class Broken(io.BytesIO):
        def read(self, length=-1):
            raise error("read failed")

    with pytest.raises(error, match="read failed"):
        list(_mcap.StreamReader(Broken()).records)


@pytest.mark.parametrize("error", [MemoryError, OSError])
def test_decompress_resource_errors_escape(monkeypatch, error):
    def fail(*args, **kwargs):
        raise error("decoder resource")

    monkeypatch.setattr(streaming.zstandard, "decompress", fail)
    with pytest.raises(error, match="decoder resource"):
        list(_mcap.StreamReader(io.BytesIO(linear(chunk(b"", compression="zstd")))).records)


@pytest.mark.parametrize("indexed", [False, True])
def test_crc_opt_in(indexed):
    data = bytearray(recording())
    offset, _, _ = next(row for row in offsets(data) if row[1] == Opcode.CHUNK)
    struct.pack_into("<I", data, offset + 9 + 24, 12345)
    cls = _mcap.make_reader if indexed else _mcap.NonSeekingReader
    assert list(cls(io.BytesIO(data)).iter_messages())
    with pytest.raises(streaming.CRCValidationError):
        list(cls(io.BytesIO(data), validate_crcs=True).iter_messages())


def test_missing_compression_and_decoder_stay_technical(monkeypatch):
    monkeypatch.setattr(streaming, "zstandard", None)
    data = linear(chunk(b"", compression="zstd"))
    with pytest.raises(UnsupportedCompressionError):
        list(_mcap.StreamReader(io.BytesIO(data)).records)
    with pytest.raises(DecoderNotFoundError):
        list(_mcap.make_reader(io.BytesIO(recording())).iter_decoded_messages())


def test_borrowed_raw_stream_is_not_closed():
    class Raw(io.RawIOBase):
        def __init__(self):
            super().__init__()
            self.inner = io.BytesIO(linear(channel(), wire(message())))

        def read(self, size=-1):
            return self.inner.read(size)

        def readable(self):
            return True

    stream = Raw()
    reader = _mcap.NonSeekingReader(stream)
    assert list(reader.iter_messages())
    del reader
    gc.collect()
    assert not stream.closed


@pytest.mark.parametrize("compression", ["zstd", "lz4"])
def test_actual_compressed_corruption(compression):
    with pytest.raises(RecordingReadError, match=f"invalid {compression} chunk") as error:
        list(
            _mcap.StreamReader(
                io.BytesIO(linear(chunk(b"bad compressed bytes", compression=compression)))
            ).records
        )
    assert error.value.__cause__ is not None


@pytest.mark.parametrize("compression", [CompressionType.ZSTD, CompressionType.LZ4])
@pytest.mark.parametrize("indexed", [False, True])
def test_actual_compressed_parity(compression, indexed):
    out = io.BytesIO()
    writer = Writer(out, compression=compression)
    writer.start()
    cid = writer.register_channel("a", "raw", 0)
    writer.add_message(cid, 10, b"data", 10)
    writer.finish()
    factory = _mcap.make_reader if indexed else _mcap.NonSeekingReader
    original = upstream.make_reader if indexed else upstream.NonSeekingReader
    assert list(factory(io.BytesIO(out.getvalue()), validate_crcs=True).iter_messages()) == list(
        original(io.BytesIO(out.getvalue()), validate_crcs=True).iter_messages()
    )


def test_nonseekable_make_reader_and_source_diagnostics():
    class Pipe(io.BytesIO):
        name = "broken.mcap"

        def seekable(self):
            return False

    stream = Pipe(linear(channel(), chunk(struct.pack("<BQ", Opcode.MESSAGE, 2**63))))
    reader = _mcap.make_reader(stream)
    assert isinstance(reader, _mcap.NonSeekingReader)
    with pytest.raises(RecordingReadError, match=r"broken.mcap: offset=\d+.*declared=.*remaining="):
        list(reader.iter_messages())


def test_outer_truncation_does_not_request_declared_allocation():
    class Probe(io.BytesIO):
        maximum = 0

        def read(self, size=-1):
            self.maximum = max(self.maximum, size)
            return super().read(size)

    stream = Probe(MAGIC + struct.pack("<BQ", Opcode.CHUNK, 2**31) + b"short")
    with pytest.raises(McapError):
        list(_mcap.StreamReader(stream).records)
    assert stream.maximum <= 65536


@pytest.mark.parametrize(
    "access", ["get_header", "get_summary", "iter_metadata", "iter_attachments"]
)
def test_indexed_nonmessage_fields_are_bounded(access):
    data = bytearray(recording())
    rows = list(offsets(data))
    if access == "get_header":
        target, position = Opcode.HEADER, 0
    elif access == "get_summary":
        target, position = Opcode.CHANNEL, 4
    elif access == "iter_metadata":
        target, position = Opcode.METADATA, 0
    else:
        target, position = Opcode.ATTACHMENT, 16
    offset, _, _ = next(row for row in rows if row[1] == target)
    struct.pack_into("<I", data, offset + 9 + position, 2**32 - 1)
    with pytest.raises(RecordingReadError):
        result = getattr(_mcap.make_reader(io.BytesIO(data)), access)()
        if access.startswith("iter_"):
            list(result)


def test_data_section_crc_remains_opt_in():
    out = io.BytesIO()
    writer = Writer(out, compression=CompressionType.NONE, enable_data_crcs=True)
    writer.start()
    cid = writer.register_channel("a", "raw", 0)
    writer.add_message(cid, 10, b"data", 10)
    writer.finish()
    data = bytearray(out.getvalue())
    offset, _, _ = next(row for row in offsets(data) if row[1] == Opcode.DATA_END)
    struct.pack_into("<I", data, offset + 9, 123)
    assert list(_mcap.NonSeekingReader(io.BytesIO(data)).iter_messages())
    with pytest.raises(streaming.CRCValidationError):
        list(_mcap.NonSeekingReader(io.BytesIO(data), validate_crcs=True).iter_messages())
