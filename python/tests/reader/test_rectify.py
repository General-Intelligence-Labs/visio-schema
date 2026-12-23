"""Fisheye stereo rectification and monocular undistortion."""

from __future__ import annotations

import math
from dataclasses import replace as dc_replace
from pathlib import Path

import numpy as np
import pytest
from _helpers import CAM_H, CAM_W, FISHEYE_D, T0, fisheye_K, indexed_frames

from visio_schema import read_mcap
from visio_schema.foxglove.CameraCalibration_pb2 import CameraCalibration
from visio_schema.reader import Calibration, CameraCalib, Frame, Session

cv2 = pytest.importorskip("cv2")

from visio_schema.rectify import (  # noqa: E402
    CalibrationError,
    Rectifier,
    Undistorter,
    _axis_extent,
    _d4,
)


def test_rectifier_maps_and_output(stereo_calib_rec):
    path, _ = stereo_calib_rec()
    cal = Session([path]).calibration
    rec = Rectifier.from_calibration(cal)
    assert rec.left_topic == "/ego/camera/1"  # cam1 = physical left eye
    assert rec.right_topic == "/ego/camera/0"
    assert rec.baseline_m == pytest.approx(0.062, abs=1e-6)

    img = np.zeros((CAM_H, CAM_W, 3), np.uint8)
    out = rec(Frame("/ego/camera/1", 100, img))
    assert out.image.shape[:2] == (CAM_H, CAM_W)
    assert out.topic == "/ego/camera/1" and out.t_ns == 100

    rc = rec.rectified_calib
    assert rc.model == "plumb_bob"  # pinhole projection, zero distortion
    assert rc.K[0, 0] == pytest.approx(460.0)
    assert np.allclose(rc.D, 0)


def test_rectifier_at_engine_resolution(stereo_calib_rec):
    # Rectify directly at a fixed model resolution (e.g. 960x544): output
    # size matches, focal is isotropically scaled, depth stays self-consistent.
    path, _ = stereo_calib_rec()
    cal = Session([path]).calibration
    rect = Rectifier.from_calibration(cal, size=(960, 544))
    out = rect(Frame("/ego/camera/1", 1, np.zeros((CAM_H, CAM_W, 3), np.uint8)))
    assert out.image.shape[:2] == (544, 960)  # (H, W) at engine size
    # focal isotropically scaled by 960/CAM_W (native fx 460, CAM_W 640 -> 690)
    assert rect.f_rect == pytest.approx(460.0 * 960 / CAM_W, rel=1e-6)
    rc = rect.rectified_calib
    assert (rc.width, rc.height) == (960, 544)
    # depth reconstruction uses the scaled focal, so a disparity in the 960-grid
    # gives the same metric depth as native would for the equivalent full-res disp
    disp = np.array([[rect.f_rect * rect.baseline_m * 1000.0 / 400.0]], np.float32)
    assert rect.disparity_to_depth_mm(disp)[0, 0] == pytest.approx(400.0, rel=1e-4)


def test_rectifier_unknown_topic_raises(stereo_calib_rec):
    path, _ = stereo_calib_rec()
    rec = Rectifier.from_calibration(Session([path]).calibration)
    with pytest.raises(KeyError):
        rec(Frame("/nope", 1, np.zeros((CAM_H, CAM_W, 3), np.uint8)))


def test_disparity_to_depth_mm(stereo_calib_rec):
    path, _ = stereo_calib_rec()
    rect = Rectifier.from_calibration(Session([path]).calibration)
    disp = np.array([[rect.f_rect * rect.baseline_m * 1000.0 / 500.0, 0.0]], np.float32)
    depth = rect.disparity_to_depth_mm(disp)
    assert depth[0, 0] == pytest.approx(500.0, rel=1e-4)  # f*B/disp
    assert depth[0, 1] == 0.0  # zero disparity -> invalid


def _fisheye_cal(w=CAM_W, h=CAM_H):
    """A Calibration carrying REAL wide fisheye optics on a small grid.

    `CAM_K`/`CAM_D` is a 79x60 degree near-pinhole; nothing about the wide-angle
    geometry shows up on it.
    """
    cam = CameraCalib(topic="/ego/camera/1", width=w, height=h,
                      model="kannala_brandt", K=fisheye_K(w, h),
                      D=np.asarray(FISHEYE_D, float), frame_id="cam1")
    return Calibration(cams={"/ego/camera/1": cam})


def _black_frac(u, cal, topic="/ego/camera/1"):
    """Share of the output that came from OUTSIDE the source image.

    Remapping an all-white source is the only thing that actually checks the solve:
    a focal and a FoV can both be self-consistently wrong.
    """
    cam = cal.cams[topic]
    white = np.full((cam.height, cam.width, 3), 255, np.uint8)
    return float((u(Frame(topic, 0, white)).image[:, :, 0] <= 250).mean())


def test_undistorter_straightens_and_keeps_shape(stereo_calib_rec):
    path, _ = stereo_calib_rec()
    cal = Session([path]).calibration
    u = Undistorter.from_calibration(cal, "/ego/camera/1")
    img = np.dstack([np.tile(np.arange(CAM_W, dtype=np.uint8), (CAM_H, 1))] * 3)
    out = u(Frame("/ego/camera/1", 7, img))
    assert out.image.shape == (CAM_H, CAM_W, 3)
    assert out.topic == "/ego/camera/1" and out.t_ns == 7
    assert not np.array_equal(out.image, img)  # distortion was removed


def test_undistorter_output_has_no_black_border():
    """The solve's contract: every output pixel comes from a real source pixel."""
    cal = _fisheye_cal()
    u = Undistorter.from_calibration(cal, "/ego/camera/1")
    assert _black_frac(u, cal) == 0.0


def test_undistorter_centres_cx_and_frees_cy():
    """cx on the optical axis; cy free, because the valid region is not symmetric
    about it — locking cy pins the rectangle to the tighter side."""
    cal = _fisheye_cal()
    u = Undistorter.from_calibration(cal, "/ego/camera/1")
    cam = cal.cams["/ego/camera/1"]
    ylo, _ = _axis_extent(cam.K, _d4(cam.D), (cam.width, cam.height))
    assert u.K[0, 2] == pytest.approx(CAM_W / 2)
    # what the solve promises: the top edge sits on the ray the sensor's top row saw
    assert u.K[1, 2] == pytest.approx(-ylo * u.K[1, 1], rel=1e-3)
    assert u.K[1, 2] != pytest.approx(CAM_H / 2, abs=0.5)
    assert u.K[0, 0] == pytest.approx(u.K[1, 1])  # square pixels


def test_undistorter_beats_opencvs_own_estimator():
    """The regression this class exists for.

    `estimateNewCameraMatrixForUndistortRectify` samples four edge midpoints; on a
    ~165 degree lens they sit near the rectilinear singularity and it returns a
    degenerate K with no error.
    """
    cal = _fisheye_cal()
    cam = cal.cams["/ego/camera/1"]
    Kcv = cv2.fisheye.estimateNewCameraMatrixForUndistortRectify(
        cam.K, _d4(cam.D), image_size=(cam.width, cam.height), R=np.eye(3),
        balance=0.0, new_size=(cam.width, cam.height))
    assert Kcv[0, 0] < 1.0, "fixture no longer reproduces the degenerate case"
    u = Undistorter.from_calibration(cal, "/ego/camera/1")
    assert u.K[0, 0] > 1.0 and _black_frac(u, cal) == 0.0


def test_undistorter_fov_is_measured_from_the_principal_point():
    """cy is off centre by design, so the symmetric 2*atan(H/2f) overstates it."""
    cal = _fisheye_cal()
    u = Undistorter.from_calibration(cal, "/ego/camera/1")
    f, cy = u.K[1, 1], u.K[1, 2]
    expect = math.degrees(math.atan(cy / f) + math.atan((CAM_H - cy) / f))
    assert u.fov_deg[1] == pytest.approx(expect)
    assert u.fov_deg[1] < 2 * math.degrees(math.atan(CAM_H / (2 * f)))
    # cx IS centred, so the horizontal arm must match the symmetric form exactly —
    # swapping W for H in that term would otherwise go unnoticed
    assert u.fov_deg[0] == pytest.approx(
        2 * math.degrees(math.atan(CAM_W / (2 * u.K[0, 0]))))


def test_undistorter_solve_tightens_when_the_corners_bind():
    """The centre column seeds the solve but cannot see the corners. A wide enough
    output makes them bind, and only the validity mask catches it."""
    cal = _fisheye_cal()
    cam = cal.cams["/ego/camera/1"]
    wide = (CAM_W, CAM_H // 6)
    ylo, yhi = _axis_extent(cam.K, _d4(cam.D), (cam.width, cam.height))
    seed = wide[1] / (yhi - ylo)
    u = Undistorter.from_calibration(cal, "/ego/camera/1", size=wide)
    assert u.K[0, 0] > seed * 1.05, "the mask bisection did not run"
    assert _black_frac(u, cal) == 0.0


def test_undistorted_calib_describes_the_output():
    """D is exactly zero: the remap removed the distortion, so there is no residual
    for a Kannala-Brandt model to describe. frame_id is the SOURCE camera's (R = I)."""
    cal = _fisheye_cal()
    u = Undistorter.from_calibration(cal, "/ego/camera/1")
    c = u.undistorted_calib
    assert c.model == "plumb_bob" and np.allclose(c.D, 0)
    assert (c.width, c.height) == (CAM_W, CAM_H)
    assert np.allclose(c.K, u.K) and np.allclose(c.R, np.eye(3))
    assert np.allclose(c.P[:, :3], u.K) and np.allclose(c.P[:, 3], 0)
    assert c.frame_id == "cam1"  # NOT "rect": no rotation, same optical frame


def test_undistorter_rejects_a_frame_of_another_size():
    """cv2.remap does not validate, so without this a mismatched frame yields a
    plausible-looking, mostly-black image and a K that describes neither."""
    cal = _fisheye_cal()
    u = Undistorter.from_calibration(cal, "/ego/camera/1")
    small = np.zeros((CAM_H // 2, CAM_W // 2, 3), np.uint8)
    with pytest.raises(ValueError, match="calibration declares"):
        u(Frame("/ego/camera/1", 0, small))


@pytest.mark.parametrize("model", ["kannala_brandt", "equidistant", "fisheye",
                                   "  Kannala_Brandt  "])
def test_every_equidistant_spelling_is_accepted(model):
    cal = _fisheye_cal()
    cam = dc_replace(cal.cams["/ego/camera/1"], model=model)
    u = Undistorter.from_calibration(
        dc_replace(cal, cams={"/ego/camera/1": cam}), "/ego/camera/1")
    assert u.K[0, 0] > 1.0


def test_fisheye62_is_rejected_despite_the_substring():
    """6 radial + 2 tangential is NOT cv2.fisheye's model; the obvious relapse —
    `"fisheye" in model` — would silently apply the wrong maps to it."""
    cal = _fisheye_cal()
    cam = dc_replace(cal.cams["/ego/camera/1"], model="fisheye62")
    with pytest.raises(ValueError, match="equidistant map applies only to"):
        Undistorter.from_calibration(
            dc_replace(cal, cams={"/ego/camera/1": cam}), "/ego/camera/1")


def test_undistorter_rejects_non_fisheye(stereo_calib_rec):
    cal = Session([stereo_calib_rec()[0]]).calibration
    cam = dc_replace(cal.cams["/ego/camera/1"], model="pinhole")
    cal = dc_replace(cal, cams={**cal.cams, "/ego/camera/1": cam})
    with pytest.raises(ValueError, match="equidistant map applies only to"):
        Undistorter.from_calibration(cal, "/ego/camera/1")


def test_undistorter_missing_camera_calibration():
    with pytest.raises(CalibrationError, match="no calibration for topic"):
        Undistorter.from_calibration(_fisheye_cal(), "/missing")


@pytest.mark.parametrize("missing", ["stereo_R", "stereo_T"])
def test_rectifier_missing_stereo_extrinsics(stereo_calib_rec, missing):
    path, _ = stereo_calib_rec()
    cal = Session([path]).calibration
    with pytest.raises(CalibrationError, match="no stereo extrinsics"):
        Rectifier.from_calibration(dc_replace(cal, **{missing: None}))


def test_rectifying_rotations_are_exposed_and_consistent(stereo_calib_rec):
    """`R_left`/`R_right` exist so a caller with a POINT (not an image) can use
    the same rectification the maps encode.

    Without them the only option is re-running `stereoRectify` with the same
    arguments, which drifts from this class the first time either changes.
    """
    path, _ = stereo_calib_rec()
    cal = Session.open(path).calibration
    r = Rectifier.from_calibration(cal, size=(CAM_W, CAM_H))

    for R in (r.R_left, r.R_right):
        assert R is not None
        assert np.allclose(R @ R.T, np.eye(3), atol=1e-9)
        assert float(np.linalg.det(R)) == pytest.approx(1.0, abs=1e-9)

    # The two rectified frames are PARALLEL by construction — that is what makes
    # the epipolar lines horizontal — and this is the only check that pins the
    # direction convention R_left inherits from `stereo_R`.
    assert r.R_left == pytest.approx(r.R_right @ np.asarray(cal.stereo_R), abs=1e-9)

    # CALIB_ZERO_DISPARITY: the baseline is purely horizontal after rectification,
    # so disparity is a pure x-shift and `f * B / d` is meaningful.
    t_rect = r.R_right @ np.asarray(cal.stereo_T).reshape(3)
    assert t_rect[1:] == pytest.approx([0.0, 0.0], abs=1e-9)
    assert abs(t_rect[0]) == pytest.approx(r.baseline_m, abs=1e-9)


def test_rectifying_rotations_are_copies(stereo_calib_rec):
    """Mutating the returned array must not corrupt the Rectifier."""
    path, _ = stereo_calib_rec()
    r = Rectifier.from_calibration(Session.open(path).calibration,
                                   size=(CAM_W, CAM_H))
    before = r.R_left.copy()
    r.R_left[0, 0] = 99.0
    assert r.R_left == pytest.approx(before)


def test_rectified_calib_carries_the_stereo_baseline_in_P(stereo_calib_rec):
    """`P[0][3] = -f_rect * baseline_m` — the scale a disparity map needs.

    Without it a rectified `K` says how to project but never how far apart the eyes
    are, so metres have to arrive out of band.
    """
    path, _ = stereo_calib_rec()
    rect = Rectifier.from_calibration(Session([path]).calibration, size=(960, 544))
    calib = rect.rectified_calib

    assert calib.P is not None and calib.P.shape == (3, 4)
    np.testing.assert_allclose(calib.P[:, :3], calib.K)
    assert calib.P[0, 3] == pytest.approx(-rect.f_rect * rect.baseline_m)
    assert calib.P[1, 3] == 0.0 and calib.P[2, 3] == 0.0

    # Z = -P[0][3] / disparity, the OpenCV/ROS reading, agreeing with the mm path.
    disparity = np.full((1, 1), 40.0, np.float32)
    metres_from_P = -calib.P[0, 3] / 40.0
    assert metres_from_P == pytest.approx(
        rect.disparity_to_depth_mm(disparity)[0, 0] / 1000.0, rel=1e-6)


def test_undistorter_gpu_backend_matches_the_cpu_remap():
    """The GPU arm is the same undistortion, not a second one.

    Both arms get the SAME source image so this measures the resampler alone. The
    decoders are a separate question and a much larger difference (NVDEC vs libav is
    mean |d| 0.63 on real frames); folding the two together would hide this signal.
    """
    cupy = pytest.importorskip("cupy", reason="gpu remap needs the gpu wheels")
    pytest.importorskip("cvcuda", reason="gpu remap needs cvcuda")
    cal = _fisheye_cal()
    cam = cal.cams["/ego/camera/1"]
    rng = np.random.default_rng(0)
    # Band-limited, because a photograph is. White noise is the wrong probe: the two
    # arms sample at coordinates that differ by a fraction of a pixel (the CPU map is
    # fixed-point CV_16SC2, 1/32 px; the GPU map is float32), and on noise that
    # fraction lands on an uncorrelated neighbour and reads as mean |d| 0.8. On real
    # ego frames the same comparison measures 0.02.
    img = cv2.GaussianBlur(
        rng.integers(0, 256, (cam.height, cam.width, 3), dtype=np.uint8), (0, 0), 3)

    cpu = Undistorter.from_calibration(cal, "/ego/camera/1")
    gpu = Undistorter.from_calibration(cal, "/ego/camera/1", backend="gpu")
    # The solve is backend-independent: same focal, same free cy, same field.
    assert np.allclose(cpu.K, gpu.K)
    assert cpu.fov_deg == gpu.fov_deg

    out_cpu = cpu(Frame("/ego/camera/1", 7, img)).image
    out_gpu = gpu(Frame("/ego/camera/1", 7, cupy.asarray(img)))
    assert out_gpu.t_ns == 7 and out_gpu.topic == "/ego/camera/1"
    # Device in, device out — the premise of the gpu arm. `asnumpy` below would
    # happily accept a host array, so the type is asserted before it hides that.
    assert isinstance(out_gpu.image, cupy.ndarray)
    got = cupy.asnumpy(out_gpu.image)
    assert got.shape == out_cpu.shape
    delta = np.abs(got.astype(np.int16) - out_cpu.astype(np.int16))
    assert delta.mean() < 0.1 and delta.max() <= 2


def test_undistorter_gpu_backend_still_checks_the_source_size():
    """The size guard protects the GPU arm too — cvcuda.remap validates no more than
    cv2.remap does, so a mismatched frame yields a mis-scaled crop either way."""
    cupy = pytest.importorskip("cupy", reason="gpu remap needs the gpu wheels")
    pytest.importorskip("cvcuda", reason="gpu remap needs cvcuda")
    cal = _fisheye_cal()
    u = Undistorter.from_calibration(cal, "/ego/camera/1", backend="gpu")
    wrong = cupy.zeros((CAM_H // 2, CAM_W // 2, 3), cupy.uint8)
    with pytest.raises(ValueError, match="index into the calibrated grid"):
        u(Frame("/ego/camera/1", 0, wrong))


def test_undistorter_maps_reproduce_its_own_cpu_remap():
    """Remapping a raw frame directly with ``maps`` must match
    ``Undistorter.__call__`` pixel for pixel."""
    cal = _fisheye_cal()
    u = Undistorter.from_calibration(cal, "/ego/camera/1")
    cam = cal.cams["/ego/camera/1"]
    assert u.source_size == (cam.width, cam.height)
    rng = np.random.default_rng(0)
    img = rng.integers(0, 255, (cam.height, cam.width, 3), dtype=np.uint8)
    mine = cv2.remap(img, *u.maps, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT)
    assert np.array_equal(mine, u(Frame("/ego/camera/1", 0, img)).image)


@pytest.fixture
def undistort_mcap(monkeypatch):
    pytest.importorskip("av")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "examples/python"))
    import undistort_mcap

    return undistort_mcap.main


def test_undistort_mcap(rec, tmp_path, undistort_mcap):
    topic = "/ego/camera/0"
    capture = {"task": "undistort"}
    b = rec(device="GILABS-12345678", capture=capture)
    b.add_camera_calib(topic + "/intrinsics", K=fisheye_K(), D=FISHEYE_D)
    # Calibration stamps can precede the MCAP log time or be absent.
    name, schema_name, _, data = b._rows[-1]
    b._rows[-1] = (name, schema_name, T0 + 94_208, data)
    unstamped = CameraCalibration.FromString(data)
    unstamped.ClearField("timestamp")
    b._rows.append((name, schema_name, T0 + 1_000_000, unstamped.SerializeToString()))
    frames = indexed_frames(4, h=CAM_H, w=CAM_W)
    frames[0][:, CAM_W // 4:CAM_W // 2] = 255  # A stripe that moves under the remap.
    b.add_camera(topic, frames)
    b.add_imu_bundle("/ego/imu/0/raw", T0, [0, 1_000_000])
    src, dst = b.write(), tmp_path / "out.mcap"
    args = [str(src), str(dst)]
    assert undistort_mcap(args) == 0
    assert undistort_mcap(args) == 2

    stamps = []
    for msg, ch in read_mcap(dst):
        if ch.topic == name:
            info = CameraCalibration.FromString(msg.payload)
            stamp = info.timestamp.ToNanoseconds() if info.HasField("timestamp") else None
            stamps.append((msg.timestamp.ToNanoseconds(), stamp))
    assert stamps == [(T0 + 94_208, T0), (T0 + 1_000_000, None)]

    result = Session(dst)
    cam = result.calibration.cams[topic]
    assert cam.model == "plumb_bob" and np.allclose(cam.D, 0)
    assert result.metadata.capture == capture
    assert result.metadata.device == b.device
    source = Session(src)
    und = Undistorter.from_calibration(source.calibration, topic)
    np.testing.assert_allclose(cam.K, und.K)
    before = list(source.stream(topics=[topic]))
    after = list(result.stream(topics=[topic]))
    assert len(after) == len(frames)
    assert [f.t_ns for f in after] == [f.t_ns for f in before]
    # Allow lossy HEVC rounding but not a relabelled, unwarped source image.
    assert cv2.absdiff(after[0].image, und(before[0]).image).mean() < 5

    def imu(path):
        return [(ch.topic, m.timestamp, m.seq, m.payload) for m, ch in read_mcap(path)
                if ch.topic.endswith("/imu/0/raw")]

    original = imu(src)
    assert len(original) == 1 and imu(dst) == original

    retry = tmp_path / "already-undistorted.mcap"
    with pytest.raises(ValueError, match="no calibrated fisheye"):
        undistort_mcap([str(dst), str(retry)])
    assert not retry.exists()


@pytest.mark.parametrize("marked", [False, True])
def test_undistort_mcap_parts(rec, tmp_path, undistort_mcap, marked):
    from test_rotation_continuation import write_rows

    topic = "/ego/camera/1"
    b = rec()
    b.add_camera_calib(topic + "/intrinsics")
    calib = (*b._rows[0], 0)
    # Only marked parts may split a GOP. The second part then has no IDR of its own.
    b.add_camera(topic, indexed_frames(6, h=CAM_H, w=CAM_W), keyint=12 if marked else 1)
    video = [(*row, i + 17) for i, row in enumerate(b._rows[1:])]
    first = write_rows(tmp_path / "first.mcap", [calib, *video[:3]], 0,
                       metadata=marked, continuation="false")
    second_calib = (*calib[:2], video[3][2], calib[3], 1)
    second = write_rows(tmp_path / "second.mcap", [second_calib, *video[3:]], 1, metadata=marked)
    dst = tmp_path / "out.mcap"
    if marked:
        with pytest.raises(ValueError, match="cannot decode video"):
            undistort_mcap([str(second), str(dst)])
        assert not dst.exists()

    assert undistort_mcap([str(second), str(first), str(dst)]) == 0
    result = Session(dst)
    assert result.metadata_record("visio.rotation") is None
    assert [f.t_ns for f in result.stream([topic])] == [row[2] for row in video]
    assert [msg.seq for msg, ch in read_mcap(dst) if ch.topic == topic] == [r[4] for r in video]
