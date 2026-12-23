"""Regenerate turn.mcap, the imu_motion scenarios' input.

Two IMUs at 50 Hz for 4 s: the head's is still, turns about z at 2 rad/s from
1 s to 2 s, and is still again; a gripper's never moves.

    python make_fixtures.py        # writes turn.mcap beside this file

A scenario's input is an MCAP replayed on its own capture clock, exactly as a
device would deliver it to the plugin. You can record one on a device, or
write one like this with visio-schema's McapWriter. Two things make an MCAP
usable as an input: every channel carries its schema (make_channel fills it
in), and every message has its capture time in its timestamp.
"""
from __future__ import annotations

import math
from pathlib import Path

from visio_schema import McapWriter, Message, make_channel, message_class
from visio_schema.v1.wire.header_pb2 import ControlStream

# The schema of an IMU orientation topic: one Quaternion per message.
_QUAT = "visio_schema.v1.ros.geometry_msgs.Quaternion"
# Capture times start here, in ns on the device's capture clock. Any value
# works; the plugin only ever looks at differences.
START_NS = 1_700_000_000 * 1_000_000_000
# 50 samples a second for 4 s; the head turns at 2 rad/s.
HZ, SECONDS, RATE = 50, 4.0, 2.0


def _yaw(angle: float) -> bytes:
    """An encoded Quaternion for a rotation of `angle` radians about z.

    A rotation by a about a unit axis is the quaternion
    (axis * sin(a/2), cos(a/2)); about z that is (0, 0, sin(a/2), cos(a/2)).
    message_class resolves a schema name to visio-schema's generated class.
    """
    q = message_class(_QUAT)(z=math.sin(angle / 2), w=math.cos(angle / 2))
    return q.SerializeToString()


def main() -> None:
    # A channel is a topic, its schema and a stream id. Stream ids below
    # CONTROL_STREAM_FIRST_DYNAMIC are reserved for the bus's control streams,
    # so data channels start there.
    first = ControlStream.CONTROL_STREAM_FIRST_DYNAMIC
    head = make_channel("/head/imu/0/quat", _QUAT, stream_id=first)
    # A limb's topic, under its own root, as it arrives on a rig's head.
    gripper = make_channel("/gripper_l/imu/0/quat", _QUAT, stream_id=first + 1)
    with McapWriter(Path(__file__).with_name("turn.mcap")) as w:
        for k in range(int(SECONDS * HZ)):
            t = k / HZ
            # The head's yaw: 0 until 1 s, rising at RATE rad/s until 2 s,
            # then held at 2 rad. clamp(t - 1, 0, 1) is the time spent turning.
            angle = RATE * min(max(t - 1.0, 0.0), 1.0)
            # Both IMUs sample at the same instant; the gripper sits still at
            # a fixed 0.3 rad yaw. seq numbers every message in the file.
            for seq, (ch, payload) in enumerate(((head, _yaw(angle)), (gripper, _yaw(0.3)))):
                msg = Message(stream_id=ch.id, seq=2 * k + seq, payload=payload)
                # The capture time the plugin receives as the event's value.
                msg.timestamp.FromNanoseconds(START_NS + int(t * 1e9))
                w.write(msg, ch)


if __name__ == "__main__":
    main()
