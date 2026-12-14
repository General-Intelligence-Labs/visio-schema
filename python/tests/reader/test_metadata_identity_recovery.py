"""Capture identities constrain metadata recovery without becoming rotation IDs."""

from __future__ import annotations

import pytest
from _helpers import FRAME_DT, T0, RecBuilder
from test_read_recovery import _tolerant_session

from visio_schema.reader import RecordingReadError, Session
from visio_schema.v1.corrupt_event_pb2 import CorruptEvent


def _part(path, capture, *, camera=None, part=0):
    builder = RecBuilder(path, capture=capture)
    builder.add_poses("/pose/x", n=2, t0=T0 + part * 10 * FRAME_DT)
    if camera is not None:
        builder.add_camera_calib(f"/ego/camera/{camera}/intrinsics")
    return builder.write()


def _assert_healthy(session, events):
    assert not any(event.code == CorruptEvent.MCAP_SHARD_SKIPPED for event in events)
    for stream in session.stream_summaries():
        assert all(file.status == "ok" and file.recording_id is None for file in stream.files)


@pytest.mark.parametrize("ondemand", [False, True])
@pytest.mark.parametrize("metadata_first", [False, True])
@pytest.mark.parametrize("first_camera", [None, 0])
def test_conflicting_capture_cannot_supply_calibration(
        tmp_path, ondemand, metadata_first, first_camera):
    first = _part(tmp_path / "ego_0000.mcap", {"id": "capture-A"}, camera=first_camera)
    second = _part(tmp_path / "ego_0001.mcap", {"id": "capture-B"}, camera=1, part=1)
    events = []
    session = _tolerant_session([first, second], ondemand, events.append)
    with pytest.raises(RecordingReadError, match="declared calibration topics are unavailable"):
        if metadata_first:
            assert session.metadata.capture["id"] == "capture-A"
        _ = session.calibration
    _assert_healthy(session, events)


@pytest.mark.parametrize("ondemand", [False, True])
@pytest.mark.parametrize("metadata_first", [False, True])
def test_same_capture_partial_calibration_can_be_completed(tmp_path, ondemand, metadata_first):
    first = _part(tmp_path / "first.mcap", {"id": "same"}, camera=0)
    second = _part(tmp_path / "second.mcap", {"id": "same"}, camera=1, part=1)
    events = []
    session = _tolerant_session([first, second], ondemand, events.append)
    if metadata_first:
        assert session.metadata.capture["id"] == "same"
    assert set(session.calibration.cams) == {"/ego/camera/0", "/ego/camera/1"}
    assert session.metadata.capture["id"] == "same"
    _assert_healthy(session, events)


@pytest.mark.parametrize("ondemand", [False, True])
@pytest.mark.parametrize("captures", [
    (None, None),
    ({"session_name": "legacy"}, {"id": "known"}),
    ({"id": ""}, {"id": "known"}),
    ({"id": "known"}, None),
])
def test_unknown_capture_id_does_not_invent_an_identity(tmp_path, ondemand, captures):
    first = _part(tmp_path / "different-name_0000.mcap", captures[0], camera=0)
    second = _part(tmp_path / "unrelated_0123.mcap", captures[1], camera=1, part=1)
    events = []
    session = _tolerant_session([first, second], ondemand, events.append)
    assert set(session.calibration.cams) == {"/ego/camera/0", "/ego/camera/1"}
    _assert_healthy(session, events)


@pytest.mark.parametrize("accessor", ["calibration", "calibrations"])
def test_calibration_first_establishes_capture_identity(tmp_path, accessor):
    first = _part(tmp_path / "capture.mcap", {"id": "capture-A"})
    second = _part(tmp_path / "calibration.mcap", {"id": "capture-B"}, camera=1, part=1)
    session = Session([first, second], best_effort=True)
    with pytest.raises(RecordingReadError, match="declared calibration topics are unavailable"):
        getattr(session, accessor)
    assert session.metadata.capture["id"] == "capture-A"


def test_known_candidate_after_unknown_capture_still_isolates_later_candidates(tmp_path):
    first = _part(tmp_path / "legacy.mcap", {"session_name": "legacy"}, camera=0)
    second = _part(tmp_path / "known.mcap", {"id": "capture-B"}, camera=1, part=1)
    third = _part(tmp_path / "other.mcap", {"id": "capture-C"}, camera=2, part=2)
    events = []
    session = Session([first, second, third], best_effort=True, on_event=events.append)
    with pytest.raises(RecordingReadError, match="declared calibration topics are unavailable"):
        _ = session.calibration
    assert session.metadata.capture["id"] == "capture-B"
    _assert_healthy(session, events)


def test_sidecar_capture_identity_is_not_bound_to_raw_capture(tmp_path):
    raw = _part(tmp_path / "raw.mcap", {"id": "raw"}, camera=0)
    sidecar = _part(tmp_path / "sidecar.mcap", {"id": "derived"}, camera=1)
    events = []
    session = Session.open(raw, sidecars=[sidecar], best_effort=True, on_event=events.append)
    assert set(session.calibration.cams) == {"/ego/camera/0", "/ego/camera/1"}
    assert session.metadata.capture["id"] == "raw"
    _assert_healthy(session, events)


def test_completed_calibration_does_not_prescan_remaining_metadata(tmp_path, monkeypatch):
    first = _part(tmp_path / "first.mcap", {"id": "same"}, camera=0)
    second = _part(tmp_path / "unused.mcap", {"id": "other"}, part=1)
    session = Session([first, second], best_effort=True)
    original = session._iter_file_metadata

    def records(path):
        assert path != second, "a complete answer must not scan unrelated candidates"
        yield from original(path)

    monkeypatch.setattr(session, "_iter_file_metadata", records)
    assert set(session.calibration.cams) == {"/ego/camera/0"}
    assert session.metadata.capture["id"] == "same"
