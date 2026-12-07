"""Malformed recorded messages raise reader errors with source context."""

from __future__ import annotations

import errno

import pytest
from _helpers import FRAME_INFO, VIDEO, indexed_frames
from google.protobuf.message import DecodeError
from mcap.exceptions import DecoderNotFoundError, UnsupportedCompressionError

from visio_schema import message_class
from visio_schema.reader import RecordingReadError, Session
from visio_schema.reader import session as session_mod
from visio_schema.reader.errors import recording_parse_errors

CAM = "/ego/camera/1"


@pytest.mark.parametrize("operation", ["cadence", "frames", "records", "stream"])
def test_bad_video_protobuf_carries_record_context(rec, operation):
    b = rec().add_camera(CAM, indexed_frames(3))
    b._rows = [(t, s, ns, b"\x0a\xff") for t, s, ns, _ in b._rows]
    path = b.write()
    session = Session.open(path)
    with pytest.raises(RecordingReadError, match="camera/1.*t_ns=") as error:
        if operation == "cadence":
            session.keyframe_cadence(CAM)
        elif operation == "frames":
            list(session.keyframe_stream(CAM))
        elif operation == "records":
            list(session.keyframe_records([CAM], start_ns=0, end_ns=2**63))
        else:
            list(session.stream([CAM]))
    assert isinstance(error.value.__cause__, DecodeError)
    assert str(path) in str(error.value)


@pytest.mark.parametrize("operation", ["frames", "stream"])
def test_bad_frame_info_is_a_data_error(rec, operation):
    b = rec().add_camera(CAM, indexed_frames(3)).add_frame_info(CAM, n=3)
    b._rows = [(t, s, ns, b"\x0a\xff" if s == FRAME_INFO else data)
               for t, s, ns, data in b._rows]
    path = b.write()
    session = Session.open(path)
    with pytest.raises(RecordingReadError, match="frame_info.*t_ns=") as error:
        rows = session.keyframe_stream(CAM) if operation == "frames" else session.stream([CAM])
        list(rows)
    assert isinstance(error.value.__cause__, DecodeError)


@pytest.mark.parametrize("operation", ["frames", "stream"])
def test_zero_exposure_is_a_data_error(rec, operation):
    path = (rec().add_camera(CAM, indexed_frames(3))
            .add_frame_info(CAM, n=3, exposures_us=[0, 4000, 4000]).write())
    session = Session.open(path)
    with pytest.raises(RecordingReadError, match="exposure_us == 0"):
        rows = session.keyframe_stream(CAM) if operation == "frames" else session.stream([CAM])
        list(rows)


@pytest.mark.parametrize("operation", ["cadence", "frames", "records"])
def test_invalid_recorded_codec_is_a_data_error(rec, operation):
    b = rec().add_camera(CAM, indexed_frames(3))
    rows = []
    for t, s, ns, data in b._rows:
        assert s == VIDEO
        message = message_class(s).FromString(data)
        message.format = "h045"
        rows.append((t, s, ns, message.SerializeToString()))
    b._rows = rows
    session = Session.open(b.write())
    with pytest.raises(RecordingReadError, match="h045"):
        if operation == "cadence":
            session.keyframe_cadence(CAM)
        elif operation == "frames":
            list(session.keyframe_stream(CAM))
        else:
            list(session.keyframe_records([CAM], start_ns=0, end_ns=2**63))


@pytest.mark.parametrize("error", [
    KeyError("bug"), ValueError("configuration"), MemoryError("capacity"),
    OverflowError("application arithmetic"), OSError("disk"), TimeoutError("provider"),
    UnsupportedCompressionError("missing codec"), DecoderNotFoundError("missing decoder"),
])
def test_runtime_errors_are_not_reclassified(error):
    with pytest.raises(type(error)) as caught:
        with recording_parse_errors("source.mcap"):
            raise error
    assert caught.value is error


@pytest.mark.parametrize("require_index", [False, True])
@pytest.mark.parametrize("error", [
    OSError(errno.EIO, "disk read failed"), TimeoutError("local summary timeout"),
    OSError(errno.EINVAL, "not a short footer"),
])
def test_local_summary_io_failures_are_not_truncation(tmp_path, monkeypatch, error, require_index):
    path = tmp_path / "recording.mcap"
    path.write_bytes(b"x" * 100)

    class BrokenReader:
        def get_summary(self):
            raise error

    monkeypatch.setattr(session_mod, "make_reader", lambda stream: BrokenReader())
    with pytest.raises(type(error)) as caught:
        session_mod._FileIndex(path, require_index=require_index)
    assert caught.value is error
