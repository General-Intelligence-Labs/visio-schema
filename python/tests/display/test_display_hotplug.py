"""Relay hotplug through the real launcher, registry, bridge and display sink."""
from __future__ import annotations

import logging
import struct
import sys
import threading
from types import SimpleNamespace

import pytest

from visio_schema import Message, make_channel
from visio_schema.display import FoxgloveSink
from visio_schema.foxglove.CompressedImage_pb2 import CompressedImage
from visio_schema.foxglove.PackedElementField_pb2 import PackedElementField as Field
from visio_schema.foxglove.SceneUpdate_pb2 import SceneUpdate
from visio_schema.v1.calibration.tactile_pb2 import TactileLayout
from visio_schema.v1.sensor.tactile_raw_pb2 import TactileRaw
from visio_schema.v1.service.device_info.device_info_pb2 import Channel, DeviceInfo
from visio_schema.wire.control import DEVICE_INFO

TOPIC = "/glove_left/tactile/0"


@pytest.fixture
def sdk(monkeypatch):
    channels = []
    server = SimpleNamespace(port=8765, resets=0, stopped=False)
    server.app_url = lambda: "http://unused.example"

    def clear_session():
        server.resets += 1

    def stop():
        server.stopped = True

    server.clear_session = clear_session
    server.stop = stop

    class SDKChannel:
        def __init__(self, topic, **kwargs):
            self.topic = topic
            self.options = kwargs
            self.rows = []
            self.closed = False
            channels.append(self)

        def log(self, payload, *, log_time):
            assert not self.closed
            self.rows.append((bytes(payload), log_time))

        def close(self):
            assert not self.closed, "SDK channel closed twice"
            self.closed = True

    monkeypatch.setitem(sys.modules, "foxglove", SimpleNamespace(
        start_server=lambda **_: server,
        Channel=SDKChannel,
        Schema=lambda **kwargs: SimpleNamespace(**kwargs),
    ))
    return SimpleNamespace(channels=channels, server=server)


def _pair(proto, channel, ns=1_000_000_000, seq=0):
    msg = Message(stream_id=channel.id, payload=proto.SerializeToString(), seq=seq)
    msg.timestamp.FromNanoseconds(ns)
    return msg


def _announce(owner, *channels):
    return Message(stream_id=DEVICE_INFO,
                   payload=DeviceInfo(device_name=owner, channels=channels).SerializeToString())


def _tactile(raw_id=71, layout_id=72):
    layout = TactileLayout(precision=TactileLayout.APPROXIMATE)
    layout.groups.add().fields.add(name="raw", type=Field.INT16)
    layout.points.add(group=0, index=0, x=0.01, y=0.02, z=-0.003)
    raw_ch = make_channel(TOPIC, TactileRaw.DESCRIPTOR.full_name, stream_id=raw_id)
    layout_ch = make_channel(TOPIC + "/layout", layout.DESCRIPTOR.full_name, stream_id=layout_id)
    return layout, raw_ch, layout_ch


def _run(monkeypatch, frames, *, transport="sta", scene=False, value_range=(0, 1000),
         decode=False):
    pytest.importorskip("aiohttp")
    from visio_schema.display import serve

    class Endpoint:
        starts = 0
        stops = 0

        def start(self, on_inbound, on_closed):
            self.starts += 1
            for frame in frames:
                on_inbound(frame, self)
            on_closed(self)

        def stop(self):
            self.stops += 1

    ep = Endpoint()
    monkeypatch.setattr(serve, "_open_endpoint", lambda _: ep)
    manager = serve.BridgeManager(derive_scene=scene, tactile_range=value_range, bitrate=False)
    rows = []
    status_write = manager._status.write

    def collect(msg, channel):
        rows.append((msg, channel))
        status_write(msg, channel)

    manager._status.write = collect
    manager._stop = threading.Event()
    manager._run({"transport": transport}, manager._stop, decode=decode)
    assert ep.starts == ep.stops == 1
    assert manager._error is None and manager._ended
    return manager, rows


@pytest.mark.parametrize("enabled", [False, True])
def test_launcher_real_pipeline_scene_is_opt_in(monkeypatch, sdk, enabled):
    layout, raw_ch, layout_ch = _tactile()
    raw = TactileRaw(data=struct.pack("<h", 500))
    layout_msg = _pair(layout, layout_ch)
    raw_msg = _pair(raw, raw_ch, seq=37)
    manager, rows = _run(monkeypatch, [_announce("rig", raw_ch, layout_ch),
                                     layout_msg, raw_msg], scene=enabled)
    assert [(m.payload, m.seq, m.timestamp) for m, ch in rows if ch.topic == TOPIC] == [
        (raw_msg.payload, raw_msg.seq, raw_msg.timestamp)]
    derived = [m for m, ch in rows if ch.topic == TOPIC + "/scene"]
    assert len(derived) == int(enabled)
    if enabled:
        entity, = SceneUpdate.FromString(derived[0].payload).entities
        sphere, = entity.spheres
        assert (sphere.color.r, sphere.color.g, sphere.color.b) == (1, 0.5, 0.5)
        assert sphere.pose.position.z == pytest.approx(-0.003)
        assert not entity.texts and not entity.cubes
    assert not sdk.server.stopped
    manager.shutdown()
    assert sdk.server.stopped


@pytest.mark.parametrize("decode", [False, True])
def test_launcher_rebinds_tactile_ids_without_resetting_cameras(monkeypatch, sdk, decode):
    if decode:
        pytest.importorskip("av")
    cameras = [make_channel(f"/ego/camera/{i}", CompressedImage.DESCRIPTOR.full_name,
                            stream_id=16 + i) for i in range(4)]
    frames = []
    wanted = []
    for i in range(12):
        layout, raw_ch, layout_ch = _tactile(71 + i * 4, 72 + i * 4)
        ns = 1_000_000_000 + i * 40_000_000
        frames.append(_announce("rig", *cameras, raw_ch, layout_ch))
        frames.append(_pair(layout, layout_ch, ns))
        msg = _pair(TactileRaw(data=struct.pack("<h", i * 50)), raw_ch, ns, seq=i)
        frames.append(msg)
        wanted.append(msg)
        for ch in cameras:
            frames.append(_pair(CompressedImage(data=b"image", format="jpeg"), ch, ns, seq=i))
        if i:
            stale = _pair(TactileRaw(data=b"stale"), _tactile(71 + (i - 1) * 4)[1], ns)
            frames.append(stale)
    manager, rows = _run(monkeypatch, frames, scene=True, decode=decode)
    raw_rows = [m for m, ch in rows if ch.topic == TOPIC]
    assert [(m.payload, m.seq, m.timestamp) for m in raw_rows] == [
        (m.payload, m.seq, m.timestamp) for m in wanted]
    scene_rows = [m for m, ch in rows if ch.topic == TOPIC + "/scene"]
    assert len(scene_rows) == 12
    assert [m.seq for m in scene_rows] == list(range(12))
    for i, message in enumerate(scene_rows):
        sphere, = SceneUpdate.FromString(message.payload).entities[0].spheres
        assert sphere.color.g == pytest.approx(1 - i * 0.05)
    assert len(sdk.channels) == 7  # four cameras, raw, layout, and derived scene
    assert all(not c.closed for c in sdk.channels)
    assert len(manager._sink._channels) == 7
    assert sdk.server.resets == 0
    for ch in cameras:
        channel, = [c for c in sdk.channels if c.topic == ch.topic]
        assert len(channel.rows) == 12
    manager.shutdown()


def test_launcher_rebinding_updates_layout_decoder_and_range(monkeypatch, sdk):
    old_layout, old_raw, old_ch = _tactile()
    old_layout.groups[0].fields[0].type = Field.UINT8
    new_layout, new_raw, new_ch = _tactile(75, 76)
    new_layout.groups[0].fields[0].offset = 1
    new_layout.points[0].z = 0.02
    frames = [_announce("rig", old_raw, old_ch), _pair(old_layout, old_ch),
              _pair(TactileRaw(data=bytes([40])), old_raw),
              _announce("rig", new_raw, new_ch),
              _pair(new_layout, new_ch, 1_000_000_001),
              _pair(TactileRaw(data=b"\xff\xe8\x03"), new_raw, 1_000_000_001)]
    manager, rows = _run(monkeypatch, frames, scene=True, value_range=None)
    scenes = [SceneUpdate.FromString(m.payload).entities[0]
              for m, ch in rows if ch.topic == TOPIC + "/scene"]
    assert len(scenes) == 2  # A new layout resets the per-topic throttle.
    assert scenes[0].spheres[0].color.g == pytest.approx(0.5)  # UINT8 default 0..80
    assert scenes[1].spheres[0].color.g == pytest.approx(1 - 1000 / 32767)
    assert scenes[1].spheres[0].pose.position.z == pytest.approx(0.02)
    assert len(sdk.channels) == 3 and all(not c.closed for c in sdk.channels)
    manager.shutdown()


@pytest.mark.parametrize("transport", ["usb", "mcap"])
def test_launcher_retains_strict_nonrelay_registry(monkeypatch, sdk, caplog, transport):
    layout, raw_ch, layout_ch = _tactile()
    _, new_raw, new_layout = _tactile(75, 76)
    frames = [_announce("rig", raw_ch, layout_ch), _pair(layout, layout_ch),
              _pair(TactileRaw(data=b"\x00\x00"), raw_ch),
              _announce("rig", new_raw, new_layout), _pair(layout, new_layout),
              _pair(TactileRaw(data=b"\xe8\x03"), new_raw, 2_000_000_000)]
    with caplog.at_level(logging.ERROR):
        manager, rows = _run(monkeypatch, frames, transport=transport, scene=True)
    assert len([m for m, ch in rows if ch.topic == TOPIC]) == 1
    assert "refusing to also map" in caplog.text
    manager.shutdown()


def test_launcher_keeps_cross_device_topic_collision_visible(monkeypatch, sdk, caplog):
    layout, raw_ch, layout_ch = _tactile()
    _, rival_raw, rival_layout = _tactile(75, 76)
    frames = [_announce("owner", raw_ch, layout_ch), _pair(layout, layout_ch),
              _pair(TactileRaw(data=b"\x00\x00"), raw_ch),
              _announce("rival", rival_raw, rival_layout), _pair(layout, rival_layout),
              _pair(TactileRaw(data=b"\xe8\x03"), rival_raw, 2_000_000_000),
              _pair(TactileRaw(data=b"\xf4\x01"), raw_ch, 2_000_000_000)]
    with caplog.at_level(logging.ERROR):
        manager, rows = _run(monkeypatch, frames, scene=True)
    assert [m.payload for m, ch in rows if ch.topic == TOPIC] == [
        frames[2].payload, frames[-1].payload]
    assert "refusing to also map" in caplog.text
    assert len(sdk.channels) == 3
    manager.shutdown()


def _sink_write(sink, ch, value=b"value"):
    sink.write(Message(stream_id=ch.id, payload=value), ch)


def test_sdk_channel_reused_by_topic_not_wire_id(sdk):
    sink = FoxgloveSink(8765)
    for i in range(40):
        _sink_write(sink, Channel(id=71 + i, topic=TOPIC, schema_name="Raw", schema=b"descriptor"))
    channel, = sdk.channels
    assert len(channel.rows) == 40 and not channel.closed
    assert len(sink._channels) == 1 and sdk.server.resets == 0
    sink.reset()
    assert channel.closed and not sink._channels
    assert sdk.server.resets == 1


@pytest.mark.parametrize(("field", "value"), [("schema_name", "Other"), ("schema", b"changed"),
                                             ("encoding", "json"),
                                             ("schema_encoding", "jsonschema")])
def test_sdk_schema_change_replaces_only_affected_topic(sdk, field, value):
    sink = FoxgloveSink(8765)
    camera = Channel(id=16, topic="/ego/camera/0", schema_name="Image", schema=b"camera")
    ch = Channel(id=71, topic=TOPIC, schema_name="Raw", schema=b"old",
                 encoding="protobuf", schema_encoding="protobuf")
    _sink_write(sink, camera)
    _sink_write(sink, ch)
    ch = Channel.FromString(ch.SerializeToString())
    setattr(ch, field, value)
    _sink_write(sink, ch, b"new schema payload")
    camera_sdk, old, replacement = sdk.channels
    assert old.closed and not camera_sdk.closed and not replacement.closed
    assert replacement.rows == [(b"new schema payload", 0)]
    assert len(sink._channels) == 2 and sdk.server.resets == 0
    _sink_write(sink, camera)
    assert len(camera_sdk.rows) == 2
    sink.reset()
    assert all(c.closed for c in sdk.channels)


def test_sdk_same_wire_id_different_topic_routes_correctly(sdk):
    sink = FoxgloveSink(8765)
    _sink_write(sink, Channel(id=71, topic="/first", schema_name="Raw"), b"first")
    _sink_write(sink, Channel(id=71, topic="/second", schema_name="Raw"), b"second")
    assert [c.topic for c in sdk.channels] == ["/first", "/second"]
    assert [c.rows for c in sdk.channels] == [[(b"first", 0)], [(b"second", 0)]]
