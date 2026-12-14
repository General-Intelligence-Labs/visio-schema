"""Layer 0 — ``Session``: a streaming, bounded-memory source over a Visio
recording (alignment §8.2).

Three access paths:
  * **cheap indexed metadata** (``topics()`` / ``calibration`` / ``metadata``) —
    read from the MCAP summary/index + a targeted seek of the small calibration
    topics, never a full decode pass;
  * the **single forward streaming pass** (``stream``) — one bounded-memory
    generator of ``Frame | ImuSample | Record`` in capture-time order across the
    union of the recording's chunks **and any sidecars**, with the device topic
    prefix stripped inline and a small reorder buffer smoothing chunk seams / IMU
    bundle spread. Naming a derived (sidecar) topic yields its messages as
    ``Record``s interleaved with the frames on the same clock, so a downstream
    stage reads an upstream stage's output exactly like a native stream and
    ``ops.sync`` matches the two by timestamp;
  * the **sparse video pass** (``keyframe_cadence`` + ``keyframe_stream``) — one
    camera topic, keyframes only, so the P-frames between samples are never
    decoded. A separate path rather than a mode of ``stream``: it is one topic and
    one decoder with no merge, no reorder and no ``Element`` union, and its whole
    value is the work it skips.

**The clock.** The wire stamp is the heartbeat-synchronized ``Header.timestamp``,
which ``McapWriter`` stores as the MCAP ``log_time`` and ``read_mcap`` restores
verbatim — so ``log_time`` is the NTP-corrected value, and it is the *only* place
that correction lives (the bus rewrites the header; the protobuf payload is opaque
to it and keeps device-local time). The producer contract is
``Header.timestamp == ImuRaw.first_sample_time`` *before* receive-side rewriting,
which is why ``log_time + t_offset_ns`` is the correct absolute sample time.

``Element.t_ns`` **is** that wire stamp, unmodified, for every element kind.
``Session`` applies no sensor-latency or exposure correction — see the
``domain`` module docstring for why that is the SDK's job to *inform*, not to
decide. Unbundling an ``ImuRaw`` into per-sample times is decoding the wire
format, not correcting it, so that stays.
"""

from __future__ import annotations

import bisect
import errno
import heapq
import logging
import os
import struct
from collections import Counter, deque
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
from typing import BinaryIO

import numpy as np
from google.protobuf.descriptor_pb2 import FileDescriptorSet
from google.protobuf.message import DecodeError
from mcap.exceptions import (
    DecoderNotFoundError,
    McapError,
    UnsupportedCompressionError,
)
from mcap.reader import FOOTER_SIZE, NonSeekingReader, make_reader
from mcap.records import Metadata
from mcap.stream_reader import MAGIC_SIZE, StreamReader

from visio_schema import message_class
from visio_schema.mcap.reader import (
    _rotation_from_metadata,
    _RotationIdentity,
)
from visio_schema.v1.corrupt_event_pb2 import CorruptEvent

from ._decode import KEYFRAME_FORMATS, decodable_formats, is_keyframe
from .adapters import AdapterContext, AdapterFactory, build_adapter
from .domain import (
    CAM_CALIB_SCHEMA,
    FRAME_INFO_SCHEMA,
    FRAME_TF_SCHEMA,
    IMAGE_SCHEMA,
    IMU_CALIB_SCHEMA,
    IMU_QUAT_SCHEMA,
    IMU_RAW_SCHEMA,
    JOINT_STATES_SCHEMA,
    POSE_SCHEMA,
    VIDEO_SCHEMA,
    Calibration,
    CameraCalib,
    Element,
    FileSummary,
    Frame,
    FrameExposure,
    KeyframeCadence,
    Ns,
    ReadoutDirection,
    Record,
    SessionMeta,
    StreamSummary,
    TopicInfo,
    make_T,
)
from .errors import (
    DATA_ERRORS,
    ReadRecovery,
    RecordingCorruption,
    RecordingReadError,
    ShardBoundary,
)
from .rows import DecodePool, PendingFrame, _reorder, cpu_video_decoders, resolve_message_class

FRAME_INFO_SUFFIX = "/frame_info"
CAPTURE_METADATA = "visio.capture"
ROTATION_METADATA = "visio.rotation"
_CALIB_SCHEMAS = frozenset({CAM_CALIB_SCHEMA, FRAME_TF_SCHEMA, IMU_CALIB_SCHEMA})
# Calibration rides on these suffixes; `/tf` shares FrameTransform's schema but is
# a runtime pose stream, so schema alone would drag it in — see `_calib_topics`.
_EXTRINSICS_SUFFIX = "/extrinsics"
# Not a match for endswith(_EXTRINSICS_SUFFIX) — the underscore is load-bearing,
# and _pick_stereo relies on it.
_TCP_EXTRINSICS_SUFFIX = "/tcp_extrinsics"
_CALIB_SUFFIXES = ("/intrinsics", _EXTRINSICS_SUFFIX, _TCP_EXTRINSICS_SUFFIX, "/info")
_log = logging.getLogger("visio_schema.reader.session")

# Above this share of the shorter file's span, an "overlap" is not a chunk seam —
# it is two parallel streams flattened into one list (see `Session._seam_slack`).
# Real seams measure well under 1% (985 ms against ~132 s chunks).
_PARALLEL_OVERLAP_FRAC = 0.5

# Hard ceiling on the auto-widened window, whatever the seams measure. The
# relative guard above only catches the pathological case; between a real 985 ms
# seam and a refused 50% overlap lies a wide band that would be honoured
# silently, and the heap holds one window of ELEMENTS. In decoded mode that is
# ~372 MB per second of window (two 1080p cams), and with `gpu=True` it is
# device-resident. 5 s is ~5x the worst seam ever measured on this hardware.
_MAX_SEAM_SLACK_NS = 5_000_000_000

# Extra reorder budget for `gpu=True`, and the reason it is needed at all.
#
# `_reorder`'s watermark follows ARRIVAL, which is sound only under its own stated
# invariant: no future message can produce a `t_ns` below its own arrival. The CPU
# decoder is 1-in-1-out, so a frame's `t_ns` IS its arrival and the invariant holds.
# NVDEC is deep-pipelined — `_gpu_video_decoders` emits `(pts, t_AU, Frame)` where
# `pts` belongs to an EARLIER frame than the access unit just fed — so a frame does
# arrive with a `t_ns` below its own arrival, and any IMU sample in that gap has
# already been released. Measured before this window existed: 851 of 4000 elements
# out of order on a camera+IMU stream (0 on the CPU path), worst backward lag 16.9 ms.
#
# Sized from the decoder's PIPELINE DEPTH (~9 frames in flight) rather than from the
# lag one clip happened to show (16.9 ms).
#
# It ADDS to `self._reorder_ns`, which already carries `_seam_slack()` — measured at
# 985 ms on a real multi-chunk session — so the window in practice is ~1.5 s, not
# 500 ms, and up to 5.5 s at the `_MAX_SEAM_SLACK_NS` cap. `_reorder` holds every
# element in that window, both eyes included: ~90 frames of 1080p RGB ≈ 560 MB of
# DEVICE memory on a normal stereo pass, ~2 GB at the cap. Bounded in time, never in
# bytes — nothing here consults free VRAM, so a second worker on one card is not free.
#
# The window is a symptom fix. The invariant break is in `_gpu_video_decoders`, which
# reports the ARRIVAL of the access unit just fed for a frame whose `pts` is older; if
# the decoder reported the oldest pts still in flight instead, `_reorder` would hold
# exactly as much as it does on the CPU path.
_NVDEC_LAG_NS = 500_000_000

# What a BARE `stream()` selects. Deliberately excludes IMAGE_SCHEMA: naming a topic
# is how a derived stream opts in (`_wanted_prefixed`), and "no topics -> the
# recording's own video and IMU" is a documented guarantee (docs/output.md).
_DECODABLE = frozenset({VIDEO_SCHEMA, IMU_RAW_SCHEMA})
# What `_iter_file` decodes natively rather than parsing into a `Record`. Wider
# than `_DECODABLE` so a NAMED image topic yields a `Frame` without joining the
# default selection.
# Adapters built unconditionally — see `_build_adapters`. Spelled once and used
# both to build them and to skip them in the per-topic loop there: the two must
# agree, and while they were both `_DECODED` a schema added to that set silently
# lost its adapter instead of gaining a better one.
_PREBUILT = (VIDEO_SCHEMA, IMAGE_SCHEMA, IMU_RAW_SCHEMA)
_DECODED = frozenset(_PREBUILT)
# Schemas this package ships generated code for, so `class_for` resolves them from
# the global descriptor pool. A dynamic class built from the file's own descriptor
# set has identical field access, but is a DIFFERENT type object every session —
# and `interp` dispatches on element type, so the elements these produce have to
# come from the one generated class.
_NATIVE_SCHEMAS = _DECODED | {POSE_SCHEMA, JOINT_STATES_SCHEMA}

# `keyframe_cadence`'s probe budget. Five keyframes give four spacings to take a
# median of, which on a real recording is ~150 access units — well inside the
# first mcap chunk, so the probe costs one chunk decompression and no decode at
# all. The AU cap (the read is topic-filtered, so it counts only this camera's) is
# the escape for a stream whose keyframes are very far apart, or absent: the probe
# gives up rather than reading a whole file to find out.
_CADENCE_KEYFRAMES = 5
_CADENCE_AUS = 3000

# What reading past a mid-write cut raises, depending on where the cut fell:
# garbage bytes where the footer should be parse as an absurd record
# (RecordLengthLimitExceeded — the production signature — or a bare McapError
# from "expected footer"), a misaligned parse lands a garbage "string" field
# (UnicodeDecodeError), and a partial record starves the stream (EndOfFile, or
# struct.error when the starved read is a fixed-width field rather than a
# zero-byte one). A partial zstd chunk fails decompression.
#
# `McapError` is deliberately broad, and that is only safe because
# `_ENVIRONMENT_ERRORS` below is re-raised first and because the tolerant reader
# is entered ONLY for a file already diagnosed as truncated (`_FileIndex.
# truncated`) — never for one whose summary merely said "no index".
_TRUNCATION_ERRORS: tuple[type[Exception], ...] = (
    McapError, struct.error, UnicodeDecodeError)
try:
    from zstandard import ZstdError as _ZstdError

    _TRUNCATION_ERRORS += (_ZstdError,)
except ImportError:  # pragma: no cover — no zstandard, so no zstd chunk parses
    pass

# NOT truncation: the file is fine and this process cannot read it. Both subclass
# `McapError`, so without an earlier re-raise the broad catch above would report a
# missing `zstandard`/`lz4` install as "recovered 0 messages from a truncated
# file" — a fully intact recording, silently returned as empty. There is no
# indexed path left to raise from once the summary read has already failed.
_ENVIRONMENT_ERRORS: tuple[type[Exception], ...] = (
    UnsupportedCompressionError, DecoderNotFoundError)


def _linear_messages(
    path: Path,
    topics: Sequence[str] | None = None,
    start_ns: Ns | None = None,
    end_ns: Ns | None = None,
    *, validate_crcs: bool = False,
):
    """Forward-only read of ONE file, consulting no summary. Errors propagate.

    `make_reader` is unusable on a tail-truncated file: the seeking reader
    consults the summary — read from the footer that never made it to disk — on
    every entry point, `iter_messages` included.

    `log_time_order=False` is load-bearing, not an optimisation. `True` sorts by
    draining the whole generator into `sorted()` first, which (a) would surface a
    truncation error inside the sort and discard every message read before it,
    and (b) materialises the entire file in memory — which is what the summary-
    less path used to do, via `make_reader`'s own fallback to this same reader.
    File order is what the recorder wrote — near log-time order, whose jitter the
    reorder buffer and the keyframe path already tolerate (see `keyframe_stream`).
    """
    with open(path, "rb") as f:
        reader = NonSeekingReader(f, validate_crcs=True) if validate_crcs else NonSeekingReader(f)
        yield from _checked_mcap_messages(reader.iter_messages(
            topics=topics, start_time=start_ns, end_time=end_ns,
            log_time_order=False,
        ), path)


def _checked_mcap_messages(rows, path):
    """Translate parser failures at the library iterator boundary, not user code."""
    iterator = iter(rows)
    while True:
        try:
            item = next(iterator)
        except StopIteration:
            return
        except KeyError as exc:
            raise RecordingCorruption(
                f"{path}: MCAP message references an undefined channel or schema {exc}"
            ) from exc
        except OverflowError as exc:
            raise RecordingCorruption(f"{path}: MCAP record length overflows the reader") from exc
        except RuntimeError as exc:
            # python-lz4 exposes no data-error subclass. Require its exact error
            # prefix and the MCAP decompression call site, never a generic runtime error.
            from mcap import stream_reader

            decompressor = getattr(
                stream_reader, "_get_chunk_data", stream_reader.get_chunk_data_stream)
            tb = exc.__traceback__
            while tb is not None:
                if (tb.tb_frame.f_code is decompressor.__code__
                        and getattr(tb.tb_frame.f_locals.get("chunk"), "compression", None) == "lz4"
                        and str(exc).startswith("LZ4F_")):
                    raise RecordingCorruption(f"{path}: corrupt LZ4 chunk: {exc}") from exc
                tb = tb.tb_next
            raise
        yield item


def _iter_messages_truncated(
    path: Path,
    topics: Sequence[str] | None = None,
    start_ns: Ns | None = None,
    end_ns: Ns | None = None,
    *,
    recovery: ReadRecovery | None = None,
    last_good_ns: Ns | None = None,
):
    """`_linear_messages`, treating a truncation error as end-of-file.

    What was yielded already is exactly the recoverable prefix. Reserved for a
    file `_FileIndex` has diagnosed as truncated: on any other file a truncation
    error is real corruption and must stay loud.
    """
    got = 0
    try:
        rows = _linear_messages(path, topics, start_ns, end_ns,
                                validate_crcs=bool(recovery and recovery.best_effort))
        for item in rows:
            last_good_ns = (item[2].log_time if last_good_ns is None
                            else max(last_good_ns, item[2].log_time))
            yield item
            got += 1
    except _ENVIRONMENT_ERRORS:
        raise
    except _TRUNCATION_ERRORS as e:
        if recovery is not None and not recovery.is_data_error(e):
            raise
        _log_recovery(path, got, e, "message")
        if recovery is not None:
            recovery.event(CorruptEvent.MCAP_TAIL_TRUNCATED,
                           last_good_ns=last_good_ns, exc=e)


def _linear_metadata(path: Path):
    """A truncated file's metadata records, without decompressing a single chunk.

    MCAP `Metadata` is a top-level data-section record — `breakup_chunk` only ever
    emits Schema/Channel/Message — so `emit_chunks=True` skips the decompress and
    per-message parse that `NonSeekingReader.iter_metadata` pays to find records
    that cannot be in there (measured 5.7x on a 141 MB truncated ego recording).
    """
    got = 0
    try:
        with open(path, "rb") as f:
            for record in StreamReader(f, emit_chunks=True).records:
                if isinstance(record, Metadata):
                    yield record
                    got += 1
    except _ENVIRONMENT_ERRORS:
        raise
    except _TRUNCATION_ERRORS as e:
        _log_recovery(path, got, e, "metadata record")


def _log_recovery(path: Path, got: int, exc: Exception, unit: str) -> None:
    """Say what was salvaged — and say it loudly when the answer is nothing.

    Recovering zero must not read like success: a caller that sees only
    `truncated_files` cannot tell an empty file from a whole one, and every
    downstream emptiness guard (an empty `Calibration`, a topic that yields no
    frames) fires far from here with no hint why.
    """
    if got:
        _log.debug("%s: stopped at the truncation point after %d %s(s) (%s: %s)",
                   path, got, unit, type(exc).__name__, exc)
    else:
        _log.warning("%s: recovered NO %ss before the truncation point (%s: %s)",
                     path, unit, type(exc).__name__, exc)


def strip_device_topic_prefix(topic: str, device: str | None) -> str | None:
    """Remove a ``/<device>`` prefix; None only for a DIFFERENT device's topic.

    Native multi-device recordings prefix every topic with the device name
    (``/GILABS-AABBCCDD/ego/camera/0``). ``device=None`` passes topics through.

    A topic carrying no ``/GILABS-*`` component at all is **already canonical** and
    passes through unchanged — that is what `SidecarWriter` writes, and a session
    that unions a sidecar into a device-prefixed recording has both forms at once.
    Returning None for it would erase the sidecar from `topics()` and from every
    read. In a genuine multi-device recording every topic IS prefixed, so another
    device's topic still hits the `GILABS-` branch and is dropped as before.
    """
    if not device:
        return topic
    prefix = f"/{device}"
    if topic == prefix:
        return "/"
    if topic.startswith(prefix + "/"):
        return topic[len(prefix):]
    head = topic.split("/", 2)
    if len(head) >= 2 and head[1].startswith("GILABS-"):
        return None                 # genuinely another device's topic
    return topic                    # already canonical (a sidecar)


@cache
def _detect_device(topics: Iterable[str]) -> str | None:
    """If every topic shares one ``/GILABS-XXXX/`` prefix, return that device."""
    devs = set()
    for t in topics:
        parts = t.split("/", 2)  # ["", "GILABS-XXXX", "rest..."]
        if len(parts) >= 2 and parts[1].startswith("GILABS-"):
            devs.add(parts[1])
        else:
            return None  # a non-prefixed topic -> not a device-prefixed file
    return next(iter(devs)) if len(devs) == 1 else None


class _CountedRead:
    """Seekable file proxy counting sparse-query bytes without buffering."""

    def __init__(self, file, stats):
        self.file, self.stats = file, stats

    def read(self, size=-1):
        data = self.file.read(size)
        self.stats["bytes_read"] += len(data)
        return data

    def __getattr__(self, name):
        return getattr(self.file, name)


class _BorrowedFile:
    """Keep MCAP from wrapping/closing a caller-owned RawIOBase stream."""

    def __init__(self, file):
        self.file = file

    def __getattr__(self, name):
        return getattr(self.file, name)


class SummaryUnavailableError(RecordingReadError):
    """The MCAP summary is absent or unreadable; a local scan may recover it."""

    def __init__(self, detail: str):
        self.shard = ""
        ValueError.__init__(self, detail)


@dataclass
class _KeyframeProgress:
    """Sampling counters across files, including provider-pinned local sessions.

    `seen` counts keyframes before thinning; `aus` counts all video access units.
    Only the owner of the complete traversal validates the final counters.
    """

    seen: int = 0
    aus: int = 0

    def require_keyframes(self, topic: str) -> None:
        if self.aus and not self.seen:
            raise ValueError(
                f"keyframe_stream: {self.aus} access unit(s) on {topic} and no keyframe "
                f"among them — this stream cannot be sampled sparsely. Use "
                f"Session.stream() to decode it in full."
            )


def _rotation_order(
    starts: Sequence[Ns | None], rotations: Sequence[_RotationIdentity | None],
    owners: Sequence[int],
) -> list[int]:
    """Order parts within recording chains, and merge independent stream starts."""
    # A retained remote backlog can predate the predecessor's first message.
    # Explicit recording identity takes precedence over summary timestamps.
    chain_start: dict[tuple[int, str], Ns] = {}
    for start, rotation, owner in zip(starts, rotations, owners, strict=True):
        if rotation is not None:
            key = (owner, rotation[0])
            chain_start[key] = min(chain_start.get(key, start or 0), start or 0)

    def file_order(i: int) -> tuple[Ns, int, str, int]:
        rotation = rotations[i]
        if rotation is None:
            return starts[i] or 0, owners[i], "", 0
        return chain_start[owners[i], rotation[0]], owners[i], rotation[0], rotation[1]

    return sorted(range(len(starts)), key=file_order)


def _inventory_order(
    starts: Sequence[Ns | None], ends: Sequence[Ns | None],
    rotations: Sequence[_RotationIdentity | None], owners: Sequence[int],
) -> list[int]:
    """Sort known inventory while retaining fully unknown input slots."""
    unknown = {i for i, (start, end, rotation) in enumerate(
        zip(starts, ends, rotations, strict=True))
        if start is None and end is None and rotation is None}
    known = [i for i in range(len(starts)) if i not in unknown]
    order = _rotation_order([starts[i] for i in known], [rotations[i] for i in known],
                            [owners[i] for i in known])
    ordered = iter(known[i] for i in order)
    return [i if i in unknown else next(ordered) for i in range(len(starts))]


class _FileIndex:
    """Shared summary parsing for local paths and borrowed seekable streams.

    Only a local path permits reopening for a recovery scan. Borrowed streams
    (including remote ranges) never silently trigger a potentially full-file read.
    """

    def __init__(
        self, path: Path | BinaryIO, *, require_index: bool = False,
        label: str | None = None,
        recovery: ReadRecovery | None = None,
    ) -> None:
        from .sharding import IndexSource

        local = isinstance(path, Path)
        self._recovery = recovery
        self.index_source = IndexSource.MCAP_SUMMARY
        self.path = path if local else (label or "<MCAP stream>")
        self.chan: dict[int, tuple[str, str]] = {}  # id -> (topic, schema_name)
        self.missing_schema = False
        self.counts: dict[int, int] = {}
        self.start_ns: Ns | None = None
        self.end_ns: Ns | None = None
        # name -> the SCHEMA RECORD, not just its name: reading a derived topic
        # needs `.data`/`.encoding` to decode a message whose generated module this
        # process does not have, which is the whole point of an MCAP carrying its
        # schema inline.
        self.schema_rec: dict[str, object] = {}
        self.truncated = False
        self.chunk_indexed = False
        # The metadata-record NAMES this file carries, read for free off the
        # summary's metadata index — descriptive only, no interpretation. None
        # when the file was indexed by scan (truncated/summary-less): the names
        # were not determined, and a consumer that needs them reads the file.
        self.metadata_names: tuple[str, ...] | None = None
        with (open(path, "rb") if local else nullcontext(_BorrowedFile(path))) as f:
            # `make_reader` OUTSIDE the try: it checks the head magic, and a file
            # that fails there is not a truncated recording — it is not an MCAP
            # at all, and must keep raising InvalidMagic.
            reader = make_reader(f)
            try:
                summary = reader.get_summary()
            except _ENVIRONMENT_ERRORS:
                raise
            except (*_TRUNCATION_ERRORS, OSError) as e:
                if isinstance(e, OSError) and not (
                    local and e.errno == errno.EINVAL
                    and path.stat().st_size < FOOTER_SIZE + MAGIC_SIZE
                ):
                    raise  # Only a short local file can seek before its footer.
                # The footer lives at the END of the file, so a recording cut off
                # mid-write (device died / upload aborted) fails exactly here —
                # while everything before the cut is still readable. A summary-less
                # file returns None instead; both land in the scan below, but only
                # this one is a partial recording the caller should be told about.
                #
                # EINVAL joins the tuple for the most truncated file there is: the
                # footer seek is relative to the END, so a file shorter than a
                # footer seeks before byte 0 and raises EINVAL rather than anything
                # MCAP-shaped. Without it, one 12-byte tail chunk kills the whole
                # Session — `_FileIndex`es are built eagerly, so no per-file
                # quarantine catches it.
                if local and recovery is not None and recovery.best_effort:
                    # A still-present closing magic rules out a missing tail:
                    # a damaged Summary is not permission to relabel it as a prefix.
                    if path.stat().st_size >= FOOTER_SIZE + MAGIC_SIZE:
                        f.seek(-MAGIC_SIZE, os.SEEK_END)
                        if f.read(MAGIC_SIZE) == b"\x89MCAP0\r\n":
                            raise RecordingCorruption(
                                f"{self.path}: damaged MCAP summary with an intact tail"
                            ) from e
                if not require_index and local:
                    _log.warning(
                        "%s: unreadable MCAP summary (%s: %s) — treating as "
                        "tail-truncated and indexing by linear scan",
                        self.path, type(e).__name__, e,
                    )
                self.truncated = True
                summary = None
        if summary is None:
            if require_index or not local:
                # The caller wants METADATA ONLY, so the fallback below — a full
                # pass over the file — is not a smaller cost than the thing it
                # is standing in for. A preflight that scans a 3 GB recording to
                # tell you it is damaged has already lost. That holds whether the
                # summary is absent or unreadable: `truncated` narrows the message,
                # it does not buy the caller a cheaper answer.
                # Disjoint wordings, not a prefix and its extension: the two
                # causes are now distinguishable (a truncated file RAISES out of
                # get_summary, an unindexed one returns None), so an operator —
                # and a test matching on the message — must be able to tell them
                # apart.
                why = ("the file is truncated" if self.truncated
                       else "the file was written without an index")
                raise SummaryUnavailableError(f"{self.path}: no MCAP summary — {why}")
            self.index_source = IndexSource.LINEAR_SCAN
            self._scan()
            return
        self.metadata_names = tuple(mi.name for mi in summary.metadata_indexes)
        self.chunk_indexed = bool(summary.chunk_indexes)
        schemas = {sid: s.name for sid, s in summary.schemas.items()}
        self.schema_rec = {s.name: s for s in summary.schemas.values()}
        for cid, c in summary.channels.items():
            # A channel whose schema_id the summary never defines keeps an empty
            # name. Under `require_index` that is unambiguous — nothing else
            # produces one — so a caller can report the broken reference rather
            # than a schema mismatch against "".
            self.chan[cid] = (c.topic, schemas.get(c.schema_id, ""))
            self.missing_schema |= c.schema_id != 0 and c.schema_id not in schemas
        if summary.statistics is not None:
            stats = summary.statistics
            self.counts = dict(stats.channel_message_counts)
            # Gate on the COUNT, not on the timestamps being truthy. MCAP leaves
            # both bounds at 0 for an empty file, but 0 is also a perfectly legal
            # first stamp — a clip whose clock starts at the epoch, which is what
            # a synthesized fixture and a device with no time source both write.
            # `x or None` erased those bounds, so the session reported no span at
            # all and `SessionMeta.duration_ns` came back None.
            if stats.message_count:
                self.start_ns = stats.message_start_time
                self.end_ns = stats.message_end_time

    def _scan(self) -> None:
        """Fallback for a file with no readable summary (rare): one linear pass.

        Serves both the legitimately summary-less file and the tail-truncated one,
        forward-only in both cases — but only the truncated one SWALLOWS a
        truncation error. On a file whose summary read succeeded and merely said
        "no index", the same error is real mid-file corruption: swallowing it
        would report a partial index as complete, leave `truncated` False so
        `truncated_files` denies it, and desynchronise this index from
        `_read_messages` — which would still route that file to `make_reader` and
        raise there. Loud is correct.

        Bounds are min/max rather than first/last because the scan runs in FILE
        order, which is only near log-time order.
        """
        rows = (_iter_messages_truncated(self.path, recovery=self._recovery)
                if self.truncated else _linear_messages(self.path))
        for schema, channel, msg in rows:
            if schema is not None:
                self.schema_rec.setdefault(schema.name, schema)
            self.chan[channel.id] = (channel.topic, schema.name if schema else "")
            self.counts[channel.id] = self.counts.get(channel.id, 0) + 1
            self.start_ns = (msg.log_time if self.start_ns is None
                             else min(self.start_ns, msg.log_time))
            self.end_ns = (msg.log_time if self.end_ns is None
                           else max(self.end_ns, msg.log_time))

    def topics(self) -> list[tuple[str, str, int]]:
        return [(t, s, self.counts.get(cid, 0)) for cid, (t, s) in self.chan.items()]


class Session:
    """Streaming, bounded-memory reader over a union of MCAP sources."""

    def __init__(
        self,
        *streams: Sequence[Path | str] | Path | str,
        device: str | None = None,
        reorder_ns: Ns = 50_000_000,
        adapters: Mapping[str, AdapterFactory] | None = None,
        require_index: bool = False,
        topic_mode: str = "auto",
        best_effort: bool = False,
        on_event: Callable[[ShardBoundary | CorruptEvent], None] | None = None,
    ) -> None:
        """Each positional argument is one **stream**; they share a timeline.

        Within a stream the MCAPs are SEQUENTIAL and simply concatenated — a
        recording's chunks, ordered by first-message timestamp (not filename, §8.2).
        Between streams they are MERGED by timestamp, because they cover the same
        span on the same clock. That is exactly what a sidecar is, and it is why
        the distinction has to be declared rather than inferred:

            Session([ego_0000, ego_0001])                 # one stream, 2 chunks
            Session([ego_0000, ego_0001], [hands.mcap])   # + a derived stream

        Flattening the two into one list is what made a sidecar unreadable in
        practice: concatenated, every derived message lands after every frame, and
        the reorder buffer is tens of milliseconds — nowhere near a whole file — so
        the two never re-interleave. Measured before this was explicit, `sync`
        recovered 10 of 20 groups and silently dropped the rest.

        Resource cost is per STREAM, not per file: one open file and one decoder
        per stream at a time, so an 8-chunk session plus a sidecar holds two, not
        nine.

        `reorder_ns` is a **floor, not the final window** — see `_seam_slack`.
        A chunk boundary can hand back time, and the window has to cover that or
        the stream is silently out of order for every reader, not just one.

        `require_index` refuses a file with no summary section instead of
        falling back to a full scan. For a metadata-only caller — a preflight
        that exists to fail in milliseconds — the fallback costs more than the
        work it stands in for, and an unindexed file is a fault worth naming
        rather than working around. It also makes an empty `schema_name` from
        `topics()` mean exactly one thing: a channel referencing a schema the
        summary does not define.
        """
        self._best_effort = best_effort
        self._recovery = ReadRecovery(best_effort=best_effort, on_event=on_event)
        self._corrupt: set[Path] = set()
        self._all_index: dict[Path, _FileIndex] = {}
        self._inventory: list[list[FileSummary]] = []
        self._source_origin: dict[Path, int] = {}
        groups_raw = [
            _expand_sources([s] if isinstance(s, str | Path) else s)
            for s in streams
        ]
        self._source_keys = _logical_shard_keys(groups_raw)
        # Which original positional each surviving stream came from — the
        # empty-stream filter below compacts indices, so `stream_summaries` (and
        # any caller that labels streams by position) cannot otherwise recover
        # that an empty leading arg slid the next stream into slot 0.
        stream_origin = [i for i, g in enumerate(groups_raw) if g]
        groups = [g for g in groups_raw if g]
        if not groups:
            raise ValueError("Session: no .mcap files found in sources")
        self._rotation_ids: dict[Path, _RotationIdentity | None] = {}
        self._truncated = frozenset()
        for sid, group in enumerate(groups):
            inventory = []
            self._inventory.append(inventory)
            for path in group:
                self._source_origin[path] = stream_origin[sid]
                size = path.stat().st_size
                inventory.append(FileSummary(
                    path=str(path), size=size, status="ok", messages=0,
                    start_ns=None, end_ns=None, metadata_names=None,
                    key=self._source_keys[path],
                ))
                try:
                    if size == 0:
                        raise RecordingReadError(str(path), "empty MCAP shard")
                    idx = _FileIndex(path, require_index=require_index,
                                     recovery=self._shard_recovery(path))
                    self._all_index[path] = idx
                    inventory[-1] = self._file_summary(path, idx, size)
                    if idx.truncated:
                        self._truncated = self._truncated | {path}
                    if best_effort and idx.missing_schema:
                        raise RecordingCorruption(f"{path}: channel references an undefined schema")
                    if best_effort and idx.truncated and not idx.counts:
                        raise RecordingReadError(str(path), "no recoverable messages")
                    rotation = self._rotation_identity(idx)
                    self._rotation_ids[path] = rotation
                    if rotation is not None:
                        inventory[-1] = replace(inventory[-1], recording_id=rotation[0],
                                                part_index=rotation[1])
                except DATA_ERRORS as exc:
                    if not best_effort or not self._recovery.is_data_error(exc):
                        raise
                    if stream_origin[sid] != 0:
                        raise
                    self._skip_shard(path, exc)
        healthy = [(path, self._all_index[path], sid)
                   for sid, group in enumerate(groups) for path in group
                   if path not in self._corrupt]
        if (best_effort and groups_raw[0]
                and not any(self._source_origin[p] == 0 for p, _, _ in healthy)):
            raise RecordingReadError(str(streams[0]), "all recording shards are unavailable")
        index = [idx for _, idx, _ in healthy]
        owner = [sid for _, _, sid in healthy]
        order = _rotation_order(
            [ix.start_ns for ix in index],
            [self._rotation_ids[ix.path] for ix in index], owner,
        )
        self._files = [healthy[i][0] for i in order]
        self._index = [index[i] for i in order]
        owner = [owner[i] for i in order]
        # Which files belong to which stream, in the sorted order — the read path
        # concatenates within one of these and merges across them.
        self._streams = [
            [i for i, o in enumerate(owner) if o == sid] for sid in range(len(groups))
        ]
        self._stream_origin = stream_origin
        # Files whose summary never made it to disk; every read of one goes
        # through the linear tolerant path (`_read_messages`).
        self._truncated = frozenset(
            p for p, ix in zip(self._files, self._index, strict=True) if ix.truncated
        )
        self._reorder_ns = reorder_ns + self._seam_slack()
        if topic_mode not in ("auto", "preserve"):
            raise ValueError("topic_mode must be 'auto' or 'preserve'")
        if topic_mode == "preserve" and device is not None:
            raise ValueError("topic_mode='preserve' cannot filter a device")
        self._device = (None if topic_mode == "preserve" else
                        device if device is not None else self._auto_device())
        self._calibrations = None
        self._calibration: Calibration | None = None
        self._metadata: SessionMeta | None = None
        self._exposure: dict[str, _ExposureTrack] | None = None
        self._exposure_cams_set: frozenset[str] | None = None
        self._cadence: dict[str, KeyframeCadence | None] = {}
        # Typed adapters for THIS session only, overriding the global table — for a
        # pass that wants a schema typed DIFFERENTLY from the shared answer (the
        # raw proto of something now typed, or a new kind before it is registered
        # for everyone). A type every consumer wants belongs in the global table
        # instead; see `adapters.build_adapter`.
        self._adapters = dict(adapters or {})
        # A typo in an override key is otherwise indistinguishable from "that
        # schema is not in this recording": you get Records, no error, and a pass
        # that silently yields nothing typed. Every key must name a schema some
        # file actually carries.
        if self._adapters:
            present = {s for idx in self._index for s in idx.schema_rec}
            unknown = sorted(set(self._adapters) - present)
            if unknown:
                raise ValueError(
                    f"adapters={unknown} name schemas no input carries "
                    f"(present: {sorted(present)}). Check the spelling — an "
                    f"override for an absent schema does nothing, silently."
                )

    def _shard_recovery(self, path: Path) -> ReadRecovery:
        return self._recovery.for_shard(self._source_keys[path])

    def _file_summary(self, path: Path, idx: _FileIndex, size: int) -> FileSummary:
        return FileSummary(
            path=str(path), size=size,
            status="truncated" if idx.truncated else "ok",
            messages=sum(idx.counts.values()), start_ns=idx.start_ns,
            end_ns=idx.end_ns, metadata_names=idx.metadata_names,
            index_source=idx.index_source, key=self._source_keys[path],
        )

    def _skip_shard(self, path: Path, exc: Exception,
                    last_good_ns: Ns | None = None) -> None:
        """Quarantine once; retain trusted inventory even after a body failure."""
        if path in self._corrupt:
            return
        if self._source_origin.get(path, 0) != 0:
            raise exc
        self._corrupt.add(path)
        for inventory in self._inventory:
            for i, summary in enumerate(inventory):
                if summary.path == str(path):
                    inventory[i] = replace(summary, status="corrupt")
        self._shard_recovery(path).event(
            CorruptEvent.MCAP_SHARD_SKIPPED, exc=exc, last_good_ns=last_good_ns,
            detail=str(exc).replace(str(path), self._source_keys[path]),
        )

    def _metadata_candidates(self):
        """Prefer intact siblings without crossing known recording identities."""
        pairs = [(p, idx) for p, idx in zip(self._files, self._index, strict=True)
                 if p not in self._corrupt]
        if self._best_effort:
            identities: dict[int, tuple[set[str], set[str]]] = {}
            for path, idx in self._all_index.items():
                devices, recordings = identities.setdefault(
                    self._source_origin[path], (set(), set()))
                device = _detect_device(t for t, _, _ in idx.topics())
                if device is not None:
                    devices.add(device)
                rotation = self._rotation_ids.get(path)
                if rotation is not None:
                    recordings.add(rotation[0])
                if len(devices) > 1 or len(recordings) > 1:
                    raise RecordingReadError(
                        str(path), "cannot mix metadata from different devices or recordings")
        return sorted(pairs, key=lambda pair: pair[1].truncated)

    def _metadata_fallback(self, path: Path, detail: str) -> None:
        if self._best_effort:
            primary = next((p for p in self._source_origin
                            if self._source_origin[p] == self._source_origin[path]), None)
            if path != primary:
                self._shard_recovery(path).event(
                    CorruptEvent.METADATA_FALLBACK, detail=detail)

    def _seam_slack(self) -> Ns:
        """How far a chunk boundary hands time BACK, worst case, across streams.

        A recorder rolls to a new chunk without draining what it already holds,
        so chunk N+1's first message can predate chunk N's last by a wide margin
        — measured on a real 6-chunk ego session: **985, 374, 750, 74 and 316 ms**
        at the five seams. Within a chunk everything is ordered; only the seam
        inverts, and only between the two files that meet there.

        `_reorder`'s watermark follows arrival and is monotone, so once it has
        passed chunk N's tail those elements are gone — and chunk N+1 then yields
        earlier stamps into an already-advanced stream. At the old fixed 50 ms
        window that is a **silent** ordering break for every multi-chunk reader,
        not just one: `sync` drops pairs whose partner already left, a filter fed
        a backwards stamp rejects it, and a sidecar comes out non-monotone.

        The seam is a measurable property of the input, not a guess, and the
        per-file summaries are already indexed — so size the window from the data
        instead of picking a number big enough to hurt. Single-chunk sessions
        measure 0 and keep the caller's floor exactly; a session pays only for the
        overlap it actually has.

        Cost is real and worth stating: the heap holds roughly one window of
        elements, and in DECODED mode a stereo 1080p frame is ~6.2 MB, so a ~1 s
        window is a few hundred MB. `raw=True` holds the compressed AU (~35 KB)
        instead, which is why stages/merge can afford the same window cheaply.

        **A seam is a small overlap between otherwise sequential files**, and that
        is what makes this safe to do automatically. Two files that overlap for
        most of their span are not chunks at all — they are parallel streams that
        the caller flattened into one list, the mistake `__init__` documents. Left
        unchecked, that case measures an "overlap" of the entire recording and
        would buffer the whole file. So it is diagnosed and refused rather than
        accommodated: widening to a whole recording trades silent misordering for
        silent memory exhaustion, which is not a trade.
        """
        worst = 0
        for members in self._streams:
            for a, b in zip(members, members[1:], strict=False):
                ia, ib = self._index[a], self._index[b]
                if None in (ia.end_ns, ia.start_ns, ib.end_ns, ib.start_ns):
                    continue  # no summary; _scan() left the bounds unknown
                overlap = ia.end_ns - ib.start_ns
                if overlap <= 0:
                    continue
                # Compare against the FIRST file's span, not the shorter of the
                # two: a recording stopped shortly after a roll leaves a tiny
                # final chunk, and against that span an ordinary 1 s seam looks
                # like a 50% overlap — which would refuse to widen and hand back
                # the exact silent misordering this exists to fix. Parallel
                # streams also START together; chunks start a chunk apart.
                span = ia.end_ns - ia.start_ns
                started_together = abs(ib.start_ns - ia.start_ns) < overlap
                ra = self._rotation_ids[ia.path]
                rb = self._rotation_ids[ib.path]
                same_chain = (ra is not None and rb is not None and
                              ra[0] == rb[0] and rb[1] == ra[1] + 1)
                if not same_chain and started_together and overlap > span * _PARALLEL_OVERLAP_FRAC:
                    _log.warning(
                        "%s and %s overlap over %.0f%% of their span — these look "
                        "like PARALLEL streams flattened into one list, not chunks "
                        "of one. Pass them as separate arguments "
                        "(Session.open(rec, sidecars=[...])) or they will not "
                        "re-interleave.",
                        ia.path.name, ib.path.name, 100.0 * overlap / max(span, 1),
                    )
                    continue
                worst = max(worst, overlap)
        if worst > _MAX_SEAM_SLACK_NS:
            _log.warning(
                "chunk seams overlap by up to %.1f s, past the %.0f s ceiling — "
                "clamping. Elements beyond the clamp may still be emitted out of "
                "order; these files may not be chunks of one stream.",
                worst / 1e9, _MAX_SEAM_SLACK_NS / 1e9)
            worst = _MAX_SEAM_SLACK_NS
        elif worst > 0:
            _log.info(
                "chunk seams overlap by up to %.0f ms; widening the reorder "
                "window to cover it", worst / 1e6,
            )
        return worst

    @classmethod
    def open(
        cls,
        recording: Path | str,
        *,
        sidecars: Sequence[Path | str] = (),
        device: str | None = None,
        reorder_ns: Ns = 50_000_000,
        adapters: Mapping[str, AdapterFactory] | None = None,
        topic_mode: str = "auto",
        require_index: bool = False,
        best_effort: bool = False,
        on_event: Callable[[ShardBoundary | CorruptEvent], None] | None = None,
    ) -> Session:
        """A read-only recording plus sidecars from any (writable) root.

        ``adapters`` maps a wire schema name to an adapter factory, adding typed
        elements for THIS session only — see `visio_schema.reader.adapters`.
        """
        # Each sidecar is its OWN stream: it spans the recording rather than
        # following it, so it must merge against the chunks, not append to them.
        return cls(recording, *sidecars, device=device, reorder_ns=reorder_ns,
                   adapters=adapters, topic_mode=topic_mode,
                   require_index=require_index, best_effort=best_effort,
                   on_event=on_event)

    @contextmanager
    def part_session(self, part: FileSummary, *, require_index: bool = True):
        """Open one part without changing the parent's resolved topic names.

        `require_index=False` allows a linear scan of a truncated part (no
        chunk index); the default stays fail-closed on index-less parts.
        """
        if Path(part.path) in self._corrupt:
            raise RecordingReadError(part.path, "cannot open a quarantined shard")
        yield Session(part.path, device=self.device, require_index=require_index,
                      topic_mode="preserve" if self.device is None else "auto")

    # --- device ---------------------------------------------------------- #
    def _auto_device(self) -> str | None:
        """The device the RECORDING is prefixed with, ignoring canonical files.

        Detected PER FILE, not over the union. `SidecarWriter` writes canonical
        topics, and `_detect_device` returns None on the first non-prefixed topic
        it sees — so a union that included any sidecar used to collapse to None
        here, after which every recording topic failed to resolve and `stream()`
        went quiet. A file that carries no `/GILABS-*` prefix now contributes
        nothing rather than vetoing.

        Two files that disagree still give None: picking one arbitrarily is the
        kind of guess `_pick_stereo` refuses to make.
        """
        devs = {
            d
            for idx in self._index
            if (d := _detect_device(t for (t, _s, _n) in idx.topics())) is not None
        }
        return next(iter(devs)) if len(devs) == 1 else None

    @property
    def device(self) -> str | None:
        return self._device

    @property
    def truncated_files(self) -> list[Path]:
        """Files whose footer/summary never made it to disk, in session order.

        Non-empty means reads of those files return the recoverable PREFIX of a
        recording cut off mid-write — a consumer recording provenance should say
        so rather than pass its output off as covering the whole recording.
        """
        return [p for p in self._files if p in self._truncated]

    def _read_messages(
        self,
        path: Path,
        *,
        topics: Sequence[str] | None = None,
        start_ns: Ns | None = None,
        end_ns: Ns | None = None,
        validate_crcs: bool | None = None,
    ):
        """One file's ``(schema, channel, message)`` triples, truncation-aware.

        The single seam between the two physical read paths: an intact file keeps
        the summary-indexed reader (topic and window filtering skip whole
        chunks), a truncated one takes the linear prefix scan. Every message
        read in this class goes through here, so no call site can regress into
        opening a truncated file with `make_reader` — whose every entry point
        re-reads the absent footer.
        """
        if path in self._corrupt:
            raise RecordingReadError(str(path), "cannot read a quarantined shard")
        if path in self._truncated:
            context = self._shard_recovery(path)
            if validate_crcs is not None:
                context.best_effort = validate_crcs
            yield from _iter_messages_truncated(
                path, topics=topics, start_ns=start_ns, end_ns=end_ns,
                recovery=context, last_good_ns=self._all_index[path].end_ns)
            return
        with open(path, "rb") as f:
            yield from _checked_mcap_messages(
                make_reader(f, validate_crcs=(self._best_effort if validate_crcs is None
                                              else validate_crcs)).iter_messages(
                    topics=topics, start_time=start_ns, end_time=end_ns), path)

    def _iter_file_metadata(self, path: Path):
        """One file's MCAP metadata records, truncation-aware (as `_read_messages`)."""
        if path in self._corrupt:
            return
        try:
            if path in self._truncated:
                pending = list(_linear_metadata(path))
            else:
                with open(path, "rb") as f:
                    pending = list(make_reader(f).iter_metadata())
        except DATA_ERRORS as exc:
            if not self._best_effort or not self._recovery.is_data_error(exc):
                raise
            self._skip_shard(path, exc)
            return
        yield from pending

    # --- cheap indexed metadata (summary read; NO decode pass) ----------- #
    # "Cheap" is the INTACT file's guarantee, and it comes from the summary. A
    # tail-truncated file has none, so everything below costs the linear scan
    # `_FileIndex` already paid once — `truncated_files` is how a caller knows
    # which of the two it is holding.
    def topics(self) -> list[TopicInfo]:
        agg: dict[str, tuple[str, int]] = {}
        for idx in self._index:
            for topic, schema, n in idx.topics():
                canon = strip_device_topic_prefix(topic, self._device)
                if canon is None:
                    continue
                schema0, n0 = agg.get(canon, (schema, 0))
                agg[canon] = (schema or schema0, n0 + n)
        return [TopicInfo(t, s, n) for t, (s, n) in sorted(agg.items())]

    def schema_conflicts(self) -> dict[str, list[str]]:
        """Topics carrying more than one schema across the union, if any.

        `topics()` cannot show this: it aggregates per canonical topic and keeps
        the first schema it saw, so two inputs disagreeing look like one input.
        That is fine for counting and wrong for merging — half the messages would
        decode against the wrong descriptor and a viewer renders that without
        complaining. `SidecarWriter.channel` refuses it, but only on the message
        that reaches it, which for a full copy is minutes in.

        Empty on every recording this repo produces; reachable the moment a union
        includes a sidecar from somewhere else.
        """
        seen: dict[str, list[str]] = {}
        for idx in self._index:
            for topic, schema, _n in idx.topics():
                canon = strip_device_topic_prefix(topic, self._device)
                if canon is None or not schema:
                    continue
                if schema not in seen.setdefault(canon, []):
                    seen[canon].append(schema)
        return {t: v for t, v in seen.items() if len(v) > 1}

    @property
    def calibration(self) -> Calibration:
        if self._calibration is None:
            self._calibration = self._read_calibration()
        return self._calibration

    @property
    def calibrations(self):
        """Physical calibration maps keyed by the retained topic root."""
        from .calibration import read_calibrations

        if self._calibrations is None:
            topics = self._calib_topics()
            topics.extend(t for idx in self._all_index.values() for t, schema, _n in idx.topics()
                          if schema == "visio_schema.v1.calibration.FiducialCalibration"
                          and t.endswith("/fiducials"))
            rows = ((schema, strip_device_topic_prefix(topic, self._device), msg)
                    for schema, topic, msg in self._iter_calib(sorted(set(topics))))
            self._calibrations = read_calibrations(rows)
        return self._calibrations

    @property
    def metadata(self) -> SessionMeta:
        if self._metadata is None:
            self._metadata = self._read_metadata()
        return self._metadata

    def metadata_records(self) -> list[tuple[str, dict[str, str]]]:
        """Every MCAP metadata record across the union, verbatim, in file order.

        `metadata` above is the *interpreted* view (device, span, capture dict);
        this is the raw set, for a consumer that has to carry provenance forward
        rather than read it — stages/merge, so a merged file keeps each
        sidecar's `visio.derived` record instead of dropping it.

        Names may repeat and that is legal: `Writer.add_metadata` has no
        uniqueness check and appends one index entry per call, so N sidecars
        contribute N `visio.derived` records and all N read back. Returned as a
        list of pairs, never a dict, for exactly that reason.

        Collects every record, so unlike `_read_metadata` there is no early break
        — on a truncated file that is a full linear pass to the cut.
        """
        out: list[tuple[str, dict[str, str]]] = []
        for p in self._files:
            for m in self._iter_file_metadata(p):
                out.append((m.name, dict(m.metadata)))
        return out

    def metadata_record(self, name: str, **must_match: str) -> dict[str, str] | None:
        """The one metadata record with this `name` and these fields, else None.

        Raises when several match: names legitimately repeat (`metadata_records`
        explains why), so "the first one" is a coin toss between two sidecars that
        may describe different things. A consumer keying provenance off this cannot
        tell a wrong answer from a right one, so it must not get a wrong one.
        """
        hits = [kv for got, kv in self.metadata_records()
                if got == name
                and all(kv.get(k) == v for k, v in must_match.items())]
        if len(hits) > 1:
            where = " and ".join(f"{k}={v!r}" for k, v in must_match.items())
            raise ValueError(
                f"{len(hits)} {name!r} metadata records"
                + (f" matching {where}" if must_match else "")
                + " in this session — cannot tell which describes the topic being "
                  "read. Pass one sidecar at a time."
            )
        return hits[0] if hits else None

    def stream_summaries(self) -> list[StreamSummary]:
        """Per-stream inventory of the files this session read — descriptive
        only, from the summaries already parsed at construction (no extra I/O,
        no message scan, no interpretation).

        One `StreamSummary` per input stream, in constructor order. Known files
        follow recording/time order; wholly unknown files retain their original
        input slots. This is inventory order, not an inferred ordinal. Each `FileSummary`
        carries the file's size/status/message-count/time-bounds and the
        metadata-record NAMES it holds — enough for a caller to fingerprint the
        inputs or decide which files' metadata it wants to read, without this
        layer knowing what any of it means.
        """
        out: list[StreamSummary] = []
        for inventory, origin in zip(self._inventory, self._stream_origin, strict=True):
            order = _inventory_order(
                [summary.start_ns for summary in inventory],
                [summary.end_ns for summary in inventory],
                [self._rotation_ids.get(Path(summary.path)) for summary in inventory],
                [origin] * len(inventory),
            )
            out.append(StreamSummary(origin=origin, files=tuple(inventory[i] for i in order)))
        return out

    # --- per-frame exposure (frame_info), attached to every Frame ------- #
    def _exposure_tracks(self) -> dict[str, _ExposureTrack]:
        """Camera topic -> its exposure timeline; empty when the stream is off.

        Materialized rather than streamed because interpolating a gap needs the
        entry AFTER it, and attaching at `Frame` construction means the entry must
        already be in hand. A streaming join is possible — measured on a real
        capture, frame_info lands within ±1 message of its video frame, well inside
        the reorder window — but it would have to attach at *release* time instead,
        which is a restructure this does not need.

        ⚠ NOT cheap on a recording that enables the stream. frame_info is one
        message per frame, so it appears in EVERY mcap chunk: `iter_messages` reads
        and un-chunks all of them, measured at 484 MB of reads (99.8% of the file)
        to collect 0.6 MB of payloads, ~0.4 s warm. That is why the caller gates
        this on actually streaming a camera. It is a real second pass over the
        bytes — "never a decode pass" is true only of HEVC.

        Memory is metadata-scale: one small slotted entry per frame per camera.
        The "never load the episode" rule (``docs/alignment.md`` §0.2) is about
        decoded frames, which stay streaming.
        """
        if self._exposure is not None:
            return self._exposure
        want = [t for idx in self._index if _frame_info_is_current(idx)
                for t in _frame_info_topics(idx)]
        if not want:
            self._exposure = {}
            return self._exposure
        by_cam: dict[str, tuple[list[Ns], list[_ExposureEntry]]] = {}
        # Its OWN read, deliberately not the streaming one: an entry must be in
        # hand before the `Frame` it attaches to is constructed, so it cannot come
        # from the stream it is feeding, and interpolating a gap needs the entry
        # after it. One shared instance is safe here because `_parse_frame_info`
        # copies out immediately — unlike a `Record`, nothing escapes.
        proto = message_class(FRAME_INFO_SCHEMA)()
        want = sorted(set(want))
        for path, idx in zip(self._files, self._index, strict=True):
            # Not current: a sidecar, a chunk recorded before the stream was on, or
            # the retired layout (warned about in `_exposure_cams`).
            if not _frame_info_is_current(idx):
                continue
            for schema, ch, msg in self._read_messages(path, topics=want):
                if schema is None or schema.name != FRAME_INFO_SCHEMA:
                    continue
                canon = strip_device_topic_prefix(ch.topic, self._device)
                if canon is None:
                    continue
                cam = _strip_suffix(canon, FRAME_INFO_SUFFIX)
                proto.ParseFromString(msg.data)
                ts, exps = by_cam.setdefault(cam, ([], []))
                ts.append(msg.log_time)
                exps.append(_parse_frame_info(cam, msg.log_time, proto))
        out: dict[str, _ExposureTrack] = {}
        for cam, (ts, exps) in by_cam.items():
            # Chunks are read in first-message order and entries are monotonic
            # within one, so this is normally already sorted — check before
            # permuting rather than rebuilding both lists unconditionally.
            if any(a > b for a, b in zip(ts, ts[1:], strict=False)):
                order = sorted(range(len(ts)), key=ts.__getitem__)
                ts = [ts[i] for i in order]
                exps = [exps[i] for i in order]
            _reject_duplicate_stamps(cam, ts)
            out[cam] = _ExposureTrack(ts, exps)
        self._exposure = out
        return out

    def _calib_topics(self) -> list[str]:
        """Calibration topics only — schema alone is not enough.

        A recording also carries `/tf` (`foxglove.FrameTransform`), which is a
        *runtime pose stream* (`world -> ego/imu/0`), not calibration: thousands of
        messages per file. Matching on schema alone seeks and parses every one of
        them on each `.calibration` access, and lands them in the same dict the
        extrinsics are picked from. Require the calibration topic suffix too.
        """
        out = []
        for idx in self._all_index.values():
            for topic, schema, _n in idx.topics():
                if _is_calibration_topic(topic, schema):
                    out.append(topic)
        return sorted(set(out))

    def _read_calibration(
        self, rows: Iterable[tuple[str, str, object]] | None = None,
    ) -> Calibration:
        cams: dict[str, CameraCalib] = {}
        stereo_R = stereo_T = None
        baseline = cam_imu_dt = imu_rate = None
        accel_nd = gyro_nd = None
        want = self._calib_topics()
        if not want:
            return Calibration(cams=cams)
        seen_tf: dict[str, tuple] = {}
        for schema_name, topic, msg in (self._iter_calib(want) if rows is None else rows):
            canon = strip_device_topic_prefix(topic, self._device)
            if canon is None:
                continue
            if schema_name == CAM_CALIB_SCHEMA and _cam_key(canon) not in cams:
                cams[_cam_key(canon)] = _parse_camera_calib(canon, msg)
            elif schema_name == FRAME_TF_SCHEMA and canon not in seen_tf:
                if not msg.ListFields():
                    # The firmware publishes an empty FrameTransform on the
                    # reference camera's extrinsics topic when cam0 has no
                    # external parent pose — a tombstone, not a pose: the
                    # self-transform is identity by definition. read_calibrations
                    # already ignores it; this flat reader must too (parsing it
                    # crashes scipy on the zero-norm quaternion). An empty
                    # transform on any OTHER sensor is corruption, not a
                    # tombstone, and must not pass as "no calibration".
                    if canon.endswith("/camera/0" + _EXTRINSICS_SUFFIX):
                        continue
                    raise ValueError(
                        f"{canon}: empty FrameTransform — only the reference "
                        "camera may publish one as a tombstone"
                    )
                seen_tf[canon] = _parse_frame_transform(msg)
            elif schema_name == IMU_CALIB_SCHEMA and cam_imu_dt is None:
                cam_imu_dt, imu_rate, accel_nd, gyro_nd = _parse_imu_calib(msg)
        stereo = _pick_stereo(seen_tf)
        if stereo is not None:
            stereo_R, stereo_T = stereo
            baseline = float(np.linalg.norm(stereo_T))
        return Calibration(
            cams=cams,
            stereo_R=stereo_R,
            stereo_T=stereo_T,
            baseline_m=baseline,
            T_cam_imu=_pick_cam_imu(seen_tf),
            T_cam_tcp=_pick_cam_tcp(seen_tf),
            cam_imu_dt_ns=cam_imu_dt,
            imu_rate_hz=imu_rate,
            accel_noise_density=accel_nd,
            gyro_noise_density=gyro_nd,
        )

    def _iter_calib(self, want_topics: list[str]) -> Iterator[tuple[str, str, object]]:
        """Seek only the calib topics, first file wins PER TOPIC — INTACT files first.

        Every file in a session carries the same calibration, so which one answers
        is free — except that a truncated file may hold only PART of it, and "first
        file wins" would then let a half-answer suppress an intact sibling holding
        the rest. Silently returning a `Calibration` with no `T_cam_imu` is worse
        than reading one more file, so intact files are asked first and a truncated
        one only stands in when none of them carries calibration at all.

        The accounting is PER TOPIC, not per file. A session is not always one
        camera's worth of calibration: a sidecar publishes the model its OWN images
        are in (`<topic>/sampled/intrinsics` beside the recording's
        `/ego/camera/1/intrinsics`), and those are different cameras under different
        keys. Stopping at the first file that yields anything would let whichever
        file sorted first answer for the whole session — and since intact files sort
        ahead of truncated ones, an intact one-topic sidecar beside a truncated
        recording would suppress that recording's stereo and IMU extrinsics outright.
        So keep going until every wanted topic has been seen.

        On an intact file the read is a chunk-index seek (`_chunks_matching_topics`
        drops every chunk with no calib channel, so a file without them costs zero
        chunk reads). A truncated file has no index to seek by and is a full linear
        pass, which is why the per-file `idx.topics()` pre-filter below matters
        there and is free here. The usual multi-chunk session costs exactly what it
        did before: every chunk carries the same topics, so the first file completes
        `seen` and the rest are skipped unread by that same pre-filter.
        """
        want = set(want_topics)
        seen: set[str] = set()
        if not want:
            return
        # Establish the raw capture even when calibration is requested first.
        capture_ids = {0: self.metadata.capture.get("id")} if self._best_effort else {}
        for path, idx in self._metadata_candidates():
            here = {t for (t, _s, _n) in idx.topics()} & want
            if here <= seen:   # nothing this file adds (empty set included)
                continue
            pending: dict[str, tuple[str, str, object]] = {}
            origin = self._source_origin[path]
            candidate_id = None
            try:
                if self._best_effort:
                    if idx.metadata_names is None or CAPTURE_METADATA in idx.metadata_names:
                        candidate_id = self._read_capture_metadata(path).get("id")
                    if path in self._corrupt:
                        continue
                    if (capture_ids.get(origin) and candidate_id
                            and capture_ids[origin] != candidate_id):
                        continue
                for schema, channel, msg in self._read_messages(
                        path, topics=sorted(here - seen)):
                    if schema is None or channel.topic in seen or channel.topic in pending:
                        continue
                    proto = message_class(schema.name)()
                    proto.ParseFromString(msg.data)
                    if self._best_effort:
                        canon = strip_device_topic_prefix(channel.topic, self._device)
                        if canon is not None:
                            _validate_calib_record(schema.name, canon, proto)
                    pending[channel.topic] = (schema.name, channel.topic, proto)
                    if here <= seen | pending.keys():
                        # Everything this file can contribute, contributed. A recording
                        # republishes its calibration once per chunk — 131 times per
                        # topic on a real session — and without this the loop runs the
                        # file to exhaustion, decompressing every chunk that carries one
                        # so `_read_calibration` can discard 650 of 655 messages.
                        break
            except DATA_ERRORS as exc:
                if not self._best_effort or not self._recovery.is_data_error(exc):
                    raise
                self._skip_shard(path, exc)
                continue
            if pending:
                if candidate_id and not capture_ids.get(origin):
                    capture_ids[origin] = candidate_id
                    if origin == 0:
                        self._metadata = replace(
                            self.metadata, capture={**self.metadata.capture, "id": candidate_id})
                self._metadata_fallback(path, "calibration recovered from a healthy sibling")
            for topic, row in pending.items():
                seen.add(topic)
                yield row
            if seen >= want:
                return
        if self._best_effort and seen != want:
            raise RecordingReadError(
                "session", f"declared calibration topics are unavailable: {sorted(want - seen)}")

    def _read_capture_metadata(self, path: Path) -> dict[str, str]:
        """Read one candidate transactionally before committing its contribution."""
        capture: dict[str, str] = {}
        for md in self._iter_file_metadata(path):
            if md.name == CAPTURE_METADATA and not capture:
                capture = dict(md.metadata)
                if not self._best_effort:
                    break
        return capture

    def _read_metadata(self) -> SessionMeta:
        capture: dict[str, str] = {}
        for path, _idx in self._metadata_candidates():
            if self._best_effort and self._source_origin[path] != 0:
                continue
            pending: dict[str, str] = {}
            try:
                pending = self._read_capture_metadata(path)
            except DATA_ERRORS as exc:
                if not self._best_effort or not self._recovery.is_data_error(exc):
                    raise
                self._skip_shard(path, exc)
                continue
            if pending:
                capture = pending
                self._metadata_fallback(path, "capture metadata recovered from a healthy sibling")
                break
        if (self._best_effort and not capture
                and any(self._source_origin[path] == 0
                        and CAPTURE_METADATA in (idx.metadata_names or ())
                        for path, idx in self._all_index.items())):
            raise RecordingReadError(
                "session", "declared capture metadata is unavailable in all recording shards")
        starts = [i.start_ns for i in self._index
                  if i.path not in self._corrupt and i.start_ns is not None]
        ends = [i.end_ns for i in self._index
                if i.path not in self._corrupt and i.end_ns is not None]
        return SessionMeta(
            device=self._device,
            start_ns=min(starts) if starts else None,
            end_ns=max(ends) if ends else None,
            capture=capture,
        )

    # --- the single forward streaming pass ------------------------------- #
    def stream(
        self,
        topics: Sequence[str] | None = None,
        *,
        start_ns: Ns | None = None,
        end_ns: Ns | None = None,
        gray: bool = False,
        gpu: bool = False,
        raw: bool | Collection[str] = False,
        parallel_decode: bool = False,
        attach_exposure: bool = True,
    ) -> Iterator[Element]:
        """Yield ``Frame | ImuSample | Record`` in strict capture-time order.

        ``topics`` selects canonical (prefix-stripped) topics; ``None`` = all
        decodable (video + IMU). ``gray=True`` decodes mono8 (VIO). Bounded
        memory: only a handful of decoded frames + one reorder window live.

        ``gpu=True`` selects the NVDEC device-resident RGB decoder for the
        **camera** streams (the depth fast-path): frames come out as on-GPU cupy
        arrays with the *same* timestamps and frame set as the CPU path. This is
        a construction-time choice — the decoder class is bound once here, ops
        downstream never branch on it. Mixed camera+IMU streaming is supported:
        NVDEC's deep pipeline hands frames back later than the access unit that
        produced them, so the reorder window is widened by ``_NVDEC_LAG_NS`` to
        keep the interleave in ``t_ns`` order (it costs ~15 device frames of heap).
        VIO stays on the CPU/PyAV path; ``gray`` is unsupported with ``gpu``.

        ``raw=True`` is **passthrough**: every topic, no decoding at all. Each
        message comes back as a `Record` whose `data` holds the wire payload and
        whose `msg` is None, so it can be written straight into another MCAP with
        no parse and no re-serialize. With ``topics=None`` it selects EVERYTHING
        rather than the decodable set — the only mode that does, because the point
        is to reproduce a file rather than to interpret it. It also keeps the
        reorder heap cheap: a compressed H.265 AU is ~35 KB against a decoded
        1080p frame's ~6.2 MB, which is what makes a seam-sized window affordable.

        ``raw`` also takes a **collection of canonical topics**: those stream as
        passthrough `Record`s while every other selected topic decodes normally, in
        ONE ordered pass. That is what a packager needs — stream-copy the video's
        compressed access units while the IMU arrives already unbundled as
        `ImuSample` — and a whole-call flag cannot express it, which used to force
        consumers into two passes or a hand-rolled merge. ``topics`` must be given
        and must contain them, so naming a raw topic that was never selected is an
        error at the call rather than silence in the stream.

        ``parallel_decode=True`` decodes each camera topic on its own worker thread
        (CPU path only), ahead of the consumer. The stream is unchanged — same
        elements, same order, same pixels — it only stops being bound by one core:
        a 4+2+2-camera rig at 1080p decodes ~4-5x faster on a many-core host.
        """
        if parallel_decode and (raw is True or gpu):
            raise ValueError(
                "stream(parallel_decode=True) parallelizes the CPU decoder, so it "
                "cannot combine with raw=True (no decoding) or gpu=True (NVDEC)"
            )
        if raw and (gray or gpu):
            raise ValueError(
                "stream(raw=True) does not decode, so `gray`/`gpu` — which only "
                "choose a decoder — cannot apply"
            )
        raw_all = raw is True
        raw_set = frozenset() if isinstance(raw, bool) else frozenset(raw)
        want = set(topics) if topics is not None else None
        if raw_set and want is None:
            raise ValueError(
                "stream(raw=<topics>) names a SUBSET of what is streamed, so "
                "`topics` must be given too; use raw=True for whole-call passthrough"
            )
        if raw_set and not raw_set <= want:
            raise ValueError(
                "stream(raw=…) names topics that are not in `topics`: "
                f"{', '.join(sorted(raw_set - want))}"
            )
        if gpu and want is not None:
            # NVDEC has no MJPEG entry, so a named image topic would otherwise raise
            # from inside the generator on its first message, nowhere near the call
            # that chose `gpu`. Scoped to NAMED topics: an unnamed stills sidecar is
            # not in `_DECODABLE`, so a bare `stream(gpu=True)` is unaffected and the
            # depth path keeps working on any session that unions one.
            stills = sorted(set(self._topics_of_schema(IMAGE_SCHEMA)) & want)
            if stills:
                raise ValueError(
                    f"stream(gpu=True) cannot decode {IMAGE_SCHEMA} topics — NVDEC "
                    f"has no MJPEG decoder. Drop gpu=True for: {', '.join(stills)}"
                )
        # `raw` decodes nothing, so binding a backend would raise on a combination
        # the check above has already excused.
        exposure_cameras = frozenset()
        explicit_info = set()
        if not raw_all and attach_exposure:
            selected = (want if want is not None else
                        {t.topic for t in self.topics() if t.schema_name in _DECODABLE})
            exposure_cameras = self._exposure_cams() & (selected - raw_set)
            if exposure_cameras:
                explicit_info = {cam + FRAME_INFO_SUFFIX for cam in exposure_cameras} & selected
                want = selected | {cam + FRAME_INFO_SUFFIX for cam in exposure_cameras}
        pool = DecodePool() if parallel_decode else None
        make_decoders = (None if raw_all else
                         self._decoder_binder(gray, gpu, "stream", attach_exposure=False,
                                              pool=pool))
        # Eager checks, lazy body — the shape `keyframe_stream` uses, and why every
        # check above fires at the CALL rather than on the first `next()`.
        return self._stream_elements(
            want, start_ns=start_ns, end_ns=end_ns,
            make_decoders=make_decoders, raw_all=raw_all, raw_set=raw_set,
            reorder_ns=self._reorder_ns + (_NVDEC_LAG_NS if gpu else 0),
            exposure_cameras=exposure_cameras, explicit_info=explicit_info,
            pool=pool)

    def _stream_elements(
        self, want: set[str] | None, *, start_ns: Ns | None, end_ns: Ns | None,
        make_decoders, raw_all: bool, reorder_ns: Ns,
        raw_set: frozenset[str] = frozenset(),
        exposure_cameras: frozenset[str] = frozenset(),
        explicit_info: frozenset[str] = frozenset(),
        pool: DecodePool | None = None,
    ) -> Iterator[Element]:
        # Early-stop bound pushed into the reader. `end_ns` alone would be correct
        # (mcap's `end_time` is exclusive, exactly `_in_window`'s `t < end_ns`), but
        # widen it by the reorder window so the heap sees every message that could
        # still reorder AHEAD of an in-window element before the feed is cut — the
        # same slack `_reorder`'s watermark waits out. Without this the pass decoded
        # every remaining frame to EOF (and opened later chunks) only to have
        # `_in_window` drop them, which is pathological for video: an end-bounded 2 s
        # window paid to decode the rest of the recording.
        #
        # `start_ns` is symmetric but ONLY at whole-file granularity: a file that
        # ends before the window cannot hold an in-window element, so it is skipped
        # unopened (see `_one_stream`). It is still NOT pushed INTO the reader — a
        # decoder entering a chunk mid-GOP has no keyframe, so the file that CONTAINS
        # `start_ns` is read from its head and `_in_window` trims the front. Widen by
        # the reorder window on this side too: an element whose `t_ns` is in-window
        # can arrive (log_time, which bounds the file's summary) up to `reorder_ns`
        # earlier, so a file ending within that slack of `start_ns` may still carry
        # one. Without this a sparse window late in a long sharded recording decoded
        # every preceding shard — the mirror of the end-bound pathology above.
        context_ns = max(1_000_000_000, reorder_ns) if exposure_cameras else reorder_ns
        end_read = None if end_ns is None else end_ns + context_ns
        start_read = None if start_ns is None else start_ns - reorder_ns
        # Best-effort reads must not traverse an arbitrarily old broken island
        # for an IMU bundle. Strict reads retain their unrestricted offset support.
        early_context_ns = max(context_ns, 2_000_000_000) if self._best_effort else context_ns
        info_start = None if start_ns is None else start_ns - early_context_ns

        def _one_stream(members: list[int]) -> Iterator[tuple[Ns, Ns, Element]]:
            state = None
            previous = None
            for i, file_want in self._window_members(
                    members, start_read, end_read, want, raw_all, raw_set, info_start):
                idx = self._index[i]
                if idx.path in self._corrupt:
                    state = previous = None
                    continue
                rotation = self._rotation_ids[idx.path]
                continuing = (not idx.truncated and rotation is not None
                              and rotation[2] and previous is not None and
                              rotation[0] == previous[0] and rotation[1] == previous[1] + 1)
                if not continuing:
                    if state is not None and "flush" in state:
                        yield from state["flush"]()
                    state = {} if rotation is not None and not raw_all else None
                last_good = None
                try:
                    for row in self._iter_file(
                        self._files[i], idx, file_want, make_decoders, raw_all,
                        end_ns=end_read, raw_set=raw_set, decoder_state=state,
                    ):
                        last_good = row[1]
                        yield row
                except DATA_ERRORS as exc:
                    if not self._best_effort or not self._recovery.is_data_error(exc):
                        raise
                    self._skip_shard(idx.path, exc, last_good_ns=last_good)
                    state = previous = None
                    continue
                if idx.truncated:
                    if state is not None and "flush" in state:
                        yield from state["flush"]()
                    state = previous = None
                else:
                    previous = rotation
            if state is not None and "flush" in state:
                yield from state["flush"]()

        def _raw() -> Iterator[tuple[Ns, Ns, Element]]:
            # Merged ACROSS streams by arrival, concatenated within one. Only one
            # file per stream is open at a time, so the cost is per stream rather
            # than per file. Keyed on arrival (item[1]) to match `_reorder`'s
            # watermark, which follows arrival and not the element's own `t_ns`.
            gens = [_one_stream(m) for m in self._streams if m]
            if len(gens) == 1:
                yield from gens[0]
                return
            yield from heapq.merge(*gens, key=lambda it: it[1])

        # start/end and `t_ns` are the same clock — both are log_time (the bounds
        # come from SessionMeta's summary message_start_time/message_end_time).
        ordered = _reorder(_raw(), reorder_ns)
        if pool is not None:
            ordered = pool.resolve(ordered)
        if exposure_cameras:
            from .exposure import join_exposure
            ordered = join_exposure(ordered, exposure_cameras, emit_topics=explicit_info,
                                    max_gap_ns=max(1_000_000_000, reorder_ns))
        try:
            for el in ordered:
                if _in_window(el.t_ns, start_ns, end_ns):
                    yield el
        finally:
            if pool is not None:
                pool.close()

    def _selected_video(self, idx, want, raw_set):
        selected = set(self._wanted_prefixed(idx, want))
        return {
            strip_device_topic_prefix(topic, self._device)
            for topic, schema, count in idx.topics()
            if count and topic in selected and schema == VIDEO_SCHEMA
            and strip_device_topic_prefix(topic, self._device) not in raw_set
        }

    def _early_topics(self, idx, want, raw_set, info_start):
        if self._best_effort and not _spans_window(idx, info_start, None):
            return set()
        selected = set(self._wanted_prefixed(idx, want))
        # IMU offsets have no schema upper bound; a bundle in an old shard can
        # still emit in-window samples. Read those topics without old video.
        return {
            strip_device_topic_prefix(topic, self._device)
            for topic, schema, count in idx.topics()
            if count and topic in selected
            and strip_device_topic_prefix(topic, self._device) not in raw_set
            and (schema in {IMU_RAW_SCHEMA, IMU_QUAT_SCHEMA} or schema in self._adapters
                 or (topic.endswith(FRAME_INFO_SUFFIX)
                     and _spans_window(idx, info_start, None)))
        }

    def _window_members(self, members, start_ns, end_ns, want, raw_all, raw_set,
                        info_start):
        """Skip independent shards, retaining only required decode/sample context."""
        chains = []
        previous = None
        for i in members:
            idx = self._index[i]
            if idx.path in self._corrupt:
                previous = None
                continue
            rotation = self._rotation_ids[idx.path]
            if (idx.truncated or rotation is None or not rotation[2] or previous is None
                    or rotation[0] != previous[0] or rotation[1] != previous[1] + 1):
                chains.append([])
            chains[-1].append(i)
            previous = None if idx.truncated else rotation
        selected = {}
        for chain in chains:
            overlaps = [pos for pos, i in enumerate(chain)
                        if _spans_window(self._index[i], start_ns, end_ns)]
            if not overlaps:
                continue
            first, last = overlaps[0], overlaps[-1]
            marked = self._rotation_ids[self._index[chain[first]].path] is not None
            if (marked and start_ns is not None and not raw_all
                    and VIDEO_SCHEMA not in self._adapters):
                preceding = set().union(*(
                    self._selected_video(self._index[i], want, raw_set)
                    for i in chain[:first]))
                needed = preceding & set().union(*(
                    self._selected_video(self._index[i], want, raw_set)
                    for i in chain[first:last + 1]))
                first = self._preroll_start(chain, first, start_ns, needed)
            selected.update((i, want) for i in chain[first:last + 1])
        if start_ns is not None and not raw_all:
            for i in members:
                idx = self._index[i]
                if idx.path in self._corrupt:
                    continue
                if i in selected or _spans_window(idx, start_ns, end_ns):
                    continue
                if idx.end_ns is not None and idx.end_ns < start_ns:
                    topics = self._early_topics(idx, want, raw_set, info_start)
                    if topics:
                        selected[i] = topics
        for i in members:
            if i in selected:
                yield i, selected[i]

    def _preroll_start(self, chain, first, start_ns, needed):
        # Independent wrist cameras can need a different preceding keyframe.
        # Inspect access units without decoding the preceding recording.
        if not needed:
            return first
        for pos in range(first, -1, -1):
            idx = self._index[chain[pos]]
            if idx.path in self._corrupt or idx.truncated:
                return pos + 1 if pos < first else first
            names = {topic: strip_device_topic_prefix(topic, self._device)
                     for topic, schema, count in idx.topics()
                     if count and schema == VIDEO_SCHEMA
                     and strip_device_topic_prefix(topic, self._device) in needed}
            if not names:
                continue
            try:
                for _schema, channel, msg in self._read_messages(
                        idx.path, topics=list(names), end_ns=start_ns + 1):
                    if names[channel.topic] not in needed:
                        continue
                    video = message_class(VIDEO_SCHEMA).FromString(msg.data)
                    if is_keyframe(video.format, video.data):
                        needed.discard(names[channel.topic])
                        if not needed:
                            return pos
            except DATA_ERRORS as exc:
                if not self._best_effort or not self._recovery.is_data_error(exc):
                    raise
                self._skip_shard(idx.path, exc)
                return pos + 1 if pos < first else first
        return 0

    def _rotation_identity(self, idx: _FileIndex) -> _RotationIdentity | None:
        if idx.metadata_names is not None and ROTATION_METADATA not in idx.metadata_names:
            return None
        rows = [m.metadata for m in self._iter_file_metadata(idx.path)
                if m.name == ROTATION_METADATA]
        try:
            return _rotation_from_metadata(rows, idx.path)
        except ValueError as exc:
            # This pure validator raises only for malformed rotation identities.
            raise RecordingCorruption(str(exc)) from exc

    def _wanted_prefixed(
        self, idx: _FileIndex, want: set[str] | None, raw_all: bool = False
    ) -> list[str]:
        """Prefixed topic names to read from this file.

        ``want is None`` -> the decodable set only (video + IMU), unchanged: a bare
        ``stream()`` over a session that unions sidecars must not suddenly start
        emitting every derived topic.

        ``want`` given -> exactly what was asked for, **any schema**. Naming a
        derived topic IS the opt-in, so a sidecar reads back identically to a
        native stream and `sync` can match it to its frames. It used to be
        silently dropped here, which is the defect `docs/output.md` recorded.
        """
        out = []
        for topic, schema, _n in idx.topics():
            canon = strip_device_topic_prefix(topic, self._device)
            if canon is None:
                continue
            if raw_all and want is None:
                out.append(topic)  # passthrough: EVERY topic, decodable or not
            elif want is None:
                if schema in _DECODABLE:
                    out.append(topic)
            elif canon in want:
                out.append(topic)
        return out

    def _iter_file_raw(
        self, path: Path, wanted: list[str], *, end_ns: Ns | None = None,
    ) -> Iterator[tuple[Ns, Ns, Element]]:
        """Passthrough: no decoder, no descriptor resolution, no parse.

        Split out from `_iter_file` rather than branched inside it, because the
        point is everything this does NOT do — the decoder construction below
        would open PyAV per chunk for streams nobody is going to decode, and the
        descriptor resolution would demand a generated module for schemas we are
        only copying. `t_ns == arrival` here: nothing expands into the future the
        way an IMU bundle does, so the pair is degenerate on purpose.
        """
        for schema, ch, msg in self._read_messages(
            path, topics=wanted, end_ns=end_ns):
            if schema is None:
                continue
            canon = strip_device_topic_prefix(ch.topic, self._device)
            t = msg.log_time
            yield t, t, Record(canon, t, schema.name, None, msg.data)

    def _build_adapters(self, idx: _FileIndex, wanted: set[str], make_decoders,
                        recovery: ReadRecovery | None = None) -> dict:
        """One adapter per schema this pass will meet, built before the first read.

        Video and stills are bound unconditionally and IN THAT ORDER: `flush`
        iterates this dict, and the NVDEC tail has to drain video before stills,
        which is the order the dispatch chain this replaced flushed in. Binding a
        decoder for a schema the file does not carry is free — its decoder dict
        stays empty and its `flush` yields nothing.

        Derived schemas resolve here too, so an unresolvable one fails on the
        first read OF ITS FILE rather than partway through it. Not at open: this
        runs per chunk, so chunk 6 of 8 still fails on chunk 6.
        """

        def class_for(name: str) -> type:
            # Either the global descriptor pool (types this reader knows by name)
            # or the file's own embedded FileDescriptorSet (anything derived), so
            # a sidecar carrying a type this process never imported still reads.
            if name in _NATIVE_SCHEMAS:
                return message_class(name)
            rec = idx.schema_rec[name]
            return resolve_message_class(
                name, encoding=rec.encoding, descriptor_set=rec.data,
                where=str(idx.path),
            )

        ctx = AdapterContext(make_decoders=make_decoders, message_class_for=class_for,
                             recovery=recovery)
        over = self._adapters
        adapters = {
            name: build_adapter(name, ctx, overrides=over) for name in _PREBUILT
        }
        for topic, schema_name, _n in idx.topics():
            if topic not in wanted or schema_name in adapters:
                continue
            if schema_name not in _PREBUILT and schema_name in idx.schema_rec:
                adapters[schema_name] = build_adapter(schema_name, ctx, overrides=over)
        return adapters

    def _iter_file(
        self, path: Path, idx: _FileIndex, want: set[str] | None,
        make_decoders, raw_all: bool = False, *, end_ns: Ns | None = None,
        raw_set: frozenset[str] = frozenset(), decoder_state: dict | None = None,
    ) -> Iterator[tuple[Ns, Ns, Element]]:
        # Topic-filtered read: skip the discarded majority (IMU-quat, audio, …)
        # instead of building a Python object per message like read_mcap. The
        # MCAP `log_time` IS the NTP-corrected wire stamp (see the module
        # docstring), so use it directly and unmodified.
        # Each element carries (t_ns, arrival_ns, element). They differ only for
        # IMU: a bundle expands to samples up to ~1 s past the bundle's own
        # arrival, and the reorder watermark must follow arrival rather than
        # those expanded sample times — see _reorder.
        wanted = self._wanted_prefixed(idx, want, raw_all)
        if not wanted:
            return
        if raw_all:
            yield from self._iter_file_raw(path, wanted, end_ns=end_ns)
            return
        # Per-topic passthrough: adapters are built for the DECODED subset only, so a
        # raw topic still costs no descriptor resolution and needs no generated
        # module — the property `_iter_file_raw` exists to protect, kept here for the
        # mixed case. The read itself is shared: one `_read_messages` pass serves
        # both kinds, which is what makes a single ordered stream possible.
        decoded = {t for t in wanted
                   if strip_device_topic_prefix(t, self._device) not in raw_set}
        carry_video = decoder_state is not None and VIDEO_SCHEMA not in self._adapters

        recovery = self._shard_recovery(path)

        def bind(proto):
            if not carry_video or proto.DESCRIPTOR.full_name != VIDEO_SCHEMA:
                return make_decoders(proto, recovery=recovery)
            emit, flush = make_decoders(proto, state=decoder_state, recovery=recovery)
            decoder_state["flush"] = flush
            return emit, flush

        adapters = self._build_adapters(idx, decoded, bind, recovery)
        for schema, ch, msg in self._read_messages(
            path, topics=wanted, end_ns=end_ns):
            if schema is None:
                continue
            canon = strip_device_topic_prefix(ch.topic, self._device)
            if canon in raw_set:
                t = msg.log_time
                yield t, t, Record(canon, t, schema.name, None, msg.data)
                continue
            adapter = adapters.get(schema.name)
            if adapter is None:
                continue
            if carry_video and schema.name == VIDEO_SCHEMA:
                seqs = decoder_state.setdefault("sequences", {})
                previous = seqs.get(canon)
                if previous is not None and msg.sequence != (previous + 1) % (1 << 32):
                    if "reset_topic" in decoder_state:
                        decoder_state["reset_topic"](canon)
                    else:
                        if "flush_topic" in decoder_state:
                            yield from decoder_state["flush_topic"](canon)
                        decoder_state.get("decoders", {}).pop(canon, None)
                        decoder_state.get("formats", {}).pop(canon, None)
                seqs[canon] = msg.sequence
            if schema.name == VIDEO_SCHEMA:
                recovery.message_sequence = msg.sequence
            yield from adapter.emit(msg.data, canon, msg.log_time)
        for name, adapter in adapters.items():
            if not carry_video or name != VIDEO_SCHEMA:
                yield from adapter.flush()

    # --- sparse video: keyframes only, so P-frames are never decoded ----- #
    def keyframe_cadence(self, topic: str) -> KeyframeCadence | None:
        """Measure how often ``topic`` carries a keyframe. ``None`` if unmeasurable.

        The query half of the sparse-sampling pair: ask what the bitstream offers,
        then ask :meth:`keyframe_stream` for every n-th of them. Split in two
        deliberately — the caller owns the policy (round down? refuse? warn?), and
        a `stream()`-style knob that silently picked one would hide the fact that
        the achievable rate is quantised by the GOP.

        A bounded probe: it parses AU headers (never pixels) until it has
        `_CADENCE_KEYFRAMES` keyframes or has looked at `_CADENCE_AUS` of them,
        walking on to the next chunk if the first holds under two. Cached per
        topic, so the read that follows does not pay for it again.

        ``None`` means exactly one thing: **fewer than two keyframes**, so there is
        no spacing to measure — for a healthy recording, a clip shorter than one
        GOP, where `every_n = 1` is the right answer anyway. A codec with no parser
        here raises instead, from this method and from `keyframe_stream` alike, so
        the two entry points fail identically rather than one of them reporting
        "short clip" for an AV1 file the other will refuse outright.
        """
        if topic not in self._cadence:
            self._require_video_topic(topic)
            self._cadence[topic] = self._measure_cadence(topic)
        return self._cadence[topic]

    def _measure_cadence(
        self, topic: str, *, recovery: ReadRecovery | None = None,
    ) -> KeyframeCadence | None:
        video = message_class(VIDEO_SCHEMA)()
        for path, prefixed in self._video_files(topic):
            stamps: list[Ns] = []
            positions: list[int] = []
            try:
                for n, (t_ns, key) in enumerate(
                    self._iter_video_aus(path, prefixed, topic, video, recovery=recovery)
                ):
                    if key:
                        stamps.append(t_ns)
                        positions.append(n)
                    if len(stamps) >= _CADENCE_KEYFRAMES or n + 1 >= _CADENCE_AUS:
                        break
            except DATA_ERRORS as exc:
                if not self._best_effort or not self._recovery.is_data_error(exc):
                    raise
                self._skip_shard(path, exc)
                continue
            if len(stamps) < 2:
                continue  # a chunk shorter than one GOP; try the next
            period_ns = int(round(float(np.median(np.diff(stamps)))))
            if period_ns <= 0:
                continue  # duplicate stamps — `every_n_for` would divide by this
            return KeyframeCadence(
                topic=topic,
                period_ns=period_ns,
                frames_per_gop=int(round(float(np.median(np.diff(positions))))),
                sampled=len(stamps),
            )
        return None

    def _video_files(self, topic: str, *, start_ns=None, end_ns=None):
        """Each file that can carry `topic` in `[start_ns, end_ns)`, in order.

        Files whose indexed span misses the window are never opened — the summary
        already holds their bounds, so a short window over a long session costs
        the chunks it overlaps rather than all of them.
        """
        for path, idx in zip(self._files, self._index, strict=True):
            if path in self._corrupt:
                continue
            prefixed = self._video_topic_in(idx, topic)
            if prefixed is None or not _spans_window(idx, start_ns, end_ns):
                continue
            yield path, prefixed

    def _iter_video_aus(
        self, path: Path, prefixed: str, canon: str, video, *,
        start_ns: Ns | None = None, end_ns: Ns | None = None,
        recovery: ReadRecovery | None = None,
    ) -> Iterator[tuple[Ns, bool]]:
        """Yield ``(t_ns, is_keyframe)`` per access unit of one file's video topic.

        ⚠ ``video`` is a SHARED buffer holding the current AU, exactly as
        ``_iter_file`` uses it: a consumer must read ``video.data`` / ``.format`` /
        ``.frame_id`` before asking for the next item. That aliasing is what lets
        the probe and the decode path run the same loop without either of them
        copying a 33 KB payload per message.

        The window is pushed into ``_read_messages``, whose ``[start, end)`` is
        the same half-open bound ``_in_window`` applies, so on an intact file
        out-of-window chunks are skipped through the message index instead of
        read and discarded (a truncated file filters per message — it has no
        index to skip by).
        """
        context = recovery or self._shard_recovery(path)
        messages = self._read_messages(
            path, topics=[prefixed], start_ns=start_ns, end_ns=end_ns,
            validate_crcs=context.best_effort)
        for _schema, _ch, msg in messages:
            context.message_sequence = msg.sequence
            try:
                video.ParseFromString(msg.data)
            except DecodeError as exc:
                if not context.best_effort:
                    raise
                context.event(CorruptEvent.VIDEO_AU_PROTOBUF_DROPPED,
                              topic=canon, timestamp_ns=msg.log_time, exc=exc,
                              sequence=msg.sequence)
                continue
            if context.best_effort and video.format.lower() not in decodable_formats():
                context.event(CorruptEvent.VIDEO_AU_CODEC_DROPPED, topic=canon,
                              timestamp_ns=msg.log_time, sequence=msg.sequence,
                              detail=f"unknown video codec {video.format!r}")
                continue
            key = is_keyframe(video.format, video.data)
            if key is None:
                # A property of the codec, so in practice this fires on the
                # first AU, before any frame has reached the consumer.
                raise ValueError(
                    f"cannot locate keyframes in {video.format!r} on {canon} — "
                    f"only {', '.join(KEYFRAME_FORMATS)} are parsed. Use "
                    f"Session.stream(), which decodes every frame and so needs "
                    f"no keyframe knowledge."
                )
            yield msg.log_time, key

    def require_chunk_indexes(self) -> None:
        """Refuse non-seekable input before topic-filtered message reads.

        Checks cached summaries without reading messages. A summary alone does
        not prevent the MCAP reader's linear fallback during calibration lookup.
        Open with ``require_index=True`` to also prevent construction-time scans.
        """
        if self._corrupt:
            raise RecordingReadError("session", "sparse reads cannot skip corrupt shards")
        for path, idx in zip(self._files, self._index, strict=True):
            if not idx.chunk_indexed:
                raise ValueError(f"{path}: sparse reads require MCAP chunk indexes")

    def keyframe_records(
        self,
        topics: Sequence[str],
        *,
        start_ns: Ns,
        end_ns: Ns,
    ) -> Iterator[Record]:
        """Compressed keyframes in an indexed window, ordered on the wire clock.

        No image decode or exposure lookup. Use ``sync`` on these records to
        select a stereo pair before decoding it. Only overlapping MCAP chunks
        are read; decompression still operates on whole MCAP chunks. Missing
        chunk indexes are refused rather than falling back to a linear scan.
        Open with ``require_index=True`` to also refuse scans at construction.
        Identical seam duplicates are removed; conflicting duplicates raise.
        """
        if isinstance(topics, str) or not topics or len(set(topics)) != len(topics):
            raise ValueError("keyframe_records: need distinct video topics")
        if start_ns >= end_ns:
            raise ValueError("keyframe_records: require start_ns < end_ns")
        self.require_chunk_indexes()
        for topic in topics:
            self._require_video_topic(topic)
        sources = []
        for path, idx in zip(self._files, self._index, strict=True):
            if not _spans_window(idx, start_ns, end_ns):
                continue
            names = {p: t for t in topics
                     if (p := self._video_topic_in(idx, t)) is not None}
            if not names:
                continue
            sources.append(self._keyframe_records_file(
                path, names, start_ns, end_ns))
        return self._merge_keyframe_records(sources)

    @property
    def sparse_read_stats(self) -> dict[str, int]:
        """Logical bytes read by sparse queries, excluding metadata preflight.

        Includes MCAP headers/summaries and compressed chunks, including repeat
        reads. This is independent of OS filesystem-cache hits.
        """
        return dict(getattr(self, "_sparse_stats", {}))

    def _keyframe_records_file(self, path, names, start_ns, end_ns):
        stats = getattr(self, "_sparse_stats", None)
        if stats is None:
            stats = self._sparse_stats = {"bytes_read": 0, "files_read": 0,
                                         "keyframes": 0}
        stats["files_read"] += 1
        with open(path, "rb") as file:
            reader = make_reader(_CountedRead(file, stats))
            video = message_class(VIDEO_SCHEMA)()
            for index, (_schema, ch, msg) in enumerate(reader.iter_messages(
                topics=list(names), start_time=start_ns, end_time=end_ns
            )):
                if index % 256 == 0:
                    video = message_class(VIDEO_SCHEMA)()
                video.ParseFromString(msg.data)
                key = is_keyframe(video.format, video.data)
                if key is None:
                    raise ValueError(
                        f"cannot locate keyframes in {video.format!r} on "
                        f"{names[ch.topic]} — unsupported sparse video codec")
                if key:
                    stats["keyframes"] += 1
                    yield Record(names[ch.topic], msg.log_time, VIDEO_SCHEMA,
                                 None, msg.data)

    @staticmethod
    def _merge_keyframe_records(sources):
        previous = {}
        try:
            for record in heapq.merge(*sources, key=lambda row: row.t_ns):
                last = previous.get(record.topic)
                if last is not None and last.t_ns == record.t_ns:
                    if last.data != record.data:
                        raise ValueError(
                            f"{record.topic}: conflicting keyframes at {record.t_ns}")
                    continue
                previous[record.topic] = record
                yield record
        finally:
            for source in sources:
                source.close()

    def keyframe_stream(
        self,
        topic: str,
        *,
        every_n: int = 1,
        start_ns: Ns | None = None,
        end_ns: Ns | None = None,
        gray: bool = False,
        gpu: bool = False,
        attach_exposure: bool = True,
    ) -> Iterator[Frame]:
        """Every n-th keyframe of ONE video topic, decoding nothing else.

        The sparse-sampling path — a VLM that embeds a frame per second wants ~3%
        of the pictures, and `stream()` cannot give it them cheaply because H.265
        here is all-P: a delta frame is only reachable by reconstructing every
        frame back to its keyframe. A *keyframe* is not, so this skips the other
        29 AUs before the decoder sees them. Measured 6.1x on a real ego chunk,
        with the emitted images byte-identical to the full-decode ones.

        Not a mode of `stream()`. `stream()` is the general merged-timeline source
        — many topics, IMU interleaved, reorder buffer, `Element` union — and none
        of that applies here: one topic, one decoder, frames only. Splitting it out
        is the same call `_iter_file_raw` makes, for the same reason: what this
        does not do is the point.

        `every_n` counts **keyframes**, which is a frame-count rule and so gives up
        the property `stream()` guards for alignment: a lost keyframe re-phases the
        remainder. That is real and is why the general path buckets on `t_ns`
        instead; it is accepted here because the one case this exists for is
        `every_n = 1` (a ~1 s GOP under a ~1 Hz target), where there is no phase to
        lose. Ask :meth:`keyframe_cadence` for the divisor rather than assuming a
        GOP length.

        `gray` / `gpu` select the same decoders `stream()` uses, and every frame
        carries the same `t_ns`, `frame_id` and `exposure` it would there. With
        ``attach_exposure=False``, no frame_info track is read or parsed. The
        window is applied to the AU before the count, so `start_ns` anchors the
        phase at the window rather than slicing a stream-wide one; the keyframe
        count itself runs across the session's chunks, so a chunk boundary does not
        restart it.

        No reorder buffer: one topic read forward through chunks ordered by first
        message. A chunk seam that hands time back (`_seam_slack`) can therefore
        show up as a non-monotone `t_ns` here rather than being smoothed — visible
        in the stamps, which is the honest failure for a consumer that cares.

        ``on_event`` runs synchronously on the consuming thread: start, frame
        yields, then complete or (for a data failure) abort, before the next start.
        Best-effort abort restores the sampling phase. Already yielded frames
        cannot be retracted; transactional consumers must stage them until complete.
        Closing early is not corruption and may leave the last start unterminated.
        """
        if every_n < 1:
            raise ValueError(f"keyframe_stream: every_n must be >= 1, got {every_n}")
        self._require_video_topic(topic)
        # A plain function returning the generator, so these checks and the decoder
        # binding fire at the call site rather than on the first `next()` — a
        # mistyped topic is the likely error and should not surface an hour in.
        return self._keyframe_frames(
            topic, every_n=every_n, start_ns=start_ns, end_ns=end_ns,
            make_decoders=self._decoder_binder(gray, gpu, "keyframe_stream",
                                               attach_exposure=attach_exposure),
        )

    def _keyframe_frames(
        self, topic: str, *, every_n: int, start_ns: Ns | None, end_ns: Ns | None,
        make_decoders, progress: _KeyframeProgress | None = None,
        recovery: ReadRecovery | None = None,
    ) -> Iterator[Frame]:
        own_progress = progress is None
        if progress is None:
            progress = _KeyframeProgress()
        # ONE counter for the whole call: a per-file one would restart the phase at
        # every chunk boundary, a re-phase the caller never asked for.
        attempted = completed = False
        for path, prefixed in self._video_files(
            topic, start_ns=start_ns, end_ns=end_ns
        ):
            # A fresh parse buffer AND decoder pair per shard, as `_iter_file` binds
            # its adapter buffer per file. The buffer must be shard-scoped, not
            # call-scoped: one reused across the whole recording never frees its
            # protobuf (upb) arena — each `ParseFromString` retains another AU's
            # worth of bytes — so RSS climbs unbounded and a long multi-shard read
            # OOMs. Fresh per shard bounds it to one shard, released at the seam.
            # `flush()` still matters: NVDEC holds frames in flight per chunk.
            attempted = True
            video = message_class(VIDEO_SCHEMA)()
            context = recovery or self._shard_recovery(path)
            snapshot = progress.seen, progress.aus
            last_good = None
            context.notify(ShardBoundary(context.source, "start"))
            try:
                emit, flush = make_decoders(video, recovery=context)
                for _t_ns, key in self._iter_video_aus(
                    path, prefixed, topic, video, start_ns=start_ns, end_ns=end_ns,
                    recovery=context,
                ):
                    progress.aus += 1
                    if not key:
                        continue
                    take = progress.seen % every_n == 0
                    progress.seen += 1
                    if take:
                        for _t, _arrival, el in emit(topic, _t_ns):
                            if isinstance(el, PendingFrame):
                                el = el.resolve()
                                if el is None:
                                    continue
                            last_good = el.t_ns
                            yield el
                for _t, _arrival, el in flush():
                    if isinstance(el, PendingFrame):
                        el = el.resolve()
                        if el is None:
                            continue
                    last_good = el.t_ns
                    yield el
            except DATA_ERRORS as exc:
                if not self._best_effort or not context.is_data_error(exc):
                    raise
                progress.seen, progress.aus = snapshot
                context.notify(ShardBoundary(context.source, "abort"))
                self._skip_shard(path, exc, last_good_ns=last_good)
                continue
            context.notify(ShardBoundary(context.source, "complete"))
            completed = True
        if self._best_effort and attempted and not completed:
            raise RecordingReadError("session", "no readable matching MCAP shards")
        if own_progress:
            # Access units, but not one of them classified as a keyframe. Yielding
            # nothing would be indistinguishable from an empty recording, and this
            # is the one failure `is_keyframe`'s quiet `False` could otherwise hide
            # (a bitstream whose slices sit past the prefix bound, say).
            # An on-demand caller owns the whole traversal and checks once after
            # all parts, not after a keyframe-free but otherwise valid part.
            progress.require_keyframes(topic)

    def _video_topic_in(self, idx: _FileIndex, canon: str) -> str | None:
        """This file's PREFIXED name for the canonical video topic, if it has it."""
        for topic, schema, _n in idx.topics():
            if schema != VIDEO_SCHEMA:
                continue
            if strip_device_topic_prefix(topic, self._device) == canon:
                return topic
        return None

    def _topics_of_schema(self, schema: str) -> list[str]:
        """Canonical topics carrying `schema`, sorted. Index-only, no file read."""
        return sorted(t.topic for t in self.topics() if t.schema_name == schema)

    def _require_video_topic(self, topic: str) -> None:
        """Fail before any read if `topic` is not a video stream in this session.

        Named topics are how every other read opts in, so a typo is the likely
        error, and its silent form — an empty iterator — is indistinguishable from
        a recording whose camera never produced anything.
        """
        present = self._topics_of_schema(VIDEO_SCHEMA)
        if topic in present:
            return
        raise ValueError(
            f"{topic!r} is not a {VIDEO_SCHEMA} topic in this session "
            f"(device={self._device}); video topics present: "
            f"{', '.join(present) or 'none'}"
        )

    def _exposure_cams(self) -> frozenset[str]:
        """Canonical topics that HAVE a `frame_info` sibling, straight off the index.

        The cheap half of the question `_exposure_at` asks. Answering "is there any
        exposure for this topic at all" from the summary means a topic that has
        none — every derived topic, and every camera on a recording with the stream
        off — never triggers `_exposure_tracks`' second pass over the bytes.
        """
        if self._exposure_cams_set is None:
            cams: set[str] = set()
            retired: set[str] = set()
            for idx in self._index:
                current = _frame_info_is_current(idx)
                for t in _frame_info_topics(idx):
                    cam = strip_device_topic_prefix(t, self._device)[: -len(FRAME_INFO_SUFFIX)]
                    (cams if current else retired).add(cam)
            for cam in sorted(retired):
                _log.warning(
                    "%s%s: retired CameraFrameInfo format (no exposure_us) — no "
                    "exposure from those files", cam, FRAME_INFO_SUFFIX)
            self._exposure_cams_set = frozenset(cams)
        return self._exposure_cams_set

    def _exposure_at(self, canon: str, t_ns: Ns) -> FrameExposure | None:
        """This camera's exposure for a frame, or None when the stream is off.

        Keyed on the FRAME's own stamp, never on the access unit being fed: the
        NVDEC decoder is deep-pipelined, so those are different frames.

        The index check comes first so a topic with no `frame_info` — a stills
        sidecar, say — costs nothing rather than triggering the materialising pass
        (`_exposure_tracks`: ~484 MB of reads) only to answer `None`.
        """
        if canon not in self._exposure_cams():
            return None
        track = self._exposure_tracks().get(canon)
        return track.at(t_ns) if track else None

    def _decoder_binder(self, gray: bool, gpu: bool, what: str, *, attach_exposure=True,
                        pool: DecodePool | None = None, recovery: ReadRecovery | None = None):
        """Resolve the decode backend ONCE -> a ``video`` proto -> ``(emit, flush)``.

        Both read paths bind a per-chunk decoder pair from the same two flags, and
        `gray` is meaningless on the GPU side — so the refusal and the pixel-format
        choice live here rather than being restated, with drifting wording, wherever
        a pair is built. ``what`` only names the caller in that refusal.
        """
        if gpu and gray:
            raise ValueError(f"{what}(gpu=True) decodes RGB only; gray is CPU-path")
        def bind(proto, *, state=None, recovery=recovery):
            if gpu:
                kwargs = {"recovery": recovery} if recovery and recovery.best_effort else {}
                return self._gpu_video_decoders(
                    proto, attach_exposure=attach_exposure, state=state, **kwargs)
            pixel_format = "gray" if gray else "rgb24"
            return cpu_video_decoders(
                proto, pixel_format, self._exposure_at if attach_exposure else None,
                state=state, pool=pool, recovery=recovery)

        return bind

    def _gpu_video_decoders(self, video, *, attach_exposure=True, state=None,
                            recovery: ReadRecovery | None = None):
        """Per-camera NVDEC decoders: device RGB frames self-timestamped by PTS."""
        from ._decode import VideoBitstreamError, VideoCodecError
        from ._gpu_decode import NvDecoder

        state = {} if state is None else state
        decoders = state.setdefault("decoders", {})
        frame_ids = state.setdefault("frame_ids", {})
        formats = state.setdefault("formats", {})
        waiting = state.setdefault("corrupt_waiting", set())
        last_good = state.setdefault("last_good", {})
        sources = state.setdefault("message_sources", {})
        unknown_sources = state.setdefault("unknown_message_sources", set())

        def remember_source(canon, t):
            if recovery is None or canon in unknown_sources:
                return
            pending = sources.setdefault(canon, deque(maxlen=64))
            # PTS identifies a pending packet only while unique and retained.
            if len(pending) == pending.maxlen or any(stamp == t for stamp, _, _ in pending):
                pending.clear()
                unknown_sources.add(canon)
                return
            pending.append((t, recovery.message_sequence, recovery))

        def take_source(canon, pts):
            for i, (stamp, sequence, context) in enumerate(sources.get(canon, ())):
                if stamp == pts:
                    del sources[canon][i]
                    return sequence, context
            return None, recovery

        def recovered(canon, pts):
            sequence, context = take_source(canon, pts)
            if canon in waiting:
                waiting.remove(canon)
                context.event(CorruptEvent.VIDEO_AU_DECODE_RECOVERED,
                              topic=canon, timestamp_ns=pts, sequence=sequence)

        def dropped(canon, t, exc, code):
            decoders.pop(canon, None)
            formats.pop(canon, None)
            sources.pop(canon, None)
            unknown_sources.discard(canon)
            waiting.add(canon)
            recovery.event(code, topic=canon, timestamp_ns=t, exc=exc,
                           last_good_ns=last_good.get(canon),
                           sequence=recovery.message_sequence)
            if code != CorruptEvent.VIDEO_AU_DECODE_RESET:
                recovery.event(CorruptEvent.VIDEO_AU_DECODE_RESET, topic=canon,
                               timestamp_ns=t, last_good_ns=last_good.get(canon),
                               sequence=recovery.message_sequence)

        def drop(canon, t, exc):
            dropped(canon, t, exc, CorruptEvent.VIDEO_AU_PROTOBUF_DROPPED)
            yield from ()

        def emit(canon: str, t: Ns) -> Iterator[tuple[Ns, Ns, Element]]:
            if canon in waiting:
                key = is_keyframe(video.format, video.data)
                if key is None:
                    if video.format.lower() in decodable_formats():
                        raise VideoCodecError(
                            f"cannot recover {video.format!r} on {canon}: "
                            "no independent-keyframe parser")
                    dropped(canon, t, VideoCodecError(f"unsupported format {video.format!r}"),
                            CorruptEvent.VIDEO_AU_CODEC_DROPPED)
                    return
                if not key:
                    return
            dec = decoders.get(canon)
            if dec is not None and formats.get(canon) != (video.format, video.frame_id):
                yield from flush_topic(canon)
                decoders.pop(canon)
                formats.pop(canon)
                dec = None
            if dec is None:
                if (video.format.lower() in KEYFRAME_FORMATS and
                        not is_keyframe(video.format, video.data)):
                    return
                try:
                    dec = NvDecoder(video.format)
                except VideoCodecError as exc:
                    if not recovery or not recovery.best_effort:
                        raise
                    dropped(canon, t, exc, CorruptEvent.VIDEO_AU_CODEC_DROPPED)
                    return
                formats[canon] = (video.format, video.frame_id)
                decoders[canon] = dec
                sources.pop(canon, None)
                unknown_sources.discard(canon)
            frame_ids[canon] = video.frame_id
            # The decoder is deep-pipelined, so the frame coming out is an
            # EARLIER one than the AU going in: `pts` is its own stamp, `t` the
            # current AU's arrival.
            remember_source(canon, t)
            try:
                frames = dec.decode(video.data, t)
            except VideoBitstreamError as exc:
                if not recovery or not recovery.best_effort:
                    raise
                dropped(canon, t, exc, CorruptEvent.VIDEO_AU_DECODE_RESET)
                return
            for pts, img, ev in frames:
                recovered(canon, pts)
                last_good[canon] = pts
                exposure = self._exposure_at(canon, pts) if attach_exposure else None
                yield pts, t, Frame(canon, pts, img, frame_ids[canon],
                                    event=ev, exposure=exposure)

        def flush_topic(canon):
            dec = decoders.get(canon)
            if dec is None:
                return
            for pts, img, ev in dec.flush():
                recovered(canon, pts)
                last_good[canon] = pts
                exposure = self._exposure_at(canon, pts) if attach_exposure else None
                yield pts, pts, Frame(canon, pts, img, frame_ids[canon],
                                      event=ev, exposure=exposure)

        def flush():
            for canon in decoders:
                yield from flush_topic(canon)

        state["flush_topic"] = flush_topic
        if recovery is not None and recovery.best_effort:
            emit.drop = drop

        return emit, flush


# --------------------------------------------------------------------------- #
# module helpers
# --------------------------------------------------------------------------- #
def _is_calibration_topic(topic: str, schema: str) -> bool:
    return schema in _CALIB_SCHEMAS and topic.endswith(_CALIB_SUFFIXES)


def _logical_shard_keys(groups: Sequence[Sequence[Path]]) -> dict[Path, str]:
    """Keep event identities independent of local materialization directories."""
    counts = Counter(path.name for group in groups for path in group)
    return {
        path: (path.name if counts[path.name] == 1
               else f"stream-{stream}/part-{part}/{path.name}")
        for stream, group in enumerate(groups) for part, path in enumerate(group)
    }


def _expand_sources(sources: Sequence[Path | str]) -> list[Path]:
    files: list[Path] = []
    for s in sources:
        p = Path(s)
        if p.is_dir():
            files.extend(sorted(p.glob("*.mcap")))
        elif p.suffix == ".mcap" and p.is_file():
            files.append(p)
    return files


def _in_window(t: Ns, start_ns: Ns | None, end_ns: Ns | None) -> bool:
    """Half-open ``[start_ns, end_ns)``; either bound may be absent."""
    return (start_ns is None or t >= start_ns) and (end_ns is None or t < end_ns)


def _spans_window(idx: _FileIndex, start_ns: Ns | None, end_ns: Ns | None) -> bool:
    """Could this file hold a message in ``[start_ns, end_ns)``?

    Conservative: a file whose summary left the bounds unknown (`_FileIndex._scan`
    on a file with no summary section) is always read.
    """
    if idx.start_ns is None or idx.end_ns is None:
        return True
    return ((end_ns is None or idx.start_ns < end_ns)
            and (start_ns is None or idx.end_ns >= start_ns))


def _cam_key(intrinsics_topic: str) -> str:
    """`/ego/camera/0/intrinsics` -> `/ego/camera/0` (the camera topic)."""
    return _strip_suffix(intrinsics_topic, "/intrinsics")


def _validate_calib_record(schema_name: str, topic: str, m) -> None:
    """Validate known numeric corruption before committing a shard's calibration."""
    if schema_name == CAM_CALIB_SCHEMA:
        for field, sizes in (("K", (9,)), ("R", (0, 9)), ("P", (0, 12))):
            if len(getattr(m, field)) not in sizes:
                raise RecordingCorruption(f"{topic}: invalid {field} matrix length")
        for field in ("K", "D", "R", "P"):
            if not np.all(np.isfinite(getattr(m, field))):
                raise RecordingCorruption(f"{topic}: nonfinite {field} calibration values")
    elif schema_name == FRAME_TF_SCHEMA:
        if not m.ListFields():
            if topic.endswith("/camera/0" + _EXTRINSICS_SUFFIX):
                return
            raise RecordingCorruption(f"{topic}: empty non-reference FrameTransform")
        q, t = m.rotation, m.translation
        quat = np.array([q.x, q.y, q.z, q.w])
        if not np.all(np.isfinite(quat)):
            raise RecordingCorruption(f"{topic}: nonfinite calibration quaternion")
        with np.errstate(over="ignore", under="ignore"):
            norm = np.linalg.norm(quat)
        if not np.isfinite(norm) or norm == 0:
            raise RecordingCorruption(f"{topic}: invalid calibration quaternion norm")
        if not np.all(np.isfinite([t.x, t.y, t.z])):
            raise RecordingCorruption(f"{topic}: nonfinite calibration translation")
    elif schema_name == IMU_CALIB_SCHEMA:
        values = [m.time_offset_to_cam0_s, m.update_rate_hz,
                  m.accel_noise_density, m.gyro_noise_density]
        if not np.all(np.isfinite(values)) or not np.isfinite(values[0] * 1e9):
            raise RecordingCorruption(f"{topic}: nonfinite IMU calibration values")


def _parse_camera_calib(intrinsics_topic: str, m) -> CameraCalib:
    return CameraCalib(
        topic=_cam_key(intrinsics_topic),
        width=int(m.width),
        height=int(m.height),
        model=m.distortion_model,
        K=np.array(m.K, float).reshape(3, 3),
        D=np.array(m.D, float),
        frame_id=m.frame_id,
        R=np.array(m.R, float).reshape(3, 3) if len(m.R) == 9 else None,
        P=np.array(m.P, float).reshape(3, 4) if len(m.P) == 12 else None,
    )


def _parse_frame_transform(m) -> tuple[str, np.ndarray, np.ndarray]:
    from scipy.spatial.transform import Rotation

    t = m.translation
    q = m.rotation
    R = Rotation.from_quat([q.x, q.y, q.z, q.w]).as_matrix()
    T = np.array([t.x, t.y, t.z], float)
    return m.child_frame_id, R, T


def _pick_tf(tfs: dict[str, tuple], seg: str, suffix: str, *,
             child: str = "") -> tuple[np.ndarray, np.ndarray] | None:
    """The one calibration transform whose topic sits under ``seg`` and ends with
    ``suffix``, as raw ``(R, T)``.

    No fallback to an arbitrary transform: on a recording lacking the wanted
    topic the first `/tf` is a runtime `world -> imu0` pose, and using that
    fails silently rather than loudly. ``child`` pins the frame the artifact must
    name; a default-constructed FrameTransform (empty child) or a mis-topiced
    pose is refused rather than read as the wanted one.
    """
    for topic, (tf_child, R, T) in tfs.items():
        if seg in topic and topic.endswith(suffix) and (not child or tf_child == child):
            return R, T
    return None


def _pick_stereo(tfs: dict[str, tuple]) -> tuple[np.ndarray, np.ndarray] | None:
    """The stereo extrinsic: the pose of cam1 in cam0, off cam1's extrinsics topic."""
    return _pick_tf(tfs, "/camera/", _EXTRINSICS_SUFFIX)


def _pick_cam_imu(tfs: dict[str, tuple]) -> np.ndarray | None:
    """``T_cam_imu``: the cam0 <- imu0 4x4, off the IMU's extrinsics topic.

    The device publishes kalibr's ``T_cam_imu`` **verbatim** as a FrameTransform
    with ``parent="cam0", child="imu0"`` (visio-setup `calib/push.py:154`), and
    foxglove's convention (child-frame point -> parent frame) agrees, so this is
    used directly with **no inversion**.
    """
    hit = _pick_tf(tfs, "/imu/", _EXTRINSICS_SUFFIX)
    return make_T(*hit) if hit else None


def _pick_cam_tcp(tfs: dict[str, tuple]) -> np.ndarray | None:
    """``T_cam_tcp``: the cam0 <- tcp 4x4, off the ANCHOR camera's TCP topic.

    A gripper limb publishes the pose of its tool-centre-point frame IN cam0 on
    ``/<dev>/camera/0/tcp_extrinsics`` (``parent="cam0", child="tcp"``), the same
    direction as ``camera/<i>/extrinsics``, so this too is used with **no
    inversion**. The contract pins index 0 and the child frame, so the topic is
    matched down to ``/camera/0/`` and the child down to ``tcp``. Its suffix
    is deliberately NOT a match for `_pick_stereo`'s ``endswith("/extrinsics")``:
    a TCP pose is not a camera's, and a limb with one camera has no stereo pair
    to be mistaken for.
    """
    hit = _pick_tf(tfs, "/camera/", "/camera/0" + _TCP_EXTRINSICS_SUFFIX,
                   child="tcp")
    return make_T(*hit) if hit else None


def _parse_imu_calib(m) -> tuple[int | None, float | None, float | None, float | None]:
    off = m.time_offset_to_cam0_s
    dt_ns = int(round(off * 1e9)) if off else None
    rate = float(m.update_rate_hz) or None
    accel_nd = float(m.accel_noise_density) or None
    gyro_nd = float(m.gyro_noise_density) or None
    return dt_ns, rate, accel_nd, gyro_nd


@dataclass(frozen=True, slots=True)
class _ExposureEntry:
    """One ``CameraFrameInfo``, in reader units, before it is bound to a frame stamp."""

    exposure_ns: Ns
    mid_offset_ns: Ns
    gain: float
    line_delay_ns: int
    readout_direction: ReadoutDirection


class _ExposureTrack:
    """One camera's exposure timeline, with gap interpolation.

    Built from the recording's ``frame_info`` entries, which join their video frame
    by exact timestamp equality (the stamp is unique per stream, so the join is
    unambiguous). Entries can still be *missing* — the producer drops any it cannot
    attribute to a captured frame — so ``at()`` never returns nothing for a frame
    inside the track: it interpolates and flags the result.

    Why interpolate rather than expose the gap: a consumer applying the exposure
    midpoint would otherwise have that one frame snap back to its capture stamp, a
    step of up to ``T_exp / 2``, which is precisely the jitter the midpoint exists
    to remove. AE moves slowly, so a bracketed estimate is wrong by a tiny fraction
    of that.

    The midpoint is stored as an OFFSET and bound to the stamp asked about, so an
    interpolated or held entry still lands relative to its own frame.
    """

    def __init__(self, ts: list[Ns], entries: list[_ExposureEntry]) -> None:
        self._ts = ts
        self._entries = entries

    def __len__(self) -> int:
        return len(self._ts)

    def at(self, t_ns: Ns) -> FrameExposure:
        i = bisect.bisect_left(self._ts, t_ns)
        if i < len(self._ts) and self._ts[i] == t_ns:
            return _bind(self._entries[i], t_ns, interpolated=False)  # exact — common
        # Outside the track on either end: hold the nearest. Linear extrapolation
        # of an AE curve past its last sample is a guess with no bound.
        if i == 0:
            return _bind(self._entries[0], t_ns, interpolated=True)
        if i == len(self._ts):
            return _bind(self._entries[-1], t_ns, interpolated=True)
        lo_t, hi_t = self._ts[i - 1], self._ts[i]
        w = (t_ns - lo_t) / (hi_t - lo_t)
        return _bind(_lerp_entry(self._entries[i - 1], self._entries[i], w), t_ns,
                     interpolated=True)


def _bind(e: _ExposureEntry, t_ns: Ns, *, interpolated: bool) -> FrameExposure:
    return FrameExposure(
        exposure_ns=e.exposure_ns,
        mid_ns=t_ns + e.mid_offset_ns,
        gain=e.gain,
        line_delay_ns=e.line_delay_ns,
        readout_direction=e.readout_direction,
        interpolated=interpolated,
    )


def _lerp_entry(lo: _ExposureEntry, hi: _ExposureEntry, w: float) -> _ExposureEntry:
    """Blend the AE-driven quantities; carry readout geometry from the nearer side.

    Exposure, gain and the midpoint offset move with AE, so they are interpolated.
    Line delay and readout direction are fixed by the sensor mode and mount, so a
    blended value would be meaningless rather than merely approximate.
    """
    near = hi if w >= 0.5 else lo

    def mix(a: float, b: float) -> float:
        return a + (b - a) * w

    return replace(
        near,
        exposure_ns=round(mix(lo.exposure_ns, hi.exposure_ns)),
        mid_offset_ns=round(mix(lo.mid_offset_ns, hi.mid_offset_ns)),
        gain=mix(lo.gain, hi.gain),
    )


def _frame_info_topics(idx) -> list[str]:
    """A file's ``frame_info`` topics, off its index."""
    return [t for (t, s, _n) in idx.topics()
            if s == FRAME_INFO_SCHEMA and t.endswith(FRAME_INFO_SUFFIX)]


def _frame_info_is_current(idx) -> bool:
    """Does this file carry ``frame_info`` in the current layout? False when absent."""
    rec = idx.schema_rec.get(FRAME_INFO_SCHEMA)
    return rec is not None and _is_current_frame_info_schema(bytes(rec.data))


@cache
def _is_current_frame_info_schema(schema_data: bytes) -> bool:
    """Does a channel's embedded descriptor carry the current CameraFrameInfo?

    Recordings made before the producer computed exposure timing share the schema
    NAME but carry raw fields under numbers this reader no longer defines; parsed
    with the current class they would read as all-zero exposure. The descriptor
    each MCAP embeds is authoritative for what that file's producer wrote.
    """
    fds = FileDescriptorSet.FromString(schema_data)
    for f in fds.file:
        if f.package != "visio_schema.v1.sensor":
            continue
        for m in f.message_type:
            if m.name == "CameraFrameInfo":
                return any(fld.name == "exposure_us" for fld in m.field)
    return False


def _reject_duplicate_stamps(cam: str, ts: list[Ns]) -> None:
    """A repeated frame_info timestamp is a wire-contract violation — say so.

    Schema 0.7.0 makes ``timestamp`` unique per stream *by construction* (the
    producer drops any entry it cannot bind rather than substituting a stamp), so
    a duplicate means two entries claim one frame and there is no way to know
    which is that frame's. Silently taking the first is exactly the failure the
    0.7.0 change removed — pre-0.7.0 recordings carried it on 4-7% of frames — so
    it fails loudly instead. Same policy as ``_pick_stereo``: refuse rather than
    pick arbitrarily.
    """
    dup = next((a for a, b in zip(ts, ts[1:], strict=False) if a == b), None)
    if dup is not None:
        raise ValueError(
            f"{cam}{FRAME_INFO_SUFFIX}: duplicate timestamp {dup} — two exposure "
            "entries claim one frame, so neither can be trusted."
        )


def _strip_suffix(topic: str, suffix: str) -> str:
    """A sibling topic (`.../frame_info`, `.../intrinsics`) -> its parent."""
    return topic[: -len(suffix)] if topic.endswith(suffix) else topic


def _parse_frame_info(cam: str, t_ns: Ns, m) -> _ExposureEntry:
    """One current-format ``CameraFrameInfo`` -> :class:`_ExposureEntry`.

    A zero exposure is physically impossible and a line delay without a readout
    direction cannot be placed; the contract forbids both, so they are producer
    bugs — refused here rather than surfacing only when a row midpoint is asked for.
    """
    if m.exposure_us == 0:
        raise ValueError(
            f"{cam}{FRAME_INFO_SUFFIX}: entry at {t_ns} has exposure_us == 0, which "
            "the CameraFrameInfo contract forbids"
        )
    try:
        direction = ReadoutDirection(int(m.readout_direction))
    except ValueError:
        raise ValueError(
            f"{cam}{FRAME_INFO_SUFFIX}: entry at {t_ns} has readout_direction "
            f"{int(m.readout_direction)}, which this reader does not know — "
            "update visio-schema"
        ) from None
    if m.line_delay_ns and direction == ReadoutDirection.UNSPECIFIED:
        raise ValueError(
            f"{cam}{FRAME_INFO_SUFFIX}: entry at {t_ns} has line_delay_ns "
            f"{int(m.line_delay_ns)} with no readout direction, which the "
            "CameraFrameInfo contract forbids"
        )
    return _ExposureEntry(
        exposure_ns=int(m.exposure_us) * 1000,
        mid_offset_ns=int(m.exposure_mid_offset_us) * 1000,
        gain=float(m.gain),
        line_delay_ns=int(m.line_delay_ns),
        readout_direction=direction,
    )
