"""breaking_waivers.py is the field-scoped waiver filter behind `make breaking`:
it drops ONLY the specific reviewed changes in its WAIVERS table and fails on
every other wire-breaking change. Guard both directions — a real break must not
be swallowed (fail-open), and the sanctioned change must pass.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_FILTER = _REPO / "scripts" / "breaking_waivers.py"

_IMU = "proto/visio_schema/v1/calibration/imu.proto"
_FRAME_INFO = "proto/visio_schema/v1/sensor/camera_frame_info.proto"
_CAMERA = "visio_schema/v1/control/camera_sensor.proto"
_STATE = "proto/visio_schema/v1/control/command_result.proto"


def _err(path: str, message: str, type_: str = "FIELD_NO_DELETE") -> dict:
    return {"path": path, "type": type_, "start_line": 26, "message": message}


def _deleted(num: int, name: str, message: str = "ImuCalibration") -> dict:
    return _err(_IMU, f'Previously present field "{num}" with name "{name}" '
                      f'on message "{message}" was deleted.')


def _run(errors: list[dict]) -> subprocess.CompletedProcess:
    stdin = "".join(json.dumps(e) + "\n" for e in errors)
    return subprocess.run([sys.executable, str(_FILTER)], input=stdin,
                          capture_output=True, text=True)


def test_empty_input_passes() -> None:
    assert _run([]).returncode == 0


def _camera_errors() -> list[dict]:
    return [
        {
            "type": "FILE_NO_DELETE",
            "message": f'Previously present file "{_CAMERA}" was deleted.',
        },
        _err(_STATE, 'Previously present field "59" with name '
             '"camera_sensors" on message "DeviceState" was deleted.'),
    ]


def test_camera_removal_is_waived() -> None:
    result = _run(_camera_errors())
    assert result.returncode == 0
    assert "2 error(s) waived" in result.stdout
    assert _CAMERA in result.stdout
    assert "camera_sensors" in result.stdout


def test_file_waiver_is_exact() -> None:
    original = _camera_errors()[0]
    for change in (
        {"message": 'Previously present file "other.proto" was deleted.'},
        {"message": original["message"] + " Different diagnostic."},
        {"type": "PACKAGE_NO_DELETE"},
        {"path": "proto/other.proto"},
    ):
        result = _run([dict(original, **change)])
        assert result.returncode == 1, change
        assert "un-waived" in result.stderr
        assert "Traceback" not in result.stderr


def test_file_waiver_accepts_known_path() -> None:
    error = dict(_camera_errors()[0], path=f"proto/{_CAMERA}")
    assert _run([error]).returncode == 0


def test_camera_field_waiver_is_exact() -> None:
    original = _camera_errors()[1]
    for change in (
        {"path": "proto/other.proto"},
        {"type": "FIELD_SAME_TYPE"},
        {"message": original["message"].replace('"59"', '"60"')},
        {"message": original["message"].replace(
            '"camera_sensors"', '"other"')},
        {"message": original["message"].replace(
            '"DeviceState"', '"OtherState"')},
        {"message": original["message"] + " Another diagnostic."},
        {"message": original["message"].replace("was deleted", "was changed")},
    ):
        result = _run([dict(original, **change)])
        assert result.returncode == 1, change
        assert "un-waived" in result.stderr


def test_field_waiver_needs_path() -> None:
    error = {k: v for k, v in _camera_errors()[1].items() if k != "path"}
    result = _run([error])
    assert result.returncode == 1
    assert "un-waived" in result.stderr
    assert "Traceback" not in result.stderr


def test_missing_path_still_reports_failure() -> None:
    unknown = {"type": "NEW_RULE", "message": "Unrecognized diagnostic"}
    result = _run([*_camera_errors(), unknown])
    assert result.returncode == 1
    assert "2 error(s) waived" in result.stdout
    assert "Unrecognized diagnostic" in result.stderr
    assert "Traceback" not in result.stderr


def test_sanctioned_slim_is_waived() -> None:
    # The exact deletions the 0.6.0 ImuCalibration slim makes.
    errors = [_deleted(n, f"f{n}") for n in
              (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 15, 17, 19, 20, 22, 23)]
    r = _run(errors)
    assert r.returncode == 0
    assert "19 error(s) waived" in r.stdout


def test_camera_frame_info_trim_is_waived() -> None:
    """The 0.7.0 single-join-key trim: frame_id (2) and vi_time_ref (4)."""
    errors = [_err(_FRAME_INFO, f'Previously present field "{n}" with name "{name}" '
                                f'on message "CameraFrameInfo" was deleted.')
              for n, name in ((2, "frame_id"), (4, "vi_time_ref"))]
    r = _run(errors)
    assert r.returncode == 0
    assert "2 error(s) waived" in r.stdout


def test_camera_frame_info_raw_fields_retirement_is_waived() -> None:
    """0.10.0: the raw fields 3 and 5-13 give way to producer-computed timing."""
    errors = [_err(_FRAME_INFO, f'Previously present field "{n}" with name "f{n}" '
                                f'on message "CameraFrameInfo" was deleted.')
              for n in (3, 5, 6, 7, 8, 9, 10, 11, 12, 13)]
    r = _run(errors)
    assert r.returncode == 0
    assert "10 error(s) waived" in r.stdout


def test_deleting_a_kept_camera_frame_info_field_fails() -> None:
    """The waivers are scoped to the reviewed tags — losing the join key or any
    current field (14-18) must still fail the gate."""
    for num, name in ((1, "timestamp"), (14, "exposure_us"), (18, "readout_direction")):
        r = _run([_err(_FRAME_INFO, f'Previously present field "{num}" with name '
                                    f'"{name}" on message "CameraFrameInfo" '
                                    'was deleted.')])
        assert r.returncode == 1, num
        assert "un-waived" in r.stderr


def test_unwaived_deletion_in_same_message_fails() -> None:
    # A field NOT in the waiver set (14 is a kept field) must survive.
    r = _run([_deleted(14, "accel_noise_density")])
    assert r.returncode == 1
    assert "un-waived" in r.stderr


def test_deletion_in_other_file_fails() -> None:
    r = _run([_err("proto/visio_schema/v1/service/device_info/device_info.proto",
                   'Previously present field "1" with name "id" '
                   'on message "Channel" was deleted.')])
    assert r.returncode == 1


def test_waived_number_in_different_message_fails() -> None:
    # Same file, same number as a waived field, but a DIFFERENT message: the
    # waiver is pinned to ImuCalibration and must not leak to a future message.
    r = _run([_deleted(3, "foo", message="ImuStatus")])
    assert r.returncode == 1
    assert "un-waived" in r.stderr


_COMMAND = "proto/visio_schema/v1/control/command.proto"


_TO_EXPLICIT = ('from "optional with implicit presence" '
                'to "optional with explicit presence"')


def _presence(num: int, message: str, transition: str = _TO_EXPLICIT) -> dict:
    return _err(_COMMAND, f'Field "{num}" with name "f{num}" on message '
                          f'"{message}" changed cardinality {transition}.',
                type_="FIELD_SAME_CARDINALITY")


def test_settings_presence_change_is_waived() -> None:
    """0.10.0: the settings commands' fields gained explicit presence."""
    errors = ([_presence(n, "SetRecordingMeta") for n in range(1, 9)]
              + [_presence(n, "SetTime") for n in (3, 4)]
              + [_presence(n, m) for m in ("SetStorage", "TestStorage")
                 for n in range(1, 8)])
    r = _run(errors)
    assert r.returncode == 0
    assert "24 error(s) waived" in r.stdout


def test_presence_change_outside_the_waived_fields_fails() -> None:
    # SetTime's other fields kept implicit presence; a change there is new.
    r = _run([_presence(1, "SetTime")])
    assert r.returncode == 1
    assert "un-waived" in r.stderr


def test_presence_change_in_an_unwaived_message_fails() -> None:
    r = _run([_presence(1, "ConnectWifi")])
    assert r.returncode == 1
    assert "un-waived" in r.stderr


def test_presence_waiver_only_covers_implicit_to_explicit() -> None:
    # Once 0.10.0 is the baseline, dropping `optional` again reports the same
    # rule on the same field — and that one is a behaviour break.
    for transition in (
        'from "optional with explicit presence" '
        'to "optional with implicit presence"',
        'from "optional with explicit presence" to "repeated"',
    ):
        r = _run([_presence(1, "SetStorage", transition)])
        assert r.returncode == 1, transition
        assert "un-waived" in r.stderr


def test_other_rules_on_presence_waived_fields_fail() -> None:
    for rule, text in (
        ("FIELD_NO_DELETE", 'Previously present field "1" with name '
                            '"endpoint_url" on message "SetStorage" was '
                            'deleted.'),
        ("FIELD_SAME_TYPE", 'Field "1" with name "endpoint_url" on message '
                            '"SetStorage" changed type from "string" to '
                            '"bytes".'),
    ):
        r = _run([_err(_COMMAND, text, type_=rule)])
        assert r.returncode == 1, rule
        assert "un-waived" in r.stderr


def test_unwaived_rule_on_a_waived_number_fails() -> None:
    # A type change carries a waived field number but a different rule id.
    r = _run([_err(_IMU, 'Field "3" with name "accel_bias_x" on message '
                         '"ImuCalibration" changed type from "double" to "float".',
                   type_="FIELD_SAME_TYPE")])
    assert r.returncode == 1
