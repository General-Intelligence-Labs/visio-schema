"""Cadence probes and sparse streams share per-shard AU recovery policy."""
from __future__ import annotations

from collections import Counter

import numpy as np
import pytest
from _helpers import FRAME_DT, T0, VIDEO, indexed_frames
from google.protobuf.message import DecodeError
from mcap.exceptions import McapError
from test_rotation_continuation import write_rows
from test_sharding import LocalProvider

from visio_schema import message_class
from visio_schema.reader import OnDemandSession, Session, ShardCatalogBuilder
from visio_schema.v1.corrupt_event_pb2 import CorruptEvent as E

CAM = "/ego/camera/0"
DROP_CODES = {"protobuf": E.VIDEO_AU_PROTOBUF_DROPPED, "codec": E.VIDEO_AU_CODEC_DROPPED}


@pytest.fixture
def recording(rec):
    def make(kind=None, *, part=0, n=18):
        builder = rec(f"cache-{part}.mcap").add_camera(
            CAM, indexed_frames(n), keyint=3, t0=T0 + part * 30 * FRAME_DT)
        rows = [(*row, i) for i, row in enumerate(builder._rows)]
        if kind is not None:
            topic, schema, stamp, payload, sequence = rows[3]
            if kind == "protobuf":
                payload = b"\x80"
            else:
                video = message_class(VIDEO).FromString(payload)
                video.format = "unknown-codec"
                payload = video.SerializeToString()
            rows[3] = topic, schema, stamp, payload, sequence
        return write_rows(builder.path, rows, part)

    return make


@pytest.fixture
def session_factory():
    providers = []

    def make(paths, ondemand, *, best_effort=True, on_event=None):
        if not ondemand:
            return Session(paths, best_effort=best_effort, on_event=on_event), None
        provider = LocalProvider()
        provider.paths = {f"recording/part-{i}.mcap": path for i, path in enumerate(paths)}
        providers.append(provider)
        catalog = ShardCatalogBuilder.from_provider(provider)
        session = OnDemandSession(catalog, provider, best_effort=best_effort, on_event=on_event)
        return session, provider

    yield make
    for provider in providers:
        assert not provider.pinned
        assert provider.peak <= 1
        assert Counter(key for action, key in provider.events if action == "acquire") == (
            Counter(key for action, key in provider.events if action == "release"))


def _part(path, ondemand, index=0):
    return f"recording/part-{index}.mcap" if ondemand else path.name


def _frames(session, every_n=1):
    return list(session.keyframe_stream(CAM, every_n=every_n, attach_exposure=False))


@pytest.mark.parametrize("kind", ["protobuf", "codec"])
@pytest.mark.parametrize("ondemand", [False, True])
@pytest.mark.parametrize("every_n", [1, 2])
def test_cadence_then_sparse_stream_matches_direct_recovery(
    recording, session_factory, kind, ondemand, every_n,
):
    path = recording(kind)
    events = []
    session, provider = session_factory([path], ondemand, on_event=events.append)
    cadence = session.keyframe_cadence(CAM)
    assert cadence is not None
    assert cadence.period_ns == 3 * FRAME_DT
    assert cadence.frames_per_gop == 3
    assert cadence.sampled == 5
    observations = [event for event in events if isinstance(event, E)]
    assert [event.code for event in observations] == [DROP_CODES[kind]]
    event = observations[0]
    assert event.part == _part(path, ondemand)
    assert event.topic == CAM
    assert event.sequence == 3
    assert event.timestamp.ToNanoseconds() == T0 + 3 * FRAME_DT
    assert not event.HasField("record_start_offset")
    assert not event.HasField("inner_offset")
    before = (len(events), list(provider.events) if provider else None)
    assert session.keyframe_cadence(CAM) is cadence
    assert before == (len(events), list(provider.events) if provider else None)

    actual = _frames(session, every_n)
    direct_events = []
    direct, _ = session_factory([path], ondemand, on_event=direct_events.append)
    expected = _frames(direct, every_n)
    assert [frame.t_ns for frame in actual] == [
        T0 + i * FRAME_DT for i in [0, 6, 9, 12, 15][::every_n]]
    assert [frame.t_ns for frame in actual] == [frame.t_ns for frame in expected]
    for frame, reference in zip(actual, expected, strict=True):
        np.testing.assert_array_equal(frame.image, reference.image)
    assert E.MCAP_SHARD_SKIPPED not in [
        event.code for event in events + direct_events if isinstance(event, E)]
    assert {event.part for event in events + direct_events if isinstance(event, E)} == {
        _part(path, ondemand)}
    assert all(part.status == "ok" for part in session.stream_summaries()[0].files)


@pytest.mark.parametrize("ondemand", [False, True])
def test_short_cadence_none_is_cached(recording, session_factory, ondemand):
    session, provider = session_factory([recording(n=1)], ondemand)
    assert session.keyframe_cadence(CAM) is None
    before = list(provider.events) if provider else None
    assert session.keyframe_cadence(CAM) is None
    assert (list(provider.events) if provider else None) == before
    assert len(_frames(session)) == 1


def _break_first_body(monkeypatch, path, error):
    original = Session._read_messages

    def read(self, current, **kwargs):
        if current == path:
            raise error
        yield from original(self, current, **kwargs)

    monkeypatch.setattr(Session, "_read_messages", read)


@pytest.mark.parametrize("ondemand", [False, True])
def test_cadence_structural_failure_still_isolates_whole_part(
    recording, session_factory, monkeypatch, ondemand,
):
    paths = [recording(part=i) for i in range(2)]
    events = []
    session, _ = session_factory(paths, ondemand, on_event=events.append)
    _break_first_body(monkeypatch, paths[0], McapError("damaged record boundary"))
    assert session.keyframe_cadence(CAM) is not None
    assert [(event.part, event.code) for event in events if isinstance(event, E)] == [
        (_part(paths[0], ondemand), E.MCAP_SHARD_SKIPPED)]
    assert [frame.t_ns for frame in _frames(session)] == [
        T0 + (30 + i) * FRAME_DT for i in range(0, 18, 3)]
    assert [part.status for part in session.stream_summaries()[0].files] == ["corrupt", "ok"]


@pytest.mark.parametrize("kind", ["protobuf", "codec", "structural"])
@pytest.mark.parametrize("ondemand", [False, True])
def test_strict_cadence_still_fails(recording, session_factory, monkeypatch, kind, ondemand):
    path = recording(None if kind == "structural" else kind)
    events = []
    session, _ = session_factory([path], ondemand, best_effort=False, on_event=events.append)
    structural_error = McapError("damaged record boundary")
    if kind == "structural":
        _break_first_body(monkeypatch, path, structural_error)
    error_type = {"protobuf": DecodeError, "codec": ValueError, "structural": McapError}[kind]
    with pytest.raises(error_type) as raised:
        session.keyframe_cadence(CAM)
    if kind == "structural":
        assert raised.value is structural_error
    assert not events
    assert CAM not in session._cadence
    assert all(part.status == "ok" for part in session.stream_summaries()[0].files)


@pytest.mark.parametrize("kind", ["protobuf", "codec"])
@pytest.mark.parametrize("ondemand", [False, True])
@pytest.mark.parametrize("error_type", [DecodeError, McapError])
def test_cadence_callback_failure_preserves_identity_and_does_not_skip(
    recording, session_factory, kind, ondemand, error_type,
):
    paths = [recording(kind), recording(part=1)]
    events = []
    failure = error_type("observer failed")

    def observe(event):
        events.append(event)
        raise failure

    session, provider = session_factory(paths, ondemand, on_event=observe)
    with pytest.raises(error_type) as raised:
        session.keyframe_cadence(CAM)
    assert raised.value is failure
    assert [(event.part, event.code) for event in events] == [
        (_part(paths[0], ondemand), DROP_CODES[kind])]
    assert CAM not in session._cadence
    assert all(part.status == "ok" for part in session.stream_summaries()[0].files)
    if provider is not None:
        assert provider.events == [
            ("acquire", "recording/part-0.mcap"), ("release", "recording/part-0.mcap")]
