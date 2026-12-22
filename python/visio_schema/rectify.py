"""Fisheye stereo rectification and monocular undistortion.

:class:`Rectifier` aligns stereo epipolar lines (default left = cam1, right = cam0).
:class:`Undistorter` produces a monocular pinhole view without rotating the
camera. Both use the four-coefficient ``cv2.fisheye`` model.
"""

from __future__ import annotations

import math
from dataclasses import replace

import cv2
import numpy as np

from visio_schema.reader.domain import Calibration, CameraCalib, Frame

__all__ = ["CalibrationError", "Rectifier", "Undistorter", "is_fisheye"]


class CalibrationError(Exception):
    """Required camera intrinsics or stereo extrinsics are missing."""


_EYE3 = np.eye(3)  # R for every monocular map build; never mutated


def _d4(D: np.ndarray) -> np.ndarray:
    """cv2.fisheye wants exactly 4 distortion coeffs as (4, 1)."""
    d = np.asarray(D, float).reshape(-1)
    if d.size < 4:
        d = np.pad(d, (0, 4 - d.size))
    return d[:4].reshape(4, 1)


def _map_kind(backend: str) -> int:
    """The CPU path uses fixed-point ``CV_16SC2``; cvcuda wants float maps."""
    return cv2.CV_32FC1 if backend == "gpu" else cv2.CV_16SC2


class _GpuRemap:
    """One fisheye map uploaded to the device, plus the resampling settings.

    Both :class:`Undistorter` and :class:`Rectifier` remap on the GPU, and these
    four cvcuda settings ARE the resampling contract — if one class ever changed
    its border mode or interpolation the two would silently stop agreeing, and
    only the undistort arm has a CPU/GPU parity test. One home, so they cannot.
    """

    def __init__(self, maps: tuple[np.ndarray, np.ndarray]) -> None:
        import cupy
        import cvcuda

        self._cupy = cupy
        self._cvcuda = cvcuda
        # initUndistortRectifyMap(CV_32FC1) -> (x-map (H,W) f32, y-map (H,W) f32);
        # stack to the (H,W,2) absolute (x,y) map, upload once.
        self._map = cvcuda.as_tensor(
            cupy.asarray(np.stack([maps[0], maps[1]], axis=-1)), "HWC")

    def __call__(self, image):
        """Device RGB ``(H, W, 3)`` uint8 in, remapped device array out."""
        cvcuda = self._cvcuda
        out = cvcuda.remap(
            cvcuda.as_tensor(image, "HWC"), self._map,
            src_interp=cvcuda.Interp.LINEAR,    # bilinear on the source image
            map_interp=cvcuda.Interp.NEAREST,   # map is dense at output res
            map_type=cvcuda.Remap.ABSOLUTE,
            border=cvcuda.Border.CONSTANT,      # cv2.remap default: 0 outside
        )
        return self._cupy.asarray(out.cuda())


class Undistorter:
    """Monocular fisheye -> rectilinear (pinhole) undistortion for ONE topic.

    Unlike :class:`Rectifier` (stereo: needs both eyes + extrinsics and rotates
    each image so their epipolar lines align, for depth), this keeps the camera's
    own orientation (``R = I``) and only removes lens distortion — so a VLM or a
    person sees a natural straight-lined image instead of a fisheye.

    ``backend="gpu"`` runs the same remap on the device (``cvcuda.remap``) over
    device ``Frame``s, exactly as :class:`Rectifier` does, and the op is bound once
    here rather than dispatched per frame.
    """

    def __init__(
        self,
        topic: str,
        maps: tuple[np.ndarray, np.ndarray],
        Knew: np.ndarray,
        size: tuple[int, int],
        source_size: tuple[int, int],
        frame_id: str = "",
        backend: str = "cpu",
    ) -> None:
        self.topic = topic
        self._maps = maps
        self._Knew = Knew
        self._size = size  # (W, H)
        self._source_size = source_size  # (W, H) the maps index INTO
        self._frame_id = frame_id
        self.backend = backend
        # One remap implementation, chosen at construction — the pipeline knows its
        # backend when it builds this, so no per-frame device dispatch.
        if backend == "gpu":
            self._call = self._remap_gpu
            self._gpu_setup()
        else:
            self._call = self._remap_cpu

    @classmethod
    def from_calibration(
        cls,
        cal: Calibration,
        topic: str,
        *,
        size: tuple[int, int] | None = None,
        backend: str = "cpu",
    ) -> Undistorter:
        """Build the undistort map for ``topic`` from a session's ``Calibration``.

        The output is the **largest all-valid rectangle** — every output pixel comes
        from a real source pixel, no black border — with the principal point on the
        optical axis horizontally and free vertically. See :func:`_fit_max_rect` for
        why the vertical is free and the horizontal is not.

        ``size=(W, H)`` renders at that output resolution (defaults to native). It
        RE-SOLVES rather than rescaling: a different aspect ratio changes which
        constraint binds.

        ``backend="gpu"`` builds the same undistortion and runs it with
        ``cvcuda.remap`` over device frames — same ``Knew``, same ``fov_deg``, same
        ``__call__(frame) -> frame`` contract. As in :class:`Rectifier`, the CPU arm
        uses fixed-point ``CV_16SC2`` maps and the GPU arm the ``CV_32FC1`` pair
        cvcuda wants; the two agree to a rounding bit (mean |d| 0.02, max 2).
        """
        cam = cal.cams.get(topic)
        if cam is None:
            raise CalibrationError(
                f"Undistorter: no calibration for topic {topic!r}; this session "
                f"resolves {sorted(cal.cams) or 'no cameras at all'}")
        if not is_fisheye(cam.model):
            raise ValueError(
                f"Undistorter: topic {topic!r} is {cam.model!r}; cv2.fisheye's "
                f"4-coefficient equidistant map applies only to "
                f"{sorted(_FISHEYE_MODELS)}. Run without --undistort, or re-push a "
                "kannala_brandt calibration."
            )
        K, D = cam.K, _d4(cam.D)
        W, H = cam.width, cam.height
        Wo, Ho = size if size is not None else (W, H)
        f, cy = _fit_max_rect(K, D, (W, H), (Wo, Ho), topic)
        Knew = _pinhole_K(f, (Wo, Ho), cy=cy)
        # R=identity: undistort only, keep the camera's own orientation (no
        # epipolar rotation); P=Knew: the output pinhole to reproject onto.
        maps = cv2.fisheye.initUndistortRectifyMap(
            K, D, R=_EYE3, P=Knew, size=(Wo, Ho), m1type=_map_kind(backend))
        return cls(topic, maps, np.asarray(Knew, float), (Wo, Ho), (W, H),
                   frame_id=cam.frame_id, backend=backend)

    def __call__(self, frame: Frame) -> Frame:
        """Undistort one frame (topic is not checked — the caller streams one)."""
        h, w = frame.image.shape[:2]
        if (w, h) != self._source_size:
            # cv2.remap does not validate: the maps index into the CALIBRATED grid,
            # so a frame of another size silently yields a mis-scaled crop or a
            # mostly-black image, and the emitted K would describe neither. The same
            # is true of cvcuda.remap, so the guard covers both arms.
            raise ValueError(
                f"Undistorter[{self.topic}]: frame is {w}x{h} but the calibration "
                f"declares {self._source_size[0]}x{self._source_size[1]} — the maps "
                "index into the calibrated grid, so these must match"
            )
        return self._call(frame)

    def _remap_cpu(self, frame: Frame) -> Frame:
        out = cv2.remap(frame.image, self._maps[0], self._maps[1],
                        cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT)
        return replace(frame, image=out)

    def _gpu_setup(self) -> None:
        self._gpu_remap = _GpuRemap(self._maps)

    def _remap_gpu(self, frame: Frame) -> Frame:
        return replace(frame, image=self._gpu_remap(frame.image))

    @property
    def K(self) -> np.ndarray:
        """The rectilinear pinhole intrinsics the undistorted image is in."""
        return self._Knew.copy()

    @property
    def maps(self) -> tuple[np.ndarray, np.ndarray]:
        """The host-side source->output remap pair, as ``cv2.remap`` takes it —
        fixed-point on the CPU arm, float on the GPU arm (whose device copy is
        built from these). A consumer that must see the exact output
        pixels remaps with these rather than re-deriving them."""
        return self._maps

    @property
    def source_size(self) -> tuple[int, int]:
        """(W, H) of the frames the maps index into."""
        return self._source_size

    @property
    def fov_deg(self) -> tuple[float, float]:
        """(HFoV, VFoV) in degrees the output grid spans.

        Summed per side from the principal point, NOT ``2·atan(W/2f)``: the solve
        leaves ``cy`` off centre by design, and the symmetric form overstates a
        decentred span (``atan`` is concave), which is the one number a consumer
        holding only the metadata record cannot check.
        """
        return _grid_fov_deg(self._Knew, self._size)

    @property
    def undistorted_calib(self) -> CameraCalib:
        """The rectilinear model the undistorted image is in — the output pinhole camera.

        The remap's whole job was to remove the distortion, so ``D`` is exactly zero.
        The distortion model is ``plumb_bob`` with all-zero coefficients: that is the
        foxglove/ROS way to say "pinhole projection, no distortion" (``pinhole`` is a
        projection model, NOT one of foxglove's distortion_model values). ``frame_id``
        is the SOURCE camera's, unchanged — ``R = I`` means this shares the source
        optical frame, so a point in the camera frame projects with ``K`` and no
        rotation. (:class:`Rectifier` must invent ``"rect"`` because it rotates the
        eye; this must not.)
        """
        W, H = self._size
        P = np.zeros((3, 4))
        P[:, :3] = self._Knew
        return CameraCalib(
            topic=self.topic,
            width=W,
            height=H,
            model="plumb_bob",  # pinhole projection, zero distortion (D all-zero)
            K=self._Knew.copy(),
            D=np.zeros(5),  # plumb_bob is k1,k2,p1,p2,k3 — all zero
            frame_id=self._frame_id,
            R=np.eye(3),
            P=P,
        )


# Distortion models cv2.fisheye's 4-coefficient equidistant maps actually apply.
# Some calibration tools also name "fisheye62", which is 6 radial + 2 tangential
# and is NOT this model — rejecting it is correct, so it is deliberately absent here.
_FISHEYE_MODELS = frozenset({"kannala_brandt", "equidistant", "fisheye"})


def _pinhole_K(f: float, size: tuple[int, int],
               cy: float | None = None) -> np.ndarray:
    """Isotropic pinhole ``K``, principal point centred unless ``cy`` says otherwise.

    ``cx`` is always the grid centre — see :func:`_fit_max_rect` for why only the
    vertical is free. Shared with :class:`Rectifier`, whose ``Kr`` is the same
    construction with both axes centred.
    """
    W, H = size
    cy = H / 2.0 if cy is None else float(cy)
    return np.array([[f, 0, W / 2.0], [0, f, cy], [0, 0, 1.0]])


def is_fisheye(model: str) -> bool:
    return str(model).strip().lower() in _FISHEYE_MODELS


def _grid_fov_deg(K: np.ndarray, size: tuple[int, int]) -> tuple[float, float]:
    """(HFoV, VFoV) a pinhole ``K`` spans over a ``size`` grid, per side."""
    W, H = size
    h = math.degrees(math.atan(K[0, 2] / K[0, 0])
                     + math.atan((W - K[0, 2]) / K[0, 0]))
    v = math.degrees(math.atan(K[1, 2] / K[1, 1])
                     + math.atan((H - K[1, 2]) / K[1, 1]))
    return h, v


def _axis_extent(K: np.ndarray, D: np.ndarray,
                 src: tuple[int, int]) -> tuple[float, float]:
    """``(ylo, yhi)`` the source spans straight up and down the optical axis.

    Straight up the axis column the forward map reduces to ``v = cy + fy·r(theta)``
    with ``u`` pinned at ``cx``, so the extent is just the ray that made each of the
    two column-edge pixels — two points, no search.

    ``cv2.fisheye.undistortPoints`` is an iterative inverse and it DIVERGES at
    extreme field angles WITHOUT raising, which matters here because Kannala-Brandt
    ``r(theta)`` is not monotone: past the first root of its derivative the forward
    map folds back INTO the image, so the inverse has more than one branch to land
    on. Verify by projecting the answer back.
    """
    _W, H = src
    cx, cy = float(K[0, 2]), float(K[1, 2])
    px = np.array([[[cx, 0.0]], [[cx, H - 1.0]]], float)
    rays = cv2.fisheye.undistortPoints(px, K, D).reshape(-1, 2)
    back, _ = cv2.fisheye.projectPoints(
        np.concatenate([rays, np.ones((2, 1))], 1).reshape(-1, 1, 3),
        np.zeros(3), np.zeros(3), K, D)
    err = np.abs(back.reshape(-1, 2) - px.reshape(-1, 2)).max()
    if not np.isfinite(rays).all() or err > 1.0:
        raise ValueError(
            "Undistorter: the fisheye inverse did not converge on the optical-axis "
            f"column (reprojection error {err:.3g} px) — K (cx={cx:.1f} cy={cy:.1f}) "
            "or D do not describe an invertible camera. A principal point outside "
            "the frame is the likelier culprit.")
    return float(rays[0, 1]), float(rays[1, 1])


def _all_valid(K, D, src: tuple[int, int], out: tuple[int, int], Knew) -> bool:
    """Does every output pixel of ``Knew`` come from a real source pixel?"""
    W, H = src
    mx, my = cv2.fisheye.initUndistortRectifyMap(
        K, D, _EYE3, Knew, out, cv2.CV_32FC1)
    # min/max, not a stack of boolean temporaries: the mask form materialises seven
    # full-size arrays (~14 MB at 1080p) before reducing. Same verdict on NaN/inf —
    # numpy propagates NaN through min, and `nan >= 0` and `inf <= W-1` are both
    # False, which is what isfinite would have said.
    return bool(mx.min() >= 0 and mx.max() <= W - 1
                and my.min() >= 0 and my.max() <= H - 1)


def _fit_max_rect(K, D, src: tuple[int, int], out: tuple[int, int],
                  topic: str) -> tuple[float, float]:
    """``(f, cy)`` of the largest all-valid output rectangle. ``cx`` stays on axis.

    The valid region in the rectilinear plane is a bowtie — pinched vertically at
    the centre column, flaring at the sides — and it is NOT symmetric about the
    axis, because the calibrated principal point is not the sensor centre. Locking
    ``cy`` to the grid centre therefore pins the rectangle to the tighter side and
    wastes the other; letting it float recovers that, measured at +2.2 deg of median
    vertical across calibrated rigs and +9.0 deg on the worst unit.

    ``cx`` is NOT free. Solid angle in the rectilinear plane is maximised out in the
    flares, where ``tan theta`` is exploding, so an unconstrained fit walks off-axis
    and returns an extreme oblique slice — the exact failure
    ``cv2.fisheye.estimateNewCameraMatrixForUndistortRectify`` produces (measured:
    a principal point 1476 px outside a 1920-wide frame, 34x corner stretch).

    Seed from the centre column, then bisect ``f`` against the real validity mask.
    The seed alone is not enough — it constrains one column, and the corners can
    bind (measured 15% black on an overfit calibration) — but the mask is monotone
    in ``f``: a larger focal narrows the FoV and so samples a strict subset of rays.
    """
    Ho = out[1]
    ylo, yhi = _axis_extent(K, D, src)
    # Hold the seed a hair inside the measured extent. `_axis_extent` is exact, so
    # the seed rectangle is TANGENT to the valid region and the edge row rounds to
    # v = -1e-7 — one invalid pixel, dead centre of the top row. `cy` tracks `f`, so
    # the top edge sits at `ylo` for every focal and no amount of bisection resolves
    # it; the inset has to be here. 1e-6 of the span is ~1e-4 px of field.
    inset = (yhi - ylo) * 1e-6
    ylo, yhi = ylo + inset, yhi - inset
    span = yhi - ylo
    if not span > 0:
        # A divisor guard, not an expected input. `_axis_extent` is a closed form
        # now, so this needs a principal point far outside the frame AND a folded
        # inverse that swaps the two column edges; without it `Ho / span` is a bare
        # ZeroDivisionError or a negative focal that limps on.
        raise ValueError(
            f"Undistorter: topic {topic!r} has an inverted optical-axis extent "
            f"(ylo={ylo:.4f}, yhi={yhi:.4f}) — check the principal point")
    f_seed = Ho / span

    # cy tracks f. `cy = -ylo * f` keeps the top edge on the same ray as f grows, so
    # the rectangle shrinks about the principal point instead of pinning one edge.
    def cy_of(f: float) -> float:
        return -ylo * f

    def valid(f: float) -> bool:
        return _all_valid(K, D, src, out, _pinhole_K(f, out, cy=cy_of(f)))

    if valid(f_seed):
        return f_seed, cy_of(f_seed)
    lo, hi = f_seed, f_seed
    for _ in range(24):  # bracket upward: larger f is strictly more conservative
        hi *= 1.5
        if valid(hi):
            break
    else:
        raise ValueError(
            f"Undistorter: topic {topic!r} has no all-valid rectilinear rectangle "
            "at any focal — its distortion coefficients are degenerate")
    # 24 halvings puts the bracket well under a pixel of focal; each step costs a
    # full-resolution map build, so more is pure latency.
    for _ in range(24):
        mid = (lo + hi) / 2
        lo, hi = (lo, mid) if valid(mid) else (mid, hi)
    return hi, cy_of(hi)


class Rectifier:
    """Stereo fisheye rectifier: maps each eye onto a common rectified frame."""

    def __init__(
        self,
        left_topic: str,
        right_topic: str,
        maps: dict[str, tuple[np.ndarray, np.ndarray]],
        Kr: np.ndarray,
        size: tuple[int, int],
        baseline_m: float,
        backend: str = "cpu",
        R_left: np.ndarray | None = None,
        R_right: np.ndarray | None = None,
    ) -> None:
        self.left_topic = left_topic
        self.right_topic = right_topic
        self._maps = maps
        self._Kr = Kr
        self._size = size  # (W, H)
        self.baseline_m = baseline_m
        self.backend = backend
        # The two rectifying rotations. `__call__` never needs them — they are
        # baked into the maps — but a consumer that has a POINT rather than an
        # image does: mapping one into the rectified frame is `R_left @ p_cam`.
        # Without these a caller has to re-run `stereoRectify` with the same
        # arguments and will drift from this class the first time either changes.
        self._R_left = R_left
        self._R_right = R_right
        # Bind ONE remap implementation at construction (the pipeline knows the
        # backend when it builds the Rectifier) — no per-frame device dispatch.
        if backend == "gpu":
            self._call = self._remap_gpu
            self._gpu_setup()
        else:
            self._call = self._remap_cpu

    @classmethod
    def from_calibration(
        cls,
        cal: Calibration,
        cams: tuple[str, str] | None = None,
        *,
        size: tuple[int, int] | None = None,
        backend: str = "cpu",
        focal_scale: float = 1.0,
    ) -> Rectifier:
        """Build maps from a session's ``Calibration``.

        ``cams`` = ``(left_topic, right_topic)``; defaults to left=camera/1,
        right=camera/0 (the ego convention: cam1 is the physical left eye).
        ``size=(W, H)`` rectifies **directly at that output resolution** — e.g.
        a fixed-shape stereo model's 960x544 — with the rectified focal scaled by
        ``W/W_native`` (isotropic). The maps then produce the model's exact input
        in one remap (no resize-then-pad), and ``f_rect``/``disparity_to_depth_mm``
        stay self-consistent with the disparity's pixel grid. ``None`` = native.

        ``backend="gpu"`` builds the same rectification but runs it on the GPU
        (``cvcuda.remap``) over device ``Frame``s — same maps, ``f_rect``,
        ``baseline``, and ``__call__(frame)->frame`` contract; the remap op is
        chosen here, once. The CPU path uses fixed-point ``CV_16SC2`` maps; the
        GPU path uses ``CV_32FC2`` absolute-coordinate maps (what cvcuda wants).

        ``focal_scale`` (default 1.0) multiplies the rectified focal: values < 1
        widen the rectilinear FoV to hit a target field of view, at the cost of
        stronger edge stretch. 1.0 preserves native focal.
        """
        left_t, right_t = cams if cams is not None else _default_pair(cal)
        left, right = cal.cams[left_t], cal.cams[right_t]
        if cal.stereo_R is None or cal.stereo_T is None:
            raise CalibrationError("Rectifier: calibration has no stereo extrinsics")
        W, H = left.width, left.height
        Wo, Ho = size if size is not None else (W, H)
        s = Wo / W  # isotropic focal scale to the output grid
        R = cal.stereo_R
        T = cal.stereo_T.reshape(3, 1)
        # Top-level constant, not `cv2.fisheye.CALIB_ZERO_DISPARITY`: OpenCV 5
        # dropped the namespaced alias while the top-level one is 1024 in both 4.x
        # and 5.x. Using it lets this run under either without changing behaviour.
        R1, R2, _P1, _P2, _Q = cv2.fisheye.stereoRectify(
            left.K, _d4(left.D), right.K, _d4(right.D), (W, H), R, T,
            cv2.CALIB_ZERO_DISPARITY, (W, H), 0.0, 1.0,
        )
        # `focal_scale` < 1 lowers the rectified focal to widen the rectilinear
        # FoV (HFoV = 2*atan(Wo / (2*f))). Default 1.0 keeps the native focal —
        # a fixed stereo matcher's geometry relies on that, so this is opt-in.
        f = float(left.K[0, 0]) * s * focal_scale
        Kr = _pinhole_K(f, (Wo, Ho))
        # fisheye rejects a packed CV_32FC2, so the GPU arm gets a separate f32
        # x-map and y-map that `_GpuRemap` stacks into the absolute map cvcuda
        # wants.
        map_kind = _map_kind(backend)
        maps = {
            left_t: cv2.fisheye.initUndistortRectifyMap(
                left.K, _d4(left.D), R1, Kr, (Wo, Ho), map_kind
            ),
            right_t: cv2.fisheye.initUndistortRectifyMap(
                right.K, _d4(right.D), R2, Kr, (Wo, Ho), map_kind
            ),
        }
        baseline = cal.baseline_m or float(np.linalg.norm(cal.stereo_T))
        return cls(left_t, right_t, maps, Kr, (Wo, Ho), baseline, backend,
                   R_left=np.asarray(R1, float), R_right=np.asarray(R2, float))

    def __call__(self, frame: Frame) -> Frame:
        """Rectify one frame by its topic (raises for an unknown topic)."""
        return self._call(frame)

    def _remap_cpu(self, frame: Frame) -> Frame:
        m = self._maps.get(frame.topic)
        if m is None:
            raise KeyError(f"Rectifier has no map for topic {frame.topic!r}")
        out = cv2.remap(frame.image, m[0], m[1], cv2.INTER_LINEAR)
        return replace(frame, image=out)

    def _gpu_setup(self) -> None:
        self._gpu_remaps = {t: _GpuRemap(m) for t, m in self._maps.items()}

    def _remap_gpu(self, frame: Frame) -> Frame:
        remap = self._gpu_remaps.get(frame.topic)
        if remap is None:
            raise KeyError(f"Rectifier has no map for topic {frame.topic!r}")
        return replace(frame, image=remap(frame.image))

    @property
    def focal_baseline_m(self) -> float:
        """``f_rect * baseline_m`` (px*m) — the constant that turns disparity metric.

        ``Z = focal_baseline_m / disparity``. One home, because it is also what the
        rectified `P[0][3]` carries and what a coded depth stream folds into its
        `depth_scale`; three hand-multiplications of the same two attributes is
        three places to get a per-device number wrong.
        """
        return self.f_rect * self.baseline_m

    @property
    def rectified_calib(self) -> CameraCalib:
        """The common rectified pinhole-projection intrinsics (for the depth output).

        ``P`` carries the stereo term ``P[0][3] = -f_rect * baseline_m``, the
        OpenCV/ROS convention, so a consumer can recover metres from a disparity
        map with nothing but this message: ``Z = -P[0][3] / disparity``. Without it
        a rectified `K` alone says how to project, never how far apart the eyes
        are, and the scale has to arrive out of band.

        The baseline term is the true `f_rect * baseline_m`, never pre-multiplied by
        a consumer's disparity grid — that would make `P` a lie about the geometry
        to every tool reading it as a projection matrix. A subsampled disparity stream
        should carry its grid scale separately.
        """
        W, H = self._size
        P = np.zeros((3, 4))
        P[:, :3] = self._Kr
        P[0, 3] = -self.focal_baseline_m
        return CameraCalib(
            topic=self.left_topic,
            width=W,
            height=H,
            model="plumb_bob",  # pinhole projection, zero distortion (D all-zero)
            K=self._Kr.copy(),
            D=np.zeros(5),  # plumb_bob is k1,k2,p1,p2,k3 — all zero
            frame_id="rect",
            P=P,
        )

    @property
    def R_left(self) -> np.ndarray | None:
        """Rotation taking a point from the LEFT camera frame to the rectified one.

        ``p_rect = R_left @ p_left``. Its inverse takes a rectified point (e.g. one
        recovered from a depth map) back into the left camera's frame.
        """
        return None if self._R_left is None else self._R_left.copy()

    @property
    def R_right(self) -> np.ndarray | None:
        """As :attr:`R_left`, for the right camera."""
        return None if self._R_right is None else self._R_right.copy()

    @property
    def f_rect(self) -> float:
        return float(self._Kr[0, 0])

    def disparity_to_depth_mm(self, disparity: np.ndarray) -> np.ndarray:
        """Rectified disparity (px) -> metric depth (mm): `f * baseline / disp`.

        Zero/negative disparity -> 0 (invalid). This is where a depth consumer turns
        a matcher's output into the `foxglove.RawImage` mono16 it writes.
        """
        disp = np.asarray(disparity, np.float32)
        # Masked ufunc rather than boolean fancy-indexing: one in-place pass instead
        # of a gather plus a scatter, measured 1.03 -> 0.48 ms per 960x544 frame.
        return np.divide(self.focal_baseline_m * 1000.0, disp,
                         out=np.zeros_like(disp), where=disp > 0)


def _default_pair(cal: Calibration) -> tuple[str, str]:
    left = next((t for t in cal.cams if t.endswith("camera/1")), None)
    right = next((t for t in cal.cams if t.endswith("camera/0")), None)
    if left is None or right is None:
        raise ValueError(
            "Rectifier: could not infer (left=cam1, right=cam0); pass cams=..."
        )
    return left, right
