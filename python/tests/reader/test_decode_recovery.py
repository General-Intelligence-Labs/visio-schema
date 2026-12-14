"""Trusted-message recovery keeps per-topic GOP state and coordinator callbacks."""
from __future__ import annotations

import sys
import threading
from types import SimpleNamespace

import av
import numpy as np
import pytest
from _helpers import FRAME_DT, T0, VIDEO, encode_h265, indexed_frames
from google.protobuf.message import DecodeError

from visio_schema import message_class
from visio_schema.reader._decode import HevcDecoder, VideoBitstreamError, VideoCodecError
from visio_schema.reader._gpu_decode import NvDecoder
from visio_schema.reader.adapters import AdapterContext, build_adapter
from visio_schema.reader.errors import ReadRecovery
from visio_schema.reader.rows import DecodePool, _reorder, cpu_video_decoders
from visio_schema.v1.corrupt_event_pb2 import CorruptEvent as E


def _payloads(n=9, keyint=3):
    video = message_class(VIDEO)
    return [video(format="h265", frame_id="camera", data=au).SerializeToString()
            for au in encode_h265(indexed_frames(n), keyint=keyint)]


def _decode(payloads, recovery, *, parallel=False, state=None,
            topics=None, timestamps=None, sequences=None, reorder_ns=0):
    pool = DecodePool() if parallel else None
    ctx = AdapterContext(
        make_decoders=lambda proto: cpu_video_decoders(
            proto, state=state, pool=pool, recovery=recovery),
        message_class_for=message_class,
        recovery=recovery,
    )
    adapter = build_adapter(VIDEO, ctx)

    def triples():
        for i, payload in enumerate(payloads):
            recovery.message_sequence = None if sequences is None else sequences[i]
            topic = "/cam" if topics is None else topics[i]
            t_ns = T0 + i * FRAME_DT if timestamps is None else timestamps[i]
            yield from adapter.emit(payload, topic, t_ns)
        yield from adapter.flush()

    try:
        ordered = _reorder(triples(), reorder_ns)
        yield from ordered if pool is None else pool.resolve(ordered)
    finally:
        if pool is not None:
            pool.close()


@pytest.mark.parametrize("kind", ["protobuf", "codec", "bitstream"])
@pytest.mark.parametrize("bad_index", [1, 3])
def test_recovery_matches_parallel_and_runs_callbacks_on_coordinator(kind, bad_index):
    payloads = _payloads()
    if kind == "protobuf":
        payloads[bad_index] = b"\x80"
    else:
        video = message_class(VIDEO).FromString(payloads[bad_index])
        if kind == "codec":
            video.format = "h045"
        else:
            video.data = b"not a bitstream"
        payloads[bad_index] = video.SerializeToString()
    recovered = (bad_index // 3 + 1) * 3
    sequences = [100 + i * 17 for i in range(9)]
    sequences[bad_index] = 0
    sequences[recovered] = 42
    expected_indices = list(range(bad_index)) + list(range(recovered, 9))
    timelines = []
    owner = threading.get_ident()
    for parallel in (False, True):
        timeline = []

        def callback(event, timeline=timeline):
            assert threading.get_ident() == owner
            timeline.append(("event", event.SerializeToString()))

        recovery = ReadRecovery("ego_0000.mcap", best_effort=True, on_event=callback)
        frames = []
        for frame in _decode(payloads, recovery, parallel=parallel, sequences=sequences):
            frames.append(frame)
            timeline.append(("frame", frame.t_ns, frame.image.tobytes()))
        assert [f.t_ns for f in frames] == [T0 + i * FRAME_DT for i in expected_indices]
        events = [E.FromString(item[1]) for item in timeline if item[0] == "event"]
        codes = [] if kind == "bitstream" else [
            E.VIDEO_AU_PROTOBUF_DROPPED if kind == "protobuf" else E.VIDEO_AU_CODEC_DROPPED]
        assert [e.code for e in events] == [
            *codes, E.VIDEO_AU_DECODE_RESET, E.VIDEO_AU_DECODE_RECOVERED]
        assert events[0].timestamp.ToNanoseconds() == T0 + bad_index * FRAME_DT
        assert events[-1].timestamp.ToNanoseconds() == T0 + recovered * FRAME_DT
        assert all(e.HasField("sequence") for e in events)
        assert [e.sequence for e in events] == [0] * (len(events) - 1) + [42]
        assert all(not e.HasField("record_start_offset") and not e.HasField("inner_offset")
                   for e in events)
        assert all(e.topic == "/cam" and e.part == "ego_0000.mcap" for e in events)
        timelines.append(timeline)
    assert timelines[0] == timelines[1]


@pytest.fixture
def decoder_double(monkeypatch):
    decoded = []

    class Decoder:
        def __init__(self, fmt, pixel_format):
            self.fmt = fmt
            self.last_error = None

        def decode(self, data):
            decoded.append((self.fmt, data))
            if data == b"damaged":
                self.last_error = VideoBitstreamError("damaged AU")
                return None
            self.last_error = None
            return np.zeros((1, 1, 3), dtype=np.uint8)

    monkeypatch.setattr("visio_schema.reader.rows.HevcDecoder", Decoder)
    return decoded


def _video_payload(fmt, data=b"valid AU"):
    return message_class(VIDEO)(format=fmt, frame_id="camera", data=data).SerializeToString()


@pytest.mark.parametrize("parallel", [False, True])
def test_av1_initial_decode_does_not_require_keyframe_classification(decoder_double, parallel):
    events = []
    frames = list(_decode([_video_payload("av1")] * 2,
                          ReadRecovery(best_effort=True, on_event=events.append),
                          parallel=parallel))
    assert [f.t_ns for f in frames] == [T0, T0 + FRAME_DT]
    assert decoder_double == [("av1", b"valid AU")] * 2
    assert not events


@pytest.mark.parametrize("kind", ["bitstream", "protobuf", "codec", "protobuf_codec"])
@pytest.mark.parametrize("reorder_ns", [0, 100 * FRAME_DT])
def test_av1_recovery_fails_closed_in_coordinator_order(decoder_double, kind, reorder_ns):
    bad = {
        "bitstream": [_video_payload("av1", b"damaged")],
        "protobuf": [b"\x80"],
        "codec": [_video_payload("unknown")],
        "protobuf_codec": [b"\x80", _video_payload("unknown")],
    }[kind]
    payloads = [_video_payload("av1"), *bad, _video_payload("av1")]
    expected_codes = []
    for payload in bad:
        if payload == b"\x80":
            expected_codes.append(E.VIDEO_AU_PROTOBUF_DROPPED)
        elif kind != "bitstream":
            expected_codes.append(E.VIDEO_AU_CODEC_DROPPED)
        expected_codes.append(E.VIDEO_AU_DECODE_RESET)
    timelines = []
    owner = threading.get_ident()
    for parallel in (False, True):
        timeline = []

        def callback(event, timeline=timeline):
            assert threading.get_ident() == owner
            timeline.append(("event", event.SerializeToString()))

        recovery = ReadRecovery("ego_0000.mcap", best_effort=True, on_event=callback)
        with pytest.raises(VideoCodecError, match=r"(?i)av1.*keyframe") as raised:
            for frame in _decode(payloads, recovery, parallel=parallel, reorder_ns=reorder_ns):
                timeline.append(("frame", frame.t_ns, frame.image.tobytes()))
        timeline.append(("error", str(raised.value)))
        events = [E.FromString(item[1]) for item in timeline if item[0] == "event"]
        assert [e.code for e in events] == expected_codes
        assert all(e.part == "ego_0000.mcap" and e.topic == "/cam" for e in events)
        assert [item[1] for item in timeline if item[0] == "frame"] == [T0]
        timelines.append(timeline)
    assert timelines[0] == timelines[1]


@pytest.mark.parametrize("parallel", [False, True])
def test_av1_sequence_reset_fails_closed(decoder_double, parallel):
    pool = DecodePool() if parallel else None
    state = {}
    events = []
    video = message_class(VIDEO)(format="av1", data=b"valid AU")
    emit, _ = cpu_video_decoders(
        video, state=state, pool=pool,
        recovery=ReadRecovery(best_effort=True, on_event=events.append))

    def triples():
        yield from emit("/cam", T0)
        state["reset_topic"]("/cam")
        yield from emit("/cam", T0 + FRAME_DT)

    try:
        ordered = _reorder(triples(), 0)
        frames = iter(ordered if pool is None else pool.resolve(ordered))
        assert next(frames).t_ns == T0
        with pytest.raises(VideoCodecError, match=r"(?i)av1.*keyframe"):
            list(frames)
    finally:
        if pool is not None:
            pool.close()
    assert decoder_double == [("av1", b"valid AU")]
    assert not events


@pytest.mark.parametrize("fmt, idr, delta", [
    ("h264", b"\x00\x00\x01\x65", b"\x00\x00\x01\x41"),
    ("h265", b"\x00\x00\x01\x26", b"\x00\x00\x01\x02"),
])
@pytest.mark.parametrize("parallel", [False, True])
def test_classifiable_codecs_still_wait_for_idr(decoder_double, fmt, idr, delta, parallel):
    payloads = [_video_payload(fmt, idr), b"\x80", _video_payload("unknown"),
                _video_payload(fmt, delta), _video_payload(fmt, idr), _video_payload(fmt, delta)]
    events = []
    frames = list(_decode(payloads, ReadRecovery(best_effort=True, on_event=events.append),
                          parallel=parallel))
    assert [f.t_ns for f in frames] == [T0 + i * FRAME_DT for i in (0, 4, 5)]
    assert decoder_double == [(fmt, idr), (fmt, idr), (fmt, delta)]
    assert [e.code for e in events] == [
        E.VIDEO_AU_PROTOBUF_DROPPED, E.VIDEO_AU_DECODE_RESET,
        E.VIDEO_AU_CODEC_DROPPED, E.VIDEO_AU_DECODE_RESET, E.VIDEO_AU_DECODE_RECOVERED]


@pytest.mark.parametrize("parallel", [False, True])
def test_same_timestamp_recovery_preserves_source_sequences_and_event_order(
        decoder_double, parallel):
    idr = b"\x00\x00\x01\x26"
    payloads = [_video_payload("h265", idr), b"\x80", _video_payload("unknown"),
                _video_payload("h265", idr), _video_payload("h265", b"damaged"),
                _video_payload("h265", idr)]
    events = []
    recovery = ReadRecovery(best_effort=True, on_event=events.append)
    frames = list(_decode(payloads, recovery, parallel=parallel,
                          timestamps=[T0] * len(payloads), sequences=[31, 0, 91, 42, 7, None],
                          reorder_ns=100 * FRAME_DT))
    assert [frame.t_ns for frame in frames] == [T0] * 3
    assert decoder_double == [("h265", idr), ("h265", idr), ("h265", b"damaged"),
                              ("h265", idr)]
    assert [event.code for event in events] == [
        E.VIDEO_AU_PROTOBUF_DROPPED, E.VIDEO_AU_DECODE_RESET,
        E.VIDEO_AU_CODEC_DROPPED, E.VIDEO_AU_DECODE_RESET,
        E.VIDEO_AU_DECODE_RECOVERED, E.VIDEO_AU_DECODE_RESET,
        E.VIDEO_AU_DECODE_RECOVERED]
    assert [event.sequence if event.HasField("sequence") else None for event in events] == [
        0, 0, 91, 91, 42, 7, None]
    assert all(event.timestamp.ToNanoseconds() == T0 for event in events)
    assert all(event.last_good_timestamp.ToNanoseconds() == T0 for event in events)
    assert all(not event.HasField("record_start_offset") and not event.HasField("inner_offset")
               for event in events)


@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.parametrize("sequence", [None, 0, 83])
def test_decode_notice_snapshots_source_sequence_at_dispatch(parallel, sequence):
    events = []
    recovery = ReadRecovery(best_effort=True, on_event=events.append)
    pool = DecodePool() if parallel else None
    release_worker = threading.Event()
    if pool is not None:
        pool.submit("/cam", release_worker.wait)
    emit, _ = cpu_video_decoders(message_class(VIDEO)(), pool=pool, recovery=recovery)
    try:
        recovery.message_sequence = sequence
        pending = list(emit.drop("/cam", T0, DecodeError("damaged protobuf")))
        recovery.message_sequence = 999
        assert not events
        release_worker.set()
        ordered = _reorder(pending, 0)
        assert list(ordered if pool is None else pool.resolve(ordered)) == []
    finally:
        release_worker.set()
        if pool is not None:
            pool.close()
    assert [event.code for event in events] == [
        E.VIDEO_AU_PROTOBUF_DROPPED, E.VIDEO_AU_DECODE_RESET]
    assert [event.HasField("sequence") for event in events] == [sequence is not None] * 2
    if sequence is not None:
        assert [event.sequence for event in events] == [sequence] * 2
    assert all(not event.HasField("record_start_offset") and not event.HasField("inner_offset")
               for event in events)


@pytest.mark.parametrize("parallel", [False, True])
def test_normal_pre_idr_warmup_does_not_report_corruption(parallel):
    events = []
    recovery = ReadRecovery(best_effort=True, on_event=events.append)
    payloads = _payloads()[1:]
    frames = list(_decode(payloads, recovery, parallel=parallel))
    assert frames
    assert not events


@pytest.mark.parametrize("parallel", [False, True])
def test_recovery_callback_decode_error_is_not_classified_as_input(parallel):
    failure = DecodeError("callback failed")

    def callback(_event):
        raise failure

    recovery = ReadRecovery(best_effort=True, on_event=callback)
    with pytest.raises(DecodeError) as raised:
        list(_decode([b"\x80"], recovery, parallel=parallel))
    assert raised.value is failure
    assert not recovery.is_data_error(failure)


@pytest.mark.parametrize("parallel", [False, True])
def test_strict_video_protobuf_error_still_raises(parallel):
    with pytest.raises(DecodeError):
        list(_decode([b"\x80"], ReadRecovery(), parallel=parallel))


@pytest.mark.parametrize("schema", ["foxglove.CompressedImage", "visio_schema.v1.sensor.ImuRaw"])
def test_nonvideo_protobuf_error_is_not_recovered(schema):
    events = []
    recovery = ReadRecovery(best_effort=True, on_event=events.append)
    ctx = AdapterContext(
        make_decoders=lambda _proto: (lambda *_: iter(()), lambda: iter(())),
        message_class_for=message_class, recovery=recovery,
    )
    adapter = build_adapter(schema, ctx)
    with pytest.raises(DecodeError):
        list(adapter.emit(b"\x80", "/sensor", T0))
    assert not events


@pytest.mark.parametrize("failure", [MemoryError("allocation"), OSError("device"),
                                     RuntimeError("programming"), av.error.MemoryError(12, "oom")])
@pytest.mark.parametrize("parallel", [False, True])
def test_environment_and_programming_errors_propagate(monkeypatch, failure, parallel):
    def fail(_self, _data):
        raise failure

    monkeypatch.setattr(HevcDecoder, "decode", fail)
    events = []
    with pytest.raises(type(failure)) as raised:
        list(_decode(_payloads(1), ReadRecovery(best_effort=True, on_event=events.append),
                     parallel=parallel))
    assert raised.value is failure
    assert not events


def test_decoder_reports_real_invalid_data_but_not_pre_idr_warmup():
    payloads = _payloads(3)
    video = message_class(VIDEO)
    dec = HevcDecoder("h265")
    assert dec.decode(video.FromString(payloads[1]).data) is None
    assert dec.last_error is None
    assert dec.decode(b"not a bitstream") is None
    assert isinstance(dec.last_error, av.error.InvalidDataError)
    assert dec.decode(video.FromString(payloads[0]).data) is not None
    assert dec.last_error is None
    assert dec.decode(b"not a bitstream") is None
    assert isinstance(dec.last_error, av.error.InvalidDataError)
    assert dec.hard_errors == 1


@pytest.mark.parametrize("parallel", [False, True])
def test_sequence_reset_hook_waits_for_idr_without_corrupt_events(parallel):
    pool = DecodePool() if parallel else None
    state = {}
    events = []
    video = message_class(VIDEO)()
    emit, _ = cpu_video_decoders(
        video, state=state, pool=pool,
        recovery=ReadRecovery(best_effort=True, on_event=events.append))
    payloads = _payloads(6)

    def triples():
        for i, payload in enumerate(payloads):
            if i == 1:
                state["reset_topic"]("/cam")
            video.ParseFromString(payload)
            yield from emit("/cam", T0 + i * FRAME_DT)

    try:
        ordered = _reorder(triples(), 0)
        frames = list(ordered if pool is None else pool.resolve(ordered))
    finally:
        if pool is not None:
            pool.close()
    assert [f.t_ns for f in frames] == [T0 + i * FRAME_DT for i in [0, 3, 4, 5]]
    assert not events


def test_cross_topic_reordered_events_match_parallel():
    payloads = _payloads(2, keyint=1)
    rows = [payloads[0], payloads[0], b"\x80", b"\x80", payloads[1], payloads[1]]
    topics = ["/a", "/b", "/a", "/b", "/a", "/b"]
    timestamps = [T0 + i * FRAME_DT for i in [0, 0, 3, 2, 6, 5]]
    timelines = []
    for parallel in (False, True):
        timeline = []
        recovery = ReadRecovery(best_effort=True, on_event=lambda e, timeline=timeline:
                                timeline.append(("event", e.SerializeToString())))
        for frame in _decode(rows, recovery, parallel=parallel, topics=topics,
                             timestamps=timestamps, reorder_ns=100 * FRAME_DT):
            timeline.append(("frame", frame.topic, frame.t_ns, frame.image.tobytes()))
        timelines.append(timeline)
    assert timelines[0] == timelines[1]
    events = [E.FromString(item[1]) for item in timelines[0] if item[0] == "event"]
    assert [e.timestamp.ToNanoseconds() for e in events] == [
        T0 + i * FRAME_DT for i in [2, 2, 3, 3, 5, 6]]


@pytest.mark.parametrize("parallel", [False, True])
def test_failed_recovery_idr_does_not_recover_on_a_later_delta(monkeypatch, parallel):
    payloads = _payloads(9)
    idr = message_class(VIDEO).FromString(payloads[3]).data
    original = HevcDecoder.decode
    decoded = []

    def decode(dec, data):
        decoded.append(data)
        if data == idr:
            return None
        return original(dec, data)

    monkeypatch.setattr(HevcDecoder, "decode", decode)
    payloads[1] = b"\x80"
    events = []
    frames = list(_decode(payloads, ReadRecovery(best_effort=True, on_event=events.append),
                          parallel=parallel))
    assert [f.t_ns for f in frames] == [T0 + i * FRAME_DT for i in [0, 6, 7, 8]]
    assert events[-1].code == E.VIDEO_AU_DECODE_RECOVERED
    assert events[-1].timestamp.ToNanoseconds() == T0 + 6 * FRAME_DT
    assert message_class(VIDEO).FromString(payloads[4]).data not in decoded
    assert message_class(VIDEO).FromString(payloads[5]).data not in decoded


def test_gpu_empty_au_is_explicit_bitstream_error_without_cuda():
    dec = NvDecoder.__new__(NvDecoder)
    with pytest.raises(VideoBitstreamError, match="empty"):
        dec.decode(b"", T0)


def test_gpu_generic_cuda_errors_are_not_classified_or_swallowed():
    failure = RuntimeError("CUDA_ERROR_OUT_OF_MEMORY")

    def fail(_packet):
        raise failure

    dec = NvDecoder.__new__(NvDecoder)
    dec._nvc = SimpleNamespace(PacketData=SimpleNamespace)
    dec._dec = SimpleNamespace(Decode=fail)
    with pytest.raises(RuntimeError) as raised:
        dec.decode(b"not empty", T0)
    assert raised.value is failure


def test_gpu_session_recreates_decoder_without_flushing_damaged_pipeline(rec, monkeypatch):
    from visio_schema.reader import Session

    native_decoders = []
    copies = []
    surface = SimpleNamespace(shape=(2, 2, 3), dtype=np.uint8, nbytes=12,
                              data=SimpleNamespace(ptr=1))

    def create_decoder(**kwargs):
        assert kwargs == dict(gpuid=0, codec="hevc", usedevicememory=True,
                              outputColorType="rgb")
        pending, packets = [], []

        def decode(packet):
            packets.append(packet)
            if packet.bsl:
                pending.append(packet.pts)
                if len(pending) == 1 and len(packets) > 1:
                    return []
            if not pending:
                return []
            pts = pending.pop(0)
            return [SimpleNamespace(getPTS=lambda: pts)]

        native = SimpleNamespace(Decode=decode, packets=packets)
        native_decoders.append(native)
        return native

    monkeypatch.setitem(sys.modules, "PyNvVideoCodec", SimpleNamespace(
        cudaVideoCodec=SimpleNamespace(HEVC="hevc"),
        OutputColorType=SimpleNamespace(RGB="rgb"),
        PacketData=SimpleNamespace, CreateDecoder=create_decoder))
    monkeypatch.setitem(sys.modules, "cupy", SimpleNamespace(
        from_dlpack=lambda _frame: surface,
        empty=lambda shape, dtype: SimpleNamespace(shape=shape, dtype=dtype,
                                                  data=SimpleNamespace(ptr=2)),
        cuda=SimpleNamespace(runtime=SimpleNamespace(
            memcpy=lambda *args: copies.append(args), memcpyDeviceToDevice=3))))
    path = rec().add_camera("/cam", indexed_frames(2)).write()
    events = []
    session = Session(path, best_effort=True, on_event=events.append)
    video = message_class(VIDEO)()
    state = {}
    emit, flush = session._gpu_video_decoders(
        video, state=state, attach_exposure=False, recovery=session._shard_recovery(path))
    payloads = _payloads(6)

    def feed(payload, index):
        video.ParseFromString(payload)
        return list(emit("/cam", T0 + index * FRAME_DT))

    frames = feed(payloads[0], 0)
    old = state["decoders"]["/cam"]
    assert feed(payloads[1], 1) == []
    video.data = b""
    assert list(emit("/cam", T0 + 2 * FRAME_DT)) == []
    assert "/cam" not in state["decoders"]
    assert feed(payloads[2], 3) == []
    assert len(native_decoders) == 1
    assert all(packet.bsl for packet in native_decoders[0].packets)
    frames.extend(feed(payloads[3], 4))
    assert state["decoders"]["/cam"] is not old
    assert len(native_decoders) == 2
    assert feed(payloads[4], 5) == []
    frames.extend(flush())

    assert [pts for pts, _, _ in frames] == [T0 + i * FRAME_DT for i in (0, 4, 5)]
    assert all(frame.image is not surface for _, _, frame in frames)
    assert copies == [(2, 1, 12, 3)] * 3
    assert [packet.pts for packet in native_decoders[0].packets] == [
        T0, T0 + FRAME_DT]
    assert [packet.pts for packet in native_decoders[1].packets if packet.bsl] == [
        T0 + 4 * FRAME_DT, T0 + 5 * FRAME_DT]
    assert all(packet.bsl for packet in native_decoders[0].packets)
    assert native_decoders[1].packets[-1].bsl == 0
    assert [event.code for event in events] == [
        E.VIDEO_AU_DECODE_RESET, E.VIDEO_AU_DECODE_RECOVERED]
