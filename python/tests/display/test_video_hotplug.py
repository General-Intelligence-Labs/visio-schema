"""Video worker rebinding without a reader, server, or device."""
from __future__ import annotations

import queue
import struct
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import visio_schema.display as vd
from visio_schema import Message, make_channel

pytest.importorskip("av")


class Capture:
    def __init__(self):
        self.rows = []
        self.changed = threading.Condition()

    def write(self, msg, ch):
        with self.changed:
            self.rows.append((msg, ch))
            self.changed.notify_all()

    def wait_for(self, topic, seq):
        with self.changed:
            assert self.changed.wait_for(
                lambda: any(ch.topic == topic and msg.seq == seq for msg, ch in self.rows),
                timeout=5,
            ), f"missing {topic} seq={seq}"


def video(sink, sid, topic="/ego/camera/0", *, seq=0, data=b"frame", codec="h265"):
    cv = vd.CompressedVideo(format=codec, data=data)
    cv.timestamp.FromNanoseconds((seq + 1) * 1_000_000)
    msg = Message(stream_id=sid, payload=cv.SerializeToString(), seq=seq)
    sink.write(msg, make_channel(topic, vd._VIDEO_SCHEMA, stream_id=sid))
    return msg


@pytest.fixture
def mocked_codec(monkeypatch):
    entered, release = threading.Event(), threading.Event()

    class Decoder:
        def decode(self, packet):
            return [SimpleNamespace(width=16, height=16, data=packet)]

    class Encoder:
        width = 0

        def encode(self, frame):
            if frame.data == b"blocked":
                entered.set()
                assert release.wait(5), "test did not release encoder"
            return [frame.data]

    monkeypatch.setattr(vd, "_make_decoder", lambda av, codec: (Decoder(), False))
    sink = vd.VideoDecodeSink(Capture())
    sink._av = SimpleNamespace(
        Packet=lambda data: data,
        CodecContext=SimpleNamespace(create=lambda *args: Encoder()),
        video=SimpleNamespace(reformatter=SimpleNamespace(
            VideoReformatter=lambda: SimpleNamespace(reformat=lambda frame, **kw: frame),
        )),
    )
    sink._MIN_EMIT_INTERVAL = 0
    try:
        yield sink, entered, release
    finally:
        release.set()
        sink.close()


def test_cancel_wakes_an_idle_worker_without_waiting_for_poll_timeout(mocked_codec):
    sink, _, _ = mocked_codec
    waiting = threading.Event()

    class WaitingQueue(queue.Queue):
        def get(self, block=True, timeout=None):
            if block:
                waiting.set()
                timeout = 5  # Make a missing wake-up deterministic, not a timing benchmark.
            return super().get(block=block, timeout=timeout)

    worker = vd._VideoWorker(sink, 10, "/ego/camera/0")
    worker._q = WaitingQueue(maxsize=sink._QUEUE)
    worker.start()
    try:
        assert waiting.wait(2)
        worker.cancel()
        worker.join(timeout=0.5)
        assert not worker.is_alive(), "cancel did not wake the blocked queue read"
    finally:
        if worker.is_alive():
            worker._q.put_nowait(None)
            worker.join(timeout=2)


def test_repeated_rebinding_reclaims_only_its_camera(mocked_codec):
    sink, _, _ = mocked_codec
    other_topic = "/ego/camera/1"
    video(sink, 90, other_topic)
    sink._down.wait_for(other_topic, 0)
    other = sink._workers[90]
    retired = []
    for seq, sid in enumerate(range(10, 18)):
        video(sink, sid, seq=seq)
        sink._down.wait_for("/ego/camera/0", seq)
        assert set(sink._workers) == {90, sid}
        assert all(not worker.is_alive() for worker in retired)
        assert sink._workers[90] is other
        retired.append(sink._workers[sid])
    video(sink, 90, other_topic, seq=20)
    sink._down.wait_for(other_topic, 20)
    sink.close()
    assert not sink._workers
    assert all(not worker.is_alive() for worker in [other, *retired])
    assert not sink._sources
    assert not sink._raw_streams


@pytest.mark.parametrize("replacement", ["video", "image", "raw", "close"])
def test_retired_inflight_and_queued_frames_never_reach_downstream(mocked_codec, replacement):
    sink, entered, release = mocked_codec
    video(sink, 10, seq=1, data=b"blocked")
    assert entered.wait(5)
    old = sink._workers[10]
    video(sink, 10, seq=2)
    video(sink, 10, seq=3)
    errors = []

    def replace():
        try:
            if replacement == "close":
                sink.close()
            elif replacement == "image":
                ci = vd.CompressedImage(format="jpeg", data=b"new image")
                sink.write(Message(stream_id=11, payload=ci.SerializeToString(), seq=4),
                           make_channel("/ego/camera/0", vd._IMAGE_SCHEMA, stream_id=11))
            else:
                video(sink, 11, seq=4, codec="unknown" if replacement == "raw" else "h265")
        except Exception as exc:
            errors.append(exc)

    replacing = threading.Thread(target=replace)
    replacing.start()
    try:
        assert old._stopped.wait(5)
    finally:
        release.set()
        replacing.join(5)
    assert not replacing.is_alive()
    assert not errors
    assert not old.is_alive()
    if replacement != "close":
        sink._down.wait_for("/ego/camera/0", 4)
    assert [msg.seq for msg, _ in sink._down.rows] == ([] if replacement == "close" else [4])
    assert old._q.empty()


def test_graceful_close_drains_pending_frames_before_reporting_finished(mocked_codec):
    sink, entered, release = mocked_codec
    video(sink, 10, seq=1, data=b"blocked")
    assert entered.wait(5)
    video(sink, 10, seq=2)
    video(sink, 10, seq=3)
    worker = sink._workers[10]
    errors = []

    def finish():
        try:
            sink.close(drain=True)
        except Exception as exc:
            errors.append(exc)

    finishing = threading.Thread(target=finish)
    finishing.start()
    try:
        assert worker._finishing.wait(5)
        assert not worker._stopped.is_set()
    finally:
        release.set()
        finishing.join(5)
    assert not finishing.is_alive() and not errors
    assert not worker.is_alive() and not sink._workers
    assert [msg.seq for msg, _ in sink._down.rows] == [1, 2, 3]


def test_cancel_interrupts_a_concurrent_graceful_close(mocked_codec):
    sink, entered, release = mocked_codec
    video(sink, 10, seq=1, data=b"blocked")
    assert entered.wait(5)
    video(sink, 10, seq=2)
    worker = sink._workers[10]
    errors = []

    def close(drain):
        try:
            sink.close(drain=drain)
        except Exception as exc:
            errors.append(exc)

    finishing = threading.Thread(target=close, args=(True,))
    cancelling = threading.Thread(target=close, args=(False,))
    finishing.start()
    try:
        assert worker._finishing.wait(5)
        cancelling.start()
        assert worker._stopped.wait(1), "cancellation waited behind EOF drain"
    finally:
        release.set()
        finishing.join(5)
        if cancelling.ident is not None:
            cancelling.join(5)
    assert not finishing.is_alive() and not cancelling.is_alive()
    assert not errors and not worker.is_alive()
    assert not sink._down.rows and not sink._workers


@pytest.mark.parametrize("cancel", [False, True])
def test_mcap_launcher_drains_eof_but_cancels_on_disconnect(mocked_codec, monkeypatch, cancel):
    pytest.importorskip("aiohttp")
    from visio_schema.display import serve
    from visio_schema.v1.service.device_info.device_info_pb2 import DeviceInfo
    from visio_schema.wire.control import DEVICE_INFO

    sink, entered, release = mocked_codec
    channel = make_channel("/ego/camera/0", vd._VIDEO_SCHEMA, stream_id=16)
    frames = [Message(stream_id=DEVICE_INFO, payload=DeviceInfo(
        device_name="rig", channels=[channel]).SerializeToString())]
    for seq, data in ((1, b"blocked"), (2, b"tail")):
        frames.append(Message(stream_id=16, seq=seq, payload=vd.CompressedVideo(
            format="h265", data=data).SerializeToString()))

    class Endpoint:
        def start(self, inbound, closed):
            for frame in frames:
                inbound(frame, self)
            closed(self)

        def stop(self):
            pass

    monkeypatch.setattr(serve, "FoxgloveSink", lambda _: sink._down)
    monkeypatch.setattr(serve, "VideoDecodeSink", lambda _: sink)
    monkeypatch.setattr(serve, "_open_endpoint", lambda _: Endpoint())
    manager = serve.BridgeManager(bitrate=False)
    manager._stop = threading.Event()
    run = threading.Thread(target=manager._run,
                           args=({"transport": serve.MCAP}, manager._stop, True))
    manager._thread = run
    disconnect = None
    run.start()
    try:
        assert entered.wait(5)
        worker = sink._workers[16]
        assert worker._finishing.wait(5)
        assert not manager._ended
        if cancel:
            disconnect = threading.Thread(target=manager._stop_current)
            disconnect.start()
            assert worker._stopped.wait(1)
    finally:
        release.set()
        run.join(5)
        if disconnect is not None:
            disconnect.join(5)
            assert not disconnect.is_alive()
    assert not run.is_alive() and manager._error is None
    assert manager._ended is (not cancel)
    assert not worker.is_alive()
    assert [msg.seq for msg, _ in sink._down.rows] == ([] if cancel else [1, 2])


def test_close_stops_other_workers_when_one_times_out(mocked_codec, monkeypatch):
    sink, entered, _ = mocked_codec
    video(sink, 10, data=b"blocked")
    assert entered.wait(5)
    old = sink._workers[10]
    video(sink, 90, "/ego/camera/1")
    sink._down.wait_for("/ego/camera/1", 0)
    other = sink._workers[90]
    with monkeypatch.context() as patch:
        patch.setattr(old, "join", lambda timeout: None)
        with pytest.raises(RuntimeError, match="did not stop"):
            sink.close()
        assert other._stopped.is_set()
        assert not other.is_alive()
        assert set(sink._workers) == {10}
        assert not sink._sources
        assert not sink._raw_streams
        with pytest.raises(RuntimeError, match="closed"):
            video(sink, 11)


def test_failed_retirement_blocks_replacement_until_worker_exits(mocked_codec, monkeypatch):
    sink, entered, release = mocked_codec
    video(sink, 10, data=b"blocked")
    assert entered.wait(5)
    old = sink._workers[10]
    with monkeypatch.context() as patch:
        patch.setattr(old, "join", lambda timeout: None)
        for sid in (11, 12, 13):
            with pytest.raises(RuntimeError, match="did not stop"):
                video(sink, sid)
            assert sink._workers == {10: old}
            assert sink._sources == {"/ego/camera/0": 10}
    release.set()
    old.join(5)
    assert not old.is_alive()
    video(sink, 14, seq=4)
    sink._down.wait_for("/ego/camera/0", 4)
    assert [msg.seq for msg, _ in sink._down.rows] == [4]


def test_raw_fallback_rebinding_and_schema_changes_drop_retired_ids(mocked_codec):
    sink, _, _ = mocked_codec
    video(sink, 90, "/ego/camera/1", codec="unknown")
    for sid in range(10, 18):
        msg = video(sink, sid, codec="unknown")
        assert sink._down.rows[-1][0] is msg
        assert sink._raw_streams == {90, sid}
        assert sink._sources == {"/ego/camera/0": sid, "/ego/camera/1": 90}
        assert not sink._workers
    video(sink, 10, seq=1)
    sink._down.wait_for("/ego/camera/0", 1)
    worker = sink._workers[10]
    assert sink._raw_streams == {90}
    ci = vd.CompressedImage(format="jpeg", data=b"direct")
    image = Message(stream_id=10, payload=ci.SerializeToString(), seq=2)
    channel = make_channel("/ego/camera/0", vd._IMAGE_SCHEMA, stream_id=10)
    sink.write(image, channel)
    assert not worker.is_alive()
    assert not sink._workers
    video(sink, 10, seq=3, codec="unknown")
    assert sink._raw_streams == {90, 10}
    sink.write(image, channel)
    assert sink._raw_streams == {90}
    assert sink._sources == {"/ego/camera/1": 90}
    video(sink, 10, seq=4)
    sink._down.wait_for("/ego/camera/0", 4)
    assert sink._down.rows[-1][1].schema_name == vd._IMAGE_SCHEMA
    sink.close()
    assert not sink._workers
    assert not sink._raw_streams
    assert not sink._sources


def test_real_software_hevc_workers_rebind_without_resetting_other_camera(monkeypatch):
    monkeypatch.setenv("VISIO_NO_HWACCEL", "1")
    data = (Path(__file__).parent / "data" / "hevc_run.bin").read_bytes()
    count, = struct.unpack_from("<I", data)
    offset, payloads = 4, []
    for _ in range(count):
        size, = struct.unpack_from("<I", data, offset)
        offset += 4
        payloads.append(data[offset:offset + size])
        offset += size
    sink = vd.VideoDecodeSink(Capture())
    workers = []

    def feed(sid, topic):
        ch = make_channel(topic, vd._VIDEO_SCHEMA, stream_id=sid)
        for payload in payloads:
            sink.write(Message(stream_id=sid, payload=payload, seq=sid), ch)
        sink._down.wait_for(topic, sid)
        out, out_ch = next((msg, channel) for msg, channel in sink._down.rows
                           if channel.topic == topic and msg.seq == sid)
        image = vd.CompressedImage.FromString(out.payload)
        assert out_ch.schema_name == vd._IMAGE_SCHEMA
        assert out.stream_id == vd._JPEG_STREAM_BASE + sid
        assert image.format == "jpeg"
        assert image.data.startswith(b"\xff\xd8")
        assert image.data.endswith(b"\xff\xd9")
        assert sink.decode_mode() == "software"

    try:
        feed(90, "/ego/camera/1")
        other = sink._workers[90]
        for sid in (10, 11, 12):
            feed(sid, "/ego/camera/0")
            assert sink._workers[90] is other
            assert other.is_alive()
            assert set(sink._workers) == {90, sid}
            assert len(sink._sources) == 2
            assert all(not w.is_alive() for w in workers)
            workers.append(sink._workers[sid])
    finally:
        sink.close()
    assert all(not w.is_alive() for w in [other, *workers])
    assert not sink._workers
    assert not sink._sources
