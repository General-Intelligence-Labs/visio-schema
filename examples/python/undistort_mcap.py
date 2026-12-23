"""Undistort fisheye video in a standard Visio MCAP without rotating the cameras.

Pass one file or all parts of one GI EGO1GS/EGO1 recording, then the output path.
Recordings from firmware before 1.0.3 are not supported.
"""

import argparse
import logging
import sys
from collections import defaultdict, deque
from pathlib import Path

from mcap.writer import CompressionType
from visio_schema import McapWriter, Message, build, read_mcap, reader
from visio_schema.foxglove.CameraCalibration_pb2 import CameraCalibration
from visio_schema.rectify import Undistorter, is_fisheye

log = logging.getLogger(__name__)


def undistort(src: list[Path], writer: McapWriter) -> None:
    session = reader.Session(src)
    cal, device = session.calibration, session.metadata.device
    cameras = {t: Undistorter.from_calibration(cal, t)
               for t, cam in cal.cams.items() if is_fisheye(cam.model)}
    if not cameras:
        raise ValueError("no calibrated fisheye cameras found")
    intrinsics = {f"{t}/intrinsics": und.undistorted_calib for t, und in cameras.items()}
    for topic, und in cameras.items():
        h, v = und.fov_deg
        print(f"{topic}: output FoV {h:.1f} x {v:.1f} degrees", file=sys.stderr)

    # The output is one recording, not another part of the input chain.
    for name, metadata in session.metadata_records():
        if name != "visio.rotation":
            writer.add_metadata(name, metadata)

    # Session carries decoder state across parts. Raw rows retain channels and sequences.
    frames = {topic: session.stream([topic]) for topic in cameras}
    encoders = {}
    pending = defaultdict(deque)

    def write_video(topic, packets):
        # The encoder returns capture times in input order, possibly only at flush.
        for out_t_ns, au in packets:
            ch, seq, frame_id = pending[topic].popleft()
            payload = build.compressed_video(out_t_ns, au, frame_id=frame_id, fmt="h265")
            writer.write(Message.stamped(payload, out_t_ns, seq=seq), ch)

    parts = session.stream_summaries()[0].files
    for msg, ch in (row for part in parts for row in read_mcap(part.path)):
        canon = reader.strip_device_topic_prefix(ch.topic, device)
        t_ns = msg.timestamp.ToNanoseconds()
        if canon in intrinsics:
            # The calibration stamp is independent of the MCAP log time.
            source = CameraCalibration.FromString(msg.payload)
            payload = build.camera_calibration(source.timestamp.ToNanoseconds(), intrinsics[canon])
            if not source.HasField("timestamp"):
                payload.ClearField("timestamp")
            writer.write(Message.stamped(payload, t_ns, seq=msg.seq), ch)
        elif canon in cameras and ch.schema_name == reader.VIDEO_SCHEMA:
            frame = next(frames[canon], None)
            if frame is None or frame.t_ns != t_ns:
                raise ValueError(f"{canon}: cannot decode video at {t_ns} ns; check for missing parts")
            if canon not in encoders:
                cam = cal.cams[canon]
                encoders[canon] = reader.make_rect_encoder(
                    cam.width, cam.height, keyint=30, choice="cpu", gpu_backend=False,
                    log=log, full_range=True,
                )
            out = cameras[canon](frame)
            pending[canon].append((ch, msg.seq, frame.frame_id))
            write_video(canon, encoders[canon].encode(out.image, t_ns))
        else:
            writer.write(msg, ch)
    for topic, encoder in encoders.items():
        write_video(topic, encoder.flush())


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("src", type=Path, nargs="+")
    parser.add_argument("dst", type=Path)
    args = parser.parse_args(argv)
    try:
        output = args.dst.open("xb")
    except FileExistsError:
        print(f"{args.dst} exists — refusing to overwrite", file=sys.stderr)
        return 2
    try:
        with output, McapWriter(output, compression=CompressionType.ZSTD, profile="visio") as writer:
            undistort(args.src, writer)
    except BaseException:
        args.dst.unlink(missing_ok=True)
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
