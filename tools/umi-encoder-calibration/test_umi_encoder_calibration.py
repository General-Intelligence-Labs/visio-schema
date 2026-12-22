"""Host tests for umi_encoder_calibration.py.

The arithmetic is tested directly. The steps run end to end against FakeUmi, a
TCP server that speaks the Visio wire format the way a UMI does: it announces
itself, streams raw encoder samples from a jaw angle the test sets, stores a
SetCalibration and reports it back, and, like the firmware, applies a stored
calibration to the jaw width it reports only after a restart. Its jaw width is
its own port of the firmware's compute_width, not the script's.
"""
import argparse
import importlib.util
import json
import os
import shlex
import socket
import subprocess
import sys
import threading
import time

import pytest
from visio_schema.foxglove.JointStates_pb2 import JointStates
from visio_schema.transport.framing import extract_frames, frame_bytes
from visio_schema.v1.calibration.encoder_pb2 import EncoderCalibration
from visio_schema.v1.control.command_pb2 import Command
from visio_schema.v1.control.command_result_pb2 import CommandResult
from visio_schema.v1.sensor.encoder_raw_pb2 import EncoderRaw, EncoderRawSample
from visio_schema.v1.service.device_info.device_info_pb2 import Channel, DeviceInfo
from visio_schema.wire.message import Message

_SCRIPT = os.path.join(os.path.dirname(__file__), "umi_encoder_calibration.py")
_spec = importlib.util.spec_from_file_location("umi_encoder_calibration", _SCRIPT)
cal = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = cal  # @dataclass looks its module up there
_spec.loader.exec_module(cal)

COUNTS = 16384
OPEN, CLOSED = 16000, 3000          # closing runs forward across the wrap point
ROOT = "/gripper_left"
NAME = "GILABS-TEST0001"


# ── arithmetic ─────────────────────────────────────────────────────────────────

def holds_of(*pairs):
    return [{"pose": pose, "raw": raw} for pose, raw in pairs]


def test_signed_takes_the_short_way_round():
    assert cal.signed(16000 - 100, COUNTS) == 15900 - COUNTS
    assert cal.signed(100 - 16000, COUNTS) == COUNTS - 15900


def test_middle_straddles_the_wrap_point():
    assert cal.middle([16380, 2, 16382], COUNTS) == 16382
    assert cal.middle([16383, 1], COUNTS) == 0


def test_calibration_runs_forward_across_the_wrap():
    got = cal.calibration_from(holds_of(("open", OPEN), ("closed", CLOSED)), COUNTS)
    assert (got.raw_open, got.raw_closed, got.invert) == (OPEN, CLOSED, False)
    assert got.range == (CLOSED - OPEN) % COUNTS
    assert cal.width_at(got, OPEN, COUNTS) == 1.0 and cal.width_at(got, CLOSED, COUNTS) == 0.0


def test_calibration_runs_backward():
    got = cal.calibration_from(holds_of(("open", 5000), ("closed", 1000)), COUNTS)
    assert (got.range, got.invert) == (4000, True)
    assert cal.width_at(got, 3000, COUNTS) == pytest.approx(0.5)


def test_width_past_an_end_reports_the_nearer_end():
    got = cal.calibration_from(holds_of(("open", 1000), ("closed", 5000)), COUNTS)
    assert cal.width_at(got, 900, COUNTS) == 1.0      # a little past open
    assert cal.width_at(got, 5200, COUNTS) == 0.0     # a little past closed


def test_closed_like_open_starts_over():
    holds = holds_of(("open", 1000))
    with pytest.raises(cal.Stop, match="did not|were not") as stop:
        cal.add_hold(holds, 1010, COUNTS)
    assert holds == [] and stop.value.next_step == "capture open"


def test_disagreeing_repeat_starts_over():
    holds = holds_of(("open", 1000), ("closed", 5000))
    with pytest.raises(cal.Stop) as stop:
        cal.add_hold(holds, 1600, COUNTS)   # 15 % of the travel off
    assert holds == [] and stop.value.next_step == "capture open"


def test_agreeing_repeats_are_kept():
    holds = []
    for raw in (1000, 5000, 1030, 4980):
        cal.add_hold(holds, raw, COUNTS)
    assert [h["pose"] for h in holds] == list(cal.SEQUENCE)


def test_chip_is_told_by_magnet_status():
    def samples(status):
        return [EncoderRawSample(angle_raw=100, magnet_status=status)]
    assert cal.encoder_counts(samples(EncoderRawSample.MAGNET_OK)) == 4096
    assert cal.encoder_counts(samples(EncoderRawSample.MAGNET_UNKNOWN)) == 16384


IP_OUTPUT = """1: lo    inet 127.0.0.1/8 scope host lo
3: wlp7s0    inet 192.168.1.53/24 brd 192.168.1.255 scope global wlp7s0
5: enx001122334455    inet 10.11.12.1/24 brd 10.11.12.255 scope global enx001122334455
"""
IFCONFIG_OUTPUT = """en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tinet6 fe80::1c2b:3a4d:5e6f:7a8b%en0 prefixlen 64 secured scopeid 0xb
\tinet 192.168.1.20 netmask 0xffffff00 broadcast 192.168.1.255
en7: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tinet 10.21.22.1 netmask 0xffffff00 broadcast 10.21.22.255
"""


@pytest.mark.parametrize("ip_text, expected", [
    (IP_OUTPUT, ["10.11.12.2"]),
    ("", ["10.21.22.2"]),            # `ip` printed nothing: fall back to ifconfig
])
def test_usb_addresses_from_ip_or_ifconfig(monkeypatch, ip_text, expected):
    monkeypatch.setattr(cal.shutil, "which", lambda tool: f"/bin/{tool}")
    outputs = {"/bin/ip": ip_text, "/bin/ifconfig": IFCONFIG_OUTPUT}
    monkeypatch.setattr(cal.subprocess, "run", lambda cmd, **_: subprocess.CompletedProcess(
        cmd, 0, stdout=outputs[cmd[0]]))
    assert cal.usb_device_addresses() == expected


def test_next_line_is_a_command_the_shell_reads_back(monkeypatch):
    monkeypatch.delenv("UV", raising=False)
    monkeypatch.setattr(sys, "argv", ["/tmp/my umi/umi_encoder_calibration.py"])
    line = cal.next_line("write", "10.1.2.2")
    assert shlex.split(line.split("Run: ", 1)[1]) == [
        sys.executable, "/tmp/my umi/umi_encoder_calibration.py", "--host", "10.1.2.2", "write"]


def test_guided_mode_needs_a_terminal(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["umi_encoder_calibration.py"])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert cal.main() == 2
    assert capsys.readouterr().out.rstrip().endswith("status")


def test_positions_expire_but_a_written_calibration_does_not(monkeypatch, tmp_path):
    monkeypatch.setattr(cal, "STATE_DIR", str(tmp_path))
    old = time.time() - cal.STALE_S - 1
    cal.save_state({"device": NAME, "started": old, "holds": [], "written": False})
    with pytest.raises(cal.Stop) as stop:
        cal.load_state(NAME)
    assert stop.value.next_step == "start"
    cal.save_state({"device": NAME, "started": old, "holds": [], "written": True})
    assert cal.resume_step(NAME) == "verify open"


# ── a fake UMI on the wire ─────────────────────────────────────────────────────

def firmware_width(stored, counts, raw):
    """visio-embedded src/config/store/encoder_position.cpp compute_width."""
    if not stored.calibrated or stored.range == 0:
        return 0.5
    if not stored.invert:
        dist = (raw - stored.raw_open + counts) % counts
    else:
        dist = (stored.raw_open - raw + counts) % counts
    if dist > stored.range:
        dist = 0 if counts - dist < stored.range // 2 else stored.range
    return min(max(1.0 - dist / stored.range, 0.0), 1.0)


class FakeUmi:
    def __init__(self, extra_devices=0, counts=COUNTS):
        self.jaw = OPEN
        self.counts = counts
        self.status = (EncoderRawSample.MAGNET_UNKNOWN if counts == 16384   # MT6701
                       else EncoderRawSample.MAGNET_OK)                    # AS5600
        self.stored = None          # what SetCalibration wrote
        self.live = None            # what the running "firmware" uses
        self.refuse = self.mute = False
        self.server = socket.socket()
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen()
        self.port = self.server.getsockname()[1]
        topics = {16: f"{ROOT}/encoder/0/raw", 17: f"{ROOT}/encoder/0/info",
                  18: f"{ROOT}/joint_states", 19: f"{ROOT}/command_result",
                  20: f"{ROOT}/camera/0"}
        self.info = DeviceInfo(device_name=NAME, firmware_version="9.9.9",
                               equipment_type="gripper",
                               channels=[Channel(id=i, topic=t) for i, t in topics.items()])
        # A headset relays each attached device's own announce, as the real one does.
        self.extra = [DeviceInfo(device_name=f"GILABS-OTHER00{i}", equipment_type="ego",
                                 channels=[Channel(id=30 + i, topic=f"/ego{i}/command_result")])
                      for i in range(extra_devices)]
        self.running = True
        self.boot = 0               # bumped by unplug(); drops every connection
        threading.Thread(target=self._accept, daemon=True).start()

    def restart(self):
        self.live = self.stored

    def unplug(self):
        self.boot += 1
        self.restart()

    def close(self):
        self.running = False
        self.server.close()

    def _accept(self):
        while self.running:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _send(self, conn, stream_id, payload):
        conn.sendall(frame_bytes(Message(stream_id=stream_id, payload=payload)))

    def _serve(self, conn):
        conn.settimeout(1)
        rx = bytearray()
        tick, boot = 0, self.boot
        try:
            while self.running and boot == self.boot:
                if tick % 10 == 0:
                    for announce in (self.info, *self.extra):
                        self._send(conn, cal.DEVICE_INFO, announce.SerializeToString())
                    if self.stored is not None:
                        self._send(conn, 17, self.stored.SerializeToString())
                raw = EncoderRaw(samples=[EncoderRawSample(angle_raw=self.jaw % self.counts,
                                                           magnet_status=self.status)])
                self._send(conn, 16, raw.SerializeToString())
                self._send(conn, 20, b"\x01" * 4000)   # video the script must ignore
                if self.live is not None and self.live.calibrated:
                    js = JointStates()
                    js.joints.add(name="gripper",
                                  position=firmware_width(self.live, self.counts, self.jaw))
                    self._send(conn, 18, js.SerializeToString())
                conn.setblocking(False)
                try:
                    rx.extend(conn.recv(4096))
                except BlockingIOError:
                    pass
                conn.settimeout(1)
                for msg in extract_frames(rx):
                    self._handle(conn, msg)
                tick += 1
                time.sleep(1 / 60)
        except OSError:
            pass
        finally:
            conn.close()

    def _handle(self, conn, msg):
        command = Command.FromString(msg.payload)
        if command.target_device != NAME or self.mute:
            return
        ok = not self.refuse
        if ok:
            self.stored = EncoderCalibration()
            self.stored.CopyFrom(command.set_calibration.encoder_info)
        reply = CommandResult(command_id=command.command_id, ok=ok,
                              error_code="" if ok else "unsupported")
        self._send(conn, 19, reply.SerializeToString())


def fast(monkeypatch, tmp_path, fake):
    monkeypatch.setattr(cal, "PORT", fake.port)
    monkeypatch.setattr(cal, "STATE_DIR", str(tmp_path))
    for name, value in (("CAPTURE_S", 0.6), ("ANNOUNCE_S", 2), ("SETTLE_S", 0.3),
                        ("INFO_S", 0.5), ("READBACK_S", 2), ("REPLY_S", 2), ("FIND_S", 0)):
        monkeypatch.setattr(cal, name, value)


@pytest.fixture
def umi(monkeypatch, tmp_path):
    fake = FakeUmi()
    fast(monkeypatch, tmp_path, fake)
    yield fake
    fake.close()


def step(name, pose=None):
    return cal.run_step(argparse.Namespace(step=name, pose=pose, host="127.0.0.1"))


def last_line(capsys):
    return capsys.readouterr().out.rstrip().splitlines()[-1]


def record(fake, capsys, open_raw, closed_raw):
    assert step("start") == 0
    for pose, jaw in zip(cal.SEQUENCE, (open_raw, closed_raw, open_raw + 20, closed_raw - 20)):
        fake.jaw = jaw
        assert step("capture", pose) == 0, capsys.readouterr().out
    assert last_line(capsys).endswith("--host 127.0.0.1 write")


def calibrate(fake, capsys, open_raw, closed_raw):
    record(fake, capsys, open_raw, closed_raw)
    assert step("write") == 0
    assert "verify open" in last_line(capsys)


def test_full_calibration(umi, capsys):
    assert step("status") == 0
    out = capsys.readouterr().out
    assert "Stored calibration: none" in out and out.rstrip().endswith("start")
    calibrate(umi, capsys, OPEN, CLOSED)
    assert (umi.stored.raw_open, umi.stored.raw_closed) == (OPEN + 10, CLOSED - 10)
    assert umi.stored.encoder_counts == COUNTS and umi.stored.calibrated

    umi.jaw = OPEN
    assert step("verify", "open") == 1                       # not restarted yet
    out = capsys.readouterr().out
    assert "not restarted" in out and "Restart the UMI" in out
    umi.restart()
    assert step("verify", "open") == 0
    umi.jaw = CLOSED
    assert step("verify", "closed") == 0
    assert "NEXT: Nothing" in last_line(capsys)
    assert step("status") == 0 and last_line(capsys).endswith("start")   # nothing left over


def test_inverted_as5600_end_to_end(monkeypatch, tmp_path, capsys):
    fake = FakeUmi(counts=4096)
    fast(monkeypatch, tmp_path, fake)
    try:
        calibrate(fake, capsys, 300, 3500)    # closing runs backward across the wrap point
        assert (fake.stored.encoder_counts, fake.stored.invert) == (4096, True)
        assert (fake.stored.raw_open, fake.stored.raw_closed, fake.stored.range) == (310, 3490, 916)
        fake.restart()
        fake.jaw = 300
        assert step("verify", "open") == 0
        fake.jaw = 3500
        assert step("verify", "closed") == 0
    finally:
        fake.close()


def test_status_resumes_a_calibration_in_progress(umi, capsys):
    step("start")
    assert step("capture", "open") == 0
    assert step("status") == 0
    assert last_line(capsys).endswith("capture closed")


def test_capture_order_is_checked_before_recording(umi, capsys):
    step("start")
    assert step("capture", "closed") == 1
    assert last_line(capsys).endswith("capture open")


def test_capture_after_every_position_goes_to_write(umi, capsys):
    step("start")
    for pose, jaw in zip(cal.SEQUENCE, (OPEN, CLOSED, OPEN, CLOSED)):
        umi.jaw = jaw
        step("capture", pose)
    assert step("capture", "closed") == 1
    assert last_line(capsys).endswith("write")


def test_moving_jaw_is_not_recorded(umi, capsys):
    step("start")
    stop = threading.Event()

    def wiggle():
        while not stop.is_set():
            umi.jaw = OPEN + (200 if umi.jaw == OPEN else 0)
            time.sleep(0.05)
    threading.Thread(target=wiggle, daemon=True).start()
    try:
        assert step("capture", "open") == 1
    finally:
        stop.set()
    out = capsys.readouterr().out
    assert "moved" in out and out.rstrip().endswith("capture open")


def test_write_needs_every_position(umi, capsys):
    step("start")
    assert step("write") == 1
    assert last_line(capsys).endswith("capture open")


def test_refused_write_stops(umi, capsys):
    umi.refuse = True
    record(umi, capsys, OPEN, CLOSED)
    assert step("write") == 1
    out = capsys.readouterr().out
    assert "refused" in out and "unsupported" in out and "NEXT: Stop here" in out


def test_unanswered_write_can_be_repeated(umi, capsys):
    umi.mute = True
    record(umi, capsys, OPEN, CLOSED)
    assert step("write") == 1
    assert last_line(capsys).endswith("write")
    umi.mute = False
    assert step("write") == 0 and umi.stored.calibrated


def test_missing_magnet_stops(umi, capsys):
    umi.status = EncoderRawSample.MAGNET_MISSING
    assert step("status") == 1
    out = capsys.readouterr().out
    assert "magnet" in out and "NEXT: Stop here" in out


def test_verify_notices_the_old_calibration_still_running(umi, capsys):
    umi.live = cal.calibration_from(    # reads 0.70 where the new one reads 1.00
        holds_of(("open", 15000), ("closed", 2000)), COUNTS)
    umi.stored = cal.calibration_from(holds_of(("open", OPEN), ("closed", CLOSED)), COUNTS)
    umi.jaw = OPEN
    assert step("verify", "open") == 1
    assert "not restarted" in capsys.readouterr().out


def test_guided_mode(umi, monkeypatch, capsys):
    """A person at a terminal who takes a second to move the jaw after each
    prompt, and unplugs the UMI when the script asks for a restart."""
    def person(prompt):
        umi.jaw = 8000                              # still on the way
        time.sleep(1)
        umi.jaw = OPEN if "OPEN" in prompt else CLOSED
        return ""
    monkeypatch.setattr("builtins.input", person)
    wait = cal.wait_for_unplug

    def unplug_then_wait(link_owner):
        umi.unplug()
        wait(link_owner)
    monkeypatch.setattr(cal, "wait_for_unplug", unplug_then_wait)
    assert cal.guided("127.0.0.1") == 0
    out = capsys.readouterr().out
    assert "Try again" not in out
    assert "Unplugged" in out and "Done: the UMI is calibrated and checked." in out
    assert (umi.stored.raw_open, umi.stored.raw_closed) == (OPEN, CLOSED)


def test_headset_is_refused(monkeypatch, tmp_path, capsys):
    fake = FakeUmi(extra_devices=1)
    fast(monkeypatch, tmp_path, fake)
    try:
        assert step("status") == 1
    finally:
        fake.close()
    assert "headset" in capsys.readouterr().out


def test_two_umis_are_refused(umi, monkeypatch, capsys):
    monkeypatch.setattr(cal, "usb_device_addresses", lambda: ["127.0.0.1", "127.0.0.1"])
    assert cal.run_step(argparse.Namespace(step="status", pose=None, host=None)) == 1
    assert "2 UMIs are plugged in" in capsys.readouterr().out


def test_nothing_plugged_in(monkeypatch, capsys):
    monkeypatch.setattr(cal, "FIND_S", 0)
    monkeypatch.setattr(cal, "host_addresses", lambda: ["192.168.1.20"])
    assert cal.run_step(argparse.Namespace(step="status", pose=None, host=None)) == 1
    out = capsys.readouterr().out
    assert "No UMI found" in out and out.rstrip().endswith("status")


def test_state_file_is_plain_json(umi, tmp_path):
    step("start")
    state = json.loads((tmp_path / f"{NAME}.json").read_text())
    assert state["device"] == NAME and state["holds"] == [] and state["counts"] == COUNTS
