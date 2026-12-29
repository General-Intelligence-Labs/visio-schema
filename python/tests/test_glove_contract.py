"""Hardware-neutral preparation commands and authoritative capture markers."""

from visio_schema.v1.control import command_pb2, command_result_pb2
from visio_schema.v1.sensor import capture_state_pb2


def test_toggle_false_has_presence():
    state = command_result_pb2.DeviceState()
    assert not state.HasField("glove_zero_before_each_capture")
    state.glove_zero_before_each_capture = False
    assert state.SerializeToString() == bytes.fromhex("e80300")
    decoded = command_result_pb2.DeviceState.FromString(
        bytes.fromhex("e80300")
    )
    assert decoded.HasField("glove_zero_before_each_capture")
    assert decoded.glove_zero_before_each_capture is False


def test_command_false_is_explicit():
    command = command_pb2.Command()
    command.set_glove_zero.before_each_capture = False
    assert command.WhichOneof("body") == "set_glove_zero"
    assert command.SerializeToString() == bytes.fromhex("da0300")
    command.set_glove_zero.before_each_capture = True
    assert command.SerializeToString() == bytes.fromhex("da03020801")


def test_formal_boundary_is_authoritative():
    capture = capture_state_pb2.CaptureState
    fields = capture.DESCRIPTOR.fields_by_name
    assert fields["preparation_phase"].number == 14
    assert fields["zero_window_start_ns"].number == 15
    assert fields["zero_window_end_ns"].number == 16
    assert fields["formal_start_ns"].number == 17
    assert capture.STATE_PREPARING == 3
    assert capture.PREPARATION_PHASE_NONE == 0
    assert capture.PREPARATION_PHASE_GLOVE_POSTURE == 1
    assert capture.PREPARATION_PHASE_GLOVE_SAMPLING == 2
    assert capture.PREPARATION_PHASE_GLOVE_DONE == 3

    state = capture(
        capture_id="boot:take",
        state=capture.STATE_PREPARING,
        preparation_phase=capture.PREPARATION_PHASE_GLOVE_SAMPLING,
        zero_window_start_ns=9007199254740993,
        zero_window_end_ns=9007204254740993,
    )
    assert state.formal_start_ns == 0
    state.state = capture.STATE_RECORDING
    assert state.formal_start_ns == 0
    state.formal_start_ns = 9007205254740993
    decoded = capture.FromString(state.SerializeToString())
    assert decoded.zero_window_start_ns == 9007199254740993
    assert decoded.zero_window_end_ns == 9007204254740993
    assert decoded.formal_start_ns == 9007205254740993


def test_capability_has_no_board_model():
    fields = command_result_pb2.DeviceState.DESCRIPTOR.fields_by_name
    assert fields["glove_zero_before_each_capture"].number == 61
    assert "board_model" not in fields
    command = command_pb2.Command.DESCRIPTOR.fields_by_name
    assert command["set_glove_zero"].number == 59
