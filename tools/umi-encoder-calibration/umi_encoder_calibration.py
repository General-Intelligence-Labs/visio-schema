#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10,<3.14"
# dependencies = ["visio-schema==0.9.1"]
# ///
"""Recalibrate the jaw encoder of a GI Labs UMI gripper.

A magnetic encoder in the UMI reads the jaw angle. The UMI turns that angle
into a jaw width, from 1.0 (fully open) to 0.0 (fully closed), using the two
end positions stored on it. When the width no longer reaches 1.0 or 0.0, record
the two end positions again with this script.

    uv run umi_encoder_calibration.py             guided, for a person at a terminal
    uv run umi_encoder_calibration.py status      one step at a time, for an AI agent

Plug the UMI's USB-C port straight into this computer, not into the headset.
README.md has the details, including the steps for AI agents.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Callable

try:
    from visio_schema import command_message
    from visio_schema.foxglove.JointStates_pb2 import JointStates
    from visio_schema.transport.framing import extract_frames, frame_bytes
    from visio_schema.v1.calibration.encoder_pb2 import EncoderCalibration
    from visio_schema.v1.control.command_pb2 import Command, SetCalibration
    from visio_schema.v1.control.command_result_pb2 import CommandResult
    from visio_schema.v1.sensor.encoder_raw_pb2 import EncoderRaw, EncoderRawSample
    from visio_schema.v1.service.device_info.device_info_pb2 import DeviceInfo
    from visio_schema.wire.control import DEVICE_INFO
except ImportError as error:
    sys.exit(f"Missing dependency ({error}). Run this script with:\n"
             "    uv run umi_encoder_calibration.py\n"
             "or install the package first (Python 3.10 to 3.13):\n"
             "    python3 -m pip install visio-schema==0.9.1")

PORT = 50001                 # the UMI's Visio bus, on its USB network link
FIND_S = 60                  # a UMI needs about 30 s to start after it is plugged in
ANNOUNCE_S = 6               # a device announces itself about once a second
SETTLE_S = 2                 # after the first announce, listen this long for others
INFO_S = 2.5                 # the UMI reports its stored calibration once a second
CAPTURE_S = 2.0              # how long each held position is recorded
MIN_RATE_HZ = 10             # the encoder reports 30 times a second
REPLY_S = 10                 # how long the UMI may take to accept a calibration
READBACK_S = 5               # how long it may take to report the new one back
SILENT_S = 3                 # this long without data means the UMI was unplugged
STALE_S = 30 * 60            # recorded positions older than this are discarded

# Acceptance limits as fractions of one encoder turn, so they hold for either
# chip. They are the limits the factory calibration uses.
HOLD_SPREAD = 64 / 16384     # how far the reading may wander while the jaw is held
MIN_TRAVEL = 256 / 16384     # how far apart OPEN and CLOSED must be at least
REPEAT_TURNS = 64 / 16384    # repeated holds of one position must agree to this,
REPEAT_SHARE = 0.05          # or to this share of the jaw travel if that is larger
VERIFY_MARGIN = 0.07         # after the restart, OPEN reads >= 0.93 and CLOSED <= 0.07
RESTART_MARGIN = 0.03        # a width further than this from the stored values is stale

SEQUENCE = ("open", "closed", "open", "closed")
HOLD = {
    "open": "Hold the UMI's jaws fully OPEN, as wide as they go, and keep them still.",
    "closed": "Squeeze the UMI's jaws fully CLOSED, tips touching, and keep squeezing.",
}
STATE_DIR = os.path.join(tempfile.gettempdir(), "umi-encoder-calibration")

CONNECT = (
    "Unplug the UMI from the headset and plug its USB-C port straight into this "
    "computer with a USB cable, then wait 30 seconds for it to start.")
NOT_FOUND = (f"No UMI found. {CONNECT} If it is plugged in and still not found, see "
             "Troubleshooting in README.md.")
HEADSET = f"This is the headset, not a UMI. {CONNECT} Calibrate one UMI at a time."
RESTART = (
    "Restart the UMI: unplug its USB cable from this computer, wait 5 seconds, plug "
    "it back in and wait 30 seconds. The UMI loads its calibration when it starts.")
NOT_RESTARTED = "The UMI has not restarted since the calibration was stored."


class Stop(Exception):
    """A problem the person can fix. The message says how; `next_step` is the
    step to run once it is fixed (None: stop and report it)."""

    def __init__(self, message: str, next_step: str | None = None):
        super().__init__(message)
        self.next_step = next_step


# ── circular encoder arithmetic ────────────────────────────────────────────────

def signed(delta: int, counts: int) -> int:
    """`delta` taken the short way round the circle: -counts/2 .. counts/2."""
    return (delta + counts // 2) % counts - counts // 2


def middle(values: list[int], counts: int) -> int:
    """Median of readings that may straddle the encoder's wrap-around point."""
    offsets = [signed(v - values[0], counts) for v in values]
    return (values[0] + round(statistics.median(offsets))) % counts


def spread(values: list[int], counts: int) -> int:
    offsets = [signed(v - values[0], counts) for v in values]
    return max(offsets) - min(offsets)


def width_at(cal: EncoderCalibration, raw: int, counts: int) -> float:
    """The jaw width the UMI reports for `raw` under `cal` (1 = open, 0 = closed),
    as the firmware computes it."""
    dist = ((cal.raw_open - raw) if cal.invert else (raw - cal.raw_open)) % counts
    if dist > cal.range:  # past an end stop: report the nearer end
        dist = 0 if counts - dist < cal.range // 2 else cal.range
    return 1.0 - dist / cal.range


def calibration_from(holds: list[dict], counts: int) -> EncoderCalibration:
    raw_open = middle([h["raw"] for h in holds if h["pose"] == "open"], counts)
    raw_closed = middle([h["raw"] for h in holds if h["pose"] == "closed"], counts)
    ahead = (raw_closed - raw_open) % counts
    invert = ahead > counts / 2  # closing turns the encoder backwards
    travel = counts - ahead if invert else ahead
    return EncoderCalibration(raw_open=raw_open, raw_closed=raw_closed, range=travel,
                              invert=invert, calibrated=True, encoder_counts=counts)


def next_pose(holds: list[dict]) -> str | None:
    return SEQUENCE[len(holds)] if len(holds) < len(SEQUENCE) else None


def add_hold(holds: list[dict], raw: int, counts: int) -> None:
    """Accept the next held position in SEQUENCE, or raise Stop saying what to
    redo. A hold that contradicts an earlier one starts the recording over,
    because one of them was not at the end stop and there is no telling which."""
    pose = next_pose(holds)
    first_open = holds[0]["raw"] if holds else raw
    if pose == "closed" and abs(signed(raw - first_open, counts)) < MIN_TRAVEL * counts:
        holds.clear()
        raise Stop("CLOSED reads the same as OPEN, so the jaws were not squeezed closed, "
                   "or were not fully open before. Starting the recording over from OPEN.",
                   "capture open")
    earlier = [h["raw"] for h in holds if h["pose"] == pose]
    if earlier:
        travel = abs(signed(holds[1]["raw"] - first_open, counts))
        limit = max(REPEAT_TURNS * counts, REPEAT_SHARE * travel)
        if abs(signed(raw - earlier[0], counts)) > limit:
            holds.clear()
            raise Stop(f"The two {pose.upper()} positions do not match, so one of them was "
                       "not at the end. Starting the recording over from OPEN; push the "
                       "jaws all the way to each end every time.", "capture open")
    holds.append({"pose": pose, "raw": raw})


# ── talking to the UMI ─────────────────────────────────────────────────────────

class Link:
    """One TCP connection to a device's Visio bus."""

    def __init__(self, host: str):
        self.host = host
        self.sock = socket.create_connection((host, PORT), timeout=2)
        self.sock.settimeout(0.2)
        self.rx = bytearray()
        self.topics: dict[int, str] = {}
        self.devices: dict[str, DeviceInfo] = {}  # a headset relays its limbs' too
        self.sock.sendall(b"\x00")  # end any half frame a previous client left

    def close(self) -> None:
        self.sock.close()

    def poll(self) -> list[tuple[str, bytes]]:
        """One read: the (topic, payload) data messages it completed, maybe none."""
        try:
            data = self.sock.recv(65536)
        except socket.timeout:
            return []
        except OSError as error:
            raise Stop("Lost the connection to the UMI. Check its cable is plugged in.",
                       "status") from error
        if not data:
            raise Stop("The UMI closed the connection. Check its cable is plugged in.",
                       "status")
        self.rx.extend(data)
        out = []
        for msg in extract_frames(self.rx):
            if msg.stream_id == DEVICE_INFO:
                info = DeviceInfo.FromString(msg.payload)
                self.devices[info.device_name] = info
                self.topics.update({ch.id: ch.topic for ch in info.channels})
            elif msg.stream_id in self.topics:
                out.append((self.topics[msg.stream_id], msg.payload))
        return out

    def send(self, command: Command) -> None:
        self.sock.sendall(frame_bytes(command_message(command)))


@dataclass
class Reading:
    raws: list[int]
    counts: int                          # the chip's readings per turn
    stored: EncoderCalibration | None
    widths: list[float]                  # empty until a calibrated UMI starts

    def held(self, retry: str) -> int:
        """The position the jaw was held at, or Stop if it moved."""
        if spread(self.raws, self.counts) > HOLD_SPREAD * self.counts:
            raise Stop("The jaws moved while the position was being recorded. Hold them "
                       "firmly against the end and keep them still until told to let go.",
                       retry)
        return middle(self.raws, self.counts)


@dataclass
class Umi:
    link: Link
    name: str      # e.g. GILABS-AB12CD34; commands are addressed to it
    firmware: str
    root: str      # topic root, e.g. "/gripper_left"
    encoder: str   # the encoder's topic prefix, e.g. "/gripper_left/encoder/0"

    @property
    def label(self) -> str:
        side = self.root.rpartition("_")[2]
        return f"{self.name} ({side} hand)" if side in ("left", "right") else self.name

    @property
    def index(self) -> int:
        return int(self.encoder.rpartition("/")[2])

    def collect(self, topics: tuple[str, ...], seconds: float) -> dict[str, list[bytes]]:
        """Every payload on `topics` over the next `seconds`."""
        got: dict[str, list[bytes]] = {t: [] for t in topics}
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            for topic, payload in self.link.poll():
                if topic in got:
                    got[topic].append(payload)
        return got

    def wait_for(self, topic: str, seconds: float, accept: Callable[[bytes], object]):
        """The first non-None `accept(payload)` on `topic` within `seconds`, else None."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            for t, payload in self.link.poll():
                found = accept(payload) if t == topic else None
                if found is not None:
                    return found
        return None

    def stored(self) -> EncoderCalibration | None:
        """The calibration stored on the UMI, None if it has none."""
        return self.wait_for(f"{self.encoder}/info", INFO_S, EncoderCalibration.FromString)

    def look(self, seconds: float) -> Reading:
        """`seconds` of encoder samples, with the jaw widths and stored
        calibration the UMI reported meanwhile."""
        raw, info = f"{self.encoder}/raw", f"{self.encoder}/info"
        joints = f"{self.root}/joint_states"
        got = self.collect((raw, info, joints), seconds)
        samples = [s for p in got[raw] for s in EncoderRaw.FromString(p).samples]
        if len(samples) < MIN_RATE_HZ * seconds:
            raise Stop(f"The UMI is not reporting its jaw encoder ({len(samples)} readings "
                       f"in {seconds:g} s). Unplug the UMI, plug it back in and wait 30 "
                       "seconds. If this keeps happening, contact GI Labs support.", "status")
        if any(s.magnet_status == EncoderRawSample.MAGNET_MISSING for s in samples):
            raise Stop("The encoder cannot detect its magnet. The magnet may have come "
                       "loose; contact GI Labs support.")
        stored = EncoderCalibration.FromString(got[info][-1]) if got[info] else self.stored()
        widths = [j.position for p in got[joints] for j in JointStates.FromString(p).joints[:1]]
        return Reading([s.angle_raw for s in samples], encoder_counts(samples), stored, widths)


def encoder_counts(samples: list) -> int:
    """Readings per encoder turn, as the firmware divides by: the UMI reports
    magnet status UNKNOWN for the MT6701 (16384), which has no status register,
    and always a real status for the AS5600 (4096)."""
    mt6701 = any(s.magnet_status == EncoderRawSample.MAGNET_UNKNOWN for s in samples)
    return 16384 if mt6701 else 4096


def host_addresses() -> list[str]:
    """This computer's IPv4 addresses, from `ip` (Linux) or `ifconfig` (macOS)."""
    for tool, args in (("ip", ["-4", "-o", "addr", "show"]), ("ifconfig", [])):
        exe = shutil.which(tool) or next(
            (p for p in (f"/sbin/{tool}", f"/usr/sbin/{tool}") if os.path.exists(p)), None)
        if not exe:
            continue
        try:
            text = subprocess.run([exe, *args], capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        found = re.findall(r"\binet (\d+\.\d+\.\d+\.\d+)", text)
        if found:
            return found
    return []


def usb_device_addresses() -> list[str]:
    """Where a UMI plugged into this computer answers. It lends this computer
    10.x.y.1 on its USB network link and sits at 10.x.y.2 itself."""
    found = set()
    for address in host_addresses():
        octets = address.split(".")
        if octets[0] == "10" and octets[3] == "1":
            found.add(f"10.{octets[1]}.{octets[2]}.2")
    return sorted(found)


def identify(host: str) -> Umi | str | None:
    """The UMI at `host`; or why the device there is not one; or None if
    nothing answers."""
    try:
        link = Link(host)
    except OSError:
        return None
    try:
        deadline = time.monotonic() + ANNOUNCE_S
        first = None
        while time.monotonic() < deadline:
            link.poll()
            if link.devices and first is None:
                first = time.monotonic()
            if first is not None and time.monotonic() - first > SETTLE_S:
                break  # long enough to hear a headset relay its limbs' announces
    except Stop:
        link.close()
        return None
    infos = list(link.devices.values())
    encoders = [ch.topic for info in infos[:1] for ch in info.channels
                if re.fullmatch(r"/[^/]+/encoder/\d+/raw", ch.topic)]
    reason = None
    if not infos:
        reason = f"A device at {host} answered but did not say what it is."
    elif len(infos) > 1:  # each device announces itself; only a headset relays others
        reason = HEADSET
    elif len(encoders) != 1:
        reason = f"{infos[0].device_name} is connected, but it is not a UMI. {CONNECT}"
    if reason:
        link.close()
        return reason
    encoder = encoders[0].rpartition("/")[0]
    root = encoder.split("/encoder/")[0]
    return Umi(link, infos[0].device_name, infos[0].firmware_version, root, encoder)


def find_umi(host: str | None) -> Umi:
    """The one UMI plugged into this computer. Waits up to FIND_S for it to start."""
    deadline = time.monotonic() + FIND_S
    said = False
    while True:
        umis, reasons = [], []
        for address in [host] if host else usb_device_addresses():
            found = identify(address)
            if isinstance(found, Umi):
                umis.append(found)
            elif found:
                reasons.append(found)
        if len(umis) == 1:
            return umis[0]
        if len(umis) > 1:
            for umi in umis:
                umi.link.close()
            raise Stop(f"{len(umis)} UMIs are plugged in ({', '.join(u.label for u in umis)}). "
                       "Unplug all but the one to calibrate.", "status")
        if time.monotonic() >= deadline:
            raise Stop(reasons[0] if reasons else NOT_FOUND, "status")
        if not said:
            print("Looking for the UMI (it can take 30 seconds to start)...", flush=True)
            said = True
        time.sleep(2)


# ── calibration state between steps ───────────────────────────────────────────

def state_path(name: str) -> str:
    return os.path.join(STATE_DIR, re.sub(r"[^\w.-]", "_", name) + ".json")


def load_state(name: str) -> dict:
    """The calibration in progress for `name`. Positions expire after STALE_S;
    a written calibration stays until it is checked."""
    try:
        with open(state_path(name)) as f:
            state = json.load(f)
        fresh = state["written"] or time.time() - state["started"] < STALE_S
    except (OSError, ValueError, KeyError):
        fresh = False
    if not fresh:
        raise Stop(f"No calibration is in progress for {name}.", "start")
    return state


def save_state(state: dict) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(state_path(state["device"]), "w") as f:
        json.dump(state, f, indent=1)


def resume_step(name: str) -> str:
    """Where a calibration of `name` stands: the step to run next."""
    try:
        state = load_state(name)
    except Stop:
        return "start"
    if state["written"]:
        return "verify open"
    pose = next_pose(state["holds"])
    return f"capture {pose}" if pose else "write"


def describe(cal: EncoderCalibration | None) -> str:
    if cal is None or not cal.calibrated:
        return "none (the UMI does not report a jaw width until it is calibrated)"
    text = f"open {cal.raw_open}, closed {cal.raw_closed}, travel {cal.range}"
    if cal.encoder_counts:
        text += (f" of {cal.encoder_counts} "
                 f"({cal.range * 360 / cal.encoder_counts:.1f} degrees)")
    return text


# ── steps ──────────────────────────────────────────────────────────────────────

def step_status(umi: Umi, _pose: str | None = None) -> str:
    seen = umi.look(CAPTURE_S)
    print(f"UMI found:          {umi.label}, firmware {umi.firmware}, at {umi.link.host}")
    print(f"Encoder:            working, reading {seen.raws[-1]} of {seen.counts}")
    print(f"Stored calibration: {describe(seen.stored)}")
    if seen.widths:
        print(f"Jaw width now:      {seen.widths[-1]:.2f}  (1.00 = fully open, 0.00 = fully closed)")
    step = resume_step(umi.name)
    if step != "start":
        print(f"A calibration of this UMI is in progress; it continues with: {step}")
    return step


def step_start(umi: Umi, _pose: str | None = None) -> str:
    seen = umi.look(1.0)
    save_state({"device": umi.name, "counts": seen.counts, "started": time.time(),
                "holds": [], "written": False, "before": describe(seen.stored)})
    print(f"Calibrating {umi.label}. Current calibration: {describe(seen.stored)}")
    return "capture open"


def step_capture(umi: Umi, pose: str) -> str:
    state = load_state(umi.name)
    holds = state["holds"]
    expected = next_pose(holds)
    if state["written"] or expected is None:
        raise Stop("All positions are recorded already.",
                   "verify open" if state["written"] else "write")
    if pose != expected:
        raise Stop(f"The next position to record is {expected.upper()}, not {pose.upper()}.",
                   f"capture {expected}")
    print(f"Recording the {pose.upper()} position for {CAPTURE_S:g} seconds...", flush=True)
    raw = umi.look(CAPTURE_S).held(f"capture {pose}")
    try:
        add_hold(holds, raw, state["counts"])
    finally:
        save_state(state)  # add_hold may have started the recording over
    print(f"Recorded {pose.upper()} ({len(holds)} of {len(SEQUENCE)}): reading {raw}. "
          "The jaws can be let go.")
    return resume_step(umi.name)


def step_write(umi: Umi, _pose: str | None = None) -> str:
    state = load_state(umi.name)
    pose = next_pose(state["holds"])
    if pose:
        raise Stop(f"Not all positions are recorded yet ({len(state['holds'])} of "
                   f"{len(SEQUENCE)}).", f"capture {pose}")
    cal = calibration_from(state["holds"], state["counts"])
    write_calibration(umi, cal)
    state["written"] = True
    save_state(state)
    print(f"Written to {umi.label} and read back: {describe(cal)}")
    print(f"Before:  {state['before']}")
    return "restart"


def write_calibration(umi: Umi, cal: EncoderCalibration) -> None:
    """Store `cal` on the UMI, then wait until it reports exactly that back."""
    result_topic = f"{umi.root}/command_result"
    if result_topic not in umi.link.topics.values():
        raise Stop(f"{umi.name} does not accept commands. Update its firmware or contact "
                   "GI Labs support.")
    command = Command(target_device=umi.name, command_id=time.time_ns() // 1000)
    command.set_calibration.CopyFrom(SetCalibration(
        sensor_kind=SetCalibration.ENCODER, sensor_index=umi.index, encoder_info=cal))
    umi.link.send(command)

    def reply_to_this(payload: bytes) -> CommandResult | None:
        result = CommandResult.FromString(payload)
        return result if result.command_id == command.command_id else None
    reply = umi.wait_for(result_topic, REPLY_S, reply_to_this)
    if reply is None:
        raise Stop(f"The UMI did not answer within {REPLY_S} s.", "write")
    if not reply.ok:
        raise Stop(f"The UMI refused the calibration: {reply.error_code} "
                   f"{reply.error_message}. Contact GI Labs support with this message.")
    readback = umi.wait_for(f"{umi.encoder}/info", READBACK_S,
                            lambda p: True if EncoderCalibration.FromString(p) == cal else None)
    if readback is None:
        raise Stop("The UMI accepted the calibration but did not report it back.", "write")


def step_verify(umi: Umi, pose: str) -> str:
    retry = f"verify {pose}"
    print(f"Checking the {pose.upper()} position for {CAPTURE_S:g} seconds...", flush=True)
    seen = umi.look(CAPTURE_S)
    if seen.stored is None or not seen.stored.calibrated:
        raise Stop(f"{umi.name} has no stored calibration.", "start")
    if not seen.widths:  # a UMI that started uncalibrated reports no width
        raise Stop(NOT_RESTARTED, "restart")
    raw = seen.held(retry)
    width = statistics.median(seen.widths)
    if abs(width - width_at(seen.stored, raw, seen.counts)) > RESTART_MARGIN:
        raise Stop(NOT_RESTARTED, "restart")
    bound = 1 - VERIFY_MARGIN if pose == "open" else VERIFY_MARGIN
    print(f"{pose.upper()} reads a jaw width of {width:.2f} "
          f"(expected {'at least' if pose == 'open' else 'at most'} {bound:.2f}). "
          "The jaws can be let go.")
    if (width < bound) if pose == "open" else (width > bound):
        raise Stop(f"{pose.upper()} is outside the expected range. Make sure the jaws are "
                   f"fully {pose} and check again. If it fails twice, calibrate again from "
                   "the start.", retry)
    if pose == "open":
        return "verify closed"
    try:
        os.remove(state_path(umi.name))
    except FileNotFoundError:
        pass  # checked a calibration that was not written from this computer
    return "done"


STEPS: dict[str, Callable[[Umi, str | None], str]] = {
    "status": step_status, "start": step_start, "capture": step_capture,
    "write": step_write, "verify": step_verify,
}


# ── step mode, for an AI agent ─────────────────────────────────────────────────

def run_command(host: str | None = None) -> str:
    """How this script was started, so a NEXT line can say how to run it again."""
    uv = os.environ.get("UV")  # set by `uv run`
    parts = [uv, "run"] if uv else [sys.executable]
    parts.append(sys.argv[0])
    if host:
        parts += ["--host", host]
    return shlex.join(parts)


def next_line(step: str | None, host: str | None = None) -> str:
    """What an agent tells the person, and then runs, after a step."""
    run = run_command(host)
    if step is None:
        return "NEXT: Stop here. Tell the person the problem above; GI Labs support can help."
    if step == "done":
        return "NEXT: Nothing. The UMI is calibrated and checked. Tell the person it is done."
    if step == "restart":
        return (f"NEXT: Ask the person to do this: {RESTART} When they have, ask them: "
                f"\"{HOLD['open']} Keep holding until I tell you to let go.\" Wait until "
                f"they say they are holding it, then run: {run} verify open")
    pose = step.partition(" ")[2]
    if pose:
        return (f"NEXT: Ask the person: \"{HOLD[pose]} Keep holding until I tell you to "
                f"let go.\" Wait until they say they are holding it, then run: {run} {step}")
    if step == "status":
        return f"NEXT: Sort out the problem above with the person, then run: {run} status"
    return f"NEXT: Run: {run} {step}"


def run_step(args: argparse.Namespace) -> int:
    try:
        umi = find_umi(args.host)
        try:
            step = STEPS[args.step](umi, getattr(args, "pose", None))
        finally:
            umi.link.close()
    except Stop as stop:
        print(f"PROBLEM: {stop}")
        print(next_line(stop.next_step, args.host))
        return 1
    print(next_line(step, args.host))
    return 0


# ── guided mode, for a person at a terminal ────────────────────────────────────

def ask(umi: Umi, text: str) -> None:
    """Prompt the person. The UMI is read meanwhile, so the hold that follows
    is recorded fresh and the UMI is not left sending into a full connection."""
    done, failed = threading.Event(), []

    def drain() -> None:
        try:
            while not done.is_set():
                umi.link.poll()
        except Stop as stop:
            failed.append(stop)
    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    try:
        input(f"\n{text}\n  Press Enter while holding it there. ")
    finally:
        done.set()
        reader.join()
    if failed:
        raise failed[0]


def retried(stop: Stop, *steps: str) -> None:
    """Print a problem the person can retry on the spot; re-raise any other."""
    if stop.next_step not in steps:
        raise stop
    print(f"  Try again: {stop}")


def wait_for_unplug(umi: Umi) -> None:
    """Return once the UMI stops sending, i.e. its cable was pulled."""
    heard = time.monotonic()
    try:
        while time.monotonic() - heard < SILENT_S:
            if umi.link.poll():
                heard = time.monotonic()
    except Stop:
        pass
    umi.link.close()


def restarted(umi: Umi, host: str | None) -> Umi:
    """Have the person restart `umi`; return it once it is back."""
    print(f"\n{RESTART}")
    wait_for_unplug(umi)
    print("Unplugged. Plug it back in now.")
    back = find_umi(host)
    if back.name != umi.name:
        back.link.close()
        raise Stop(f"{back.label} is plugged in now, not {umi.label}. Plug {umi.name} back "
                   "in and run this script again to check it.")
    return back


def guided(host: str | None) -> int:
    print("UMI jaw encoder calibration. Press Ctrl+C at any time to quit; nothing is "
          "changed on the UMI until the positions are all recorded.\n")
    try:
        umi = find_umi(host)
        step_status(umi)
        step_start(umi)
        while (step := resume_step(umi.name)).startswith("capture "):
            pose = step.partition(" ")[2]
            ask(umi, f"Position {len(load_state(umi.name)['holds']) + 1} of "
                     f"{len(SEQUENCE)}: {HOLD[pose]}")
            try:
                step_capture(umi, pose)
            except Stop as stop:
                retried(stop, "capture open", "capture closed")
        step_write(umi)
        umi = restarted(umi, host)
        for pose in ("open", "closed"):
            failures = 0
            while True:
                ask(umi, f"Check: {HOLD[pose]}")
                try:
                    step_verify(umi, pose)
                    break
                except Stop as stop:
                    if stop.next_step == "restart":
                        print(f"  {stop}")
                        umi = restarted(umi, host)
                        continue
                    failures += 1
                    if failures == 2:
                        raise
                    retried(stop, f"verify {pose}")
        umi.link.close()
    except Stop as stop:
        print(f"\nPROBLEM: {stop}")
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nStopped.")
        return 1
    print("\nDone: the UMI is calibrated and checked.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Recalibrate a GI Labs UMI gripper's jaw encoder. With no step, "
                    "runs the guided mode for a person at a terminal.")
    parser.add_argument("--host", help="the UMI's address, if it is not found by itself")
    steps = parser.add_subparsers(dest="step", metavar="STEP")
    steps.add_parser("status", help="find the UMI, show its encoder and calibration, "
                                    "and where a calibration in progress stands")
    steps.add_parser("start", help="begin a new calibration (forgets earlier positions)")
    steps.add_parser("capture", help="record a held jaw position").add_argument(
        "pose", choices=("open", "closed"))
    steps.add_parser("write", help="store the recorded positions on the UMI")
    steps.add_parser("verify", help="after the restart, check a held jaw position").add_argument(
        "pose", choices=("open", "closed"))
    args = parser.parse_args()
    if args.step:
        return run_step(args)
    if not sys.stdin.isatty():
        print("The guided mode needs a person at a terminal. An AI agent runs the steps "
              "one at a time instead; see README.md.")
        print(f"NEXT: Run: {run_command(args.host)} status")
        return 2
    return guided(args.host)


if __name__ == "__main__":
    sys.exit(main())
