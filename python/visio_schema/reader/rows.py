"""rows -> elements: the row-decoding pipeline, off any row source.

A **row** is a ``(Message, Channel)`` pair — the shape `read_mcap` and `read_serial`
both yield (``reader/__init__``'s table), and the shape a Visio bus sink pops. This
module turns rows into `Element`s, so a live loop and a replay of that loop's own
recording run through **one** implementation and can be compared group for group::

    elements(read_mcap(path))            # replay
    elements(bus_rows(bus, sink))        # live

`Session` does not go through here. It reads mcap chunks with a topic filter and
merges several files by arrival before reordering, which is a different shape; what
the two genuinely share — the adapter table, the message-class resolution, the CPU
decoder binder and `_reorder` — lives in this module and `Session` imports it.

**Arrival is the message stamp, not the caller's wall clock.** `_reorder` watermarks
on the *arrival* half of an adapter's triple, and the adapters already put the
message's own stamp there (an `ImuRaw` bundle expands to samples up to ~1 s past it,
which is exactly the case arrival exists to survive). So there is no clock to inject:
``reorder_ns`` alone decides how much out-of-order lateness is tolerated before an
element is released. On a bus that makes it the bounded-lateness watermark the job
needs — cross-topic rows arrive out of order by construction, and ``reorder_ns`` must
exceed the *spread* in delivery latency across topics, not the latency itself.
"""

from __future__ import annotations

import heapq
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import TYPE_CHECKING

from visio_schema import message_class

from ._decode import (
    KEYFRAME_FORMATS,
    HevcDecoder,
    VideoCodecError,
    decodable_formats,
    is_keyframe,
)
from .adapters import AdapterContext, AdapterFactory, ElementAdapter, build_adapter
from .domain import Element, Frame, FrameExposure, Ns

if TYPE_CHECKING:  # import-only: keeps this module's runtime graph thin
    from visio_schema.routing import Channel
    from visio_schema.wire.message import Message

    from .errors import ReadRecovery

__all__ = ["cpu_video_decoders", "elements", "resolve_message_class"]


def elements(
    rows: Iterable[tuple[Message, Channel]],
    *,
    reorder_ns: Ns = 0,
    gray: bool = False,
    adapters: Mapping[str, AdapterFactory] | None = None,
    parallel_decode: bool = False,
) -> Iterator[Element]:
    """Decode ``(Message, Channel)`` rows into `Element`s in ``t_ns`` order.

    ``reorder_ns`` is the lateness budget: an element is released once the arrival
    watermark has passed its ``t_ns`` by this much. ``0`` releases immediately and is
    right only for a single-topic stream or one already in order.

    ``gray=True`` decodes mono8 (VIO). There is deliberately no ``gpu``: a row source
    is a live/bus source, and the widened reorder window that makes NVDEC's pipeline
    delay safe for a file (`session._NVDEC_LAG_NS`) is half a second of added latency
    a live consumer should not pay silently.

    ``adapters`` overrides the global table per schema name, exactly as
    `build_adapter` documents.

    Topics pass through **verbatim** — this layer does not guess at a device prefix.
    Strip one with `strip_device_topic_prefix` in the row source if you need to.

    ``parallel_decode=True`` decodes each camera topic on its own `DecodePool`
    worker, exactly as `Session.stream(parallel_decode=True)`: the same elements in
    the same order, no longer bound by one core. It pulls a few frames per topic
    ahead of the consumer, which on a live source is that much added latency.
    """
    pool = DecodePool() if parallel_decode else None
    binder = _binder(gray, pool)
    built: dict[str, ElementAdapter] = {}

    def _adapter(channel: Channel) -> ElementAdapter:
        # Lazily, on first sight of a schema: a live stream has no index to
        # enumerate schemas from, so there is nothing to build eagerly against.
        name = channel.schema_name
        got = built.get(name)
        if got is None:
            ctx = AdapterContext(
                make_decoders=binder,
                message_class_for=lambda n: resolve_message_class(
                    n, encoding=channel.schema_encoding,
                    descriptor_set=channel.schema, where=channel.topic,
                ),
            )
            got = built[name] = build_adapter(name, ctx, overrides=adapters)
        return got

    def _triples() -> Iterator[tuple[Ns, Ns, Element]]:
        for msg, channel in rows:
            yield from _adapter(channel).emit(
                msg.payload, channel.topic, msg.timestamp.ToNanoseconds()
            )
        for adapter in built.values():
            yield from adapter.flush()

    ordered = _reorder(_triples(), reorder_ns)
    if pool is None:
        yield from ordered
        return
    try:
        yield from pool.resolve(ordered)
    finally:
        pool.close()


def resolve_message_class(
    schema_name: str, *, encoding: str, descriptor_set: bytes, where: str = ""
) -> type:
    """The generated class for ``schema_name``, else one from ``descriptor_set``.

    Generated first, always: a class built from an embedded `FileDescriptorSet` has
    identical field access but is a different type object per call site, and pinning
    the shipped one keeps a topic's elements comparable across sources. The fallback
    is what makes a self-describing schema actually pay off — a derived stream
    carrying a type this process never imported still reads.

    The descriptor bytes are passed rather than the record holding them because the
    two callers name those fields differently: an mcap ``Schema`` record spells them
    ``encoding``/``data``, a routing `Channel` spells them
    ``schema_encoding``/``schema``. ``where`` only names the source in the refusal.
    """
    try:
        return message_class(schema_name)
    except KeyError:
        pass
    if encoding != "protobuf":
        at = f" on {where!r}" if where else ""
        raise ValueError(
            f"cannot decode schema {schema_name!r}{at}: encoding {encoding!r} is not "
            "protobuf. Only protobuf sidecars are readable."
        )
    return _dynamic_message_class(schema_name, bytes(descriptor_set))


def _dynamic_message_class(name: str, data: bytes) -> type:
    """Build a message class from a schema's OWN embedded `FileDescriptorSet`.

    The pool is PRIVATE and never `descriptor_pool.Default()`. Adding a file whose
    name collides with an already-registered one raises out of the C++ pool and then
    poisons every later decode in the process — a failure that surfaces somewhere
    unrelated rather than at the channel that caused it.
    """
    from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

    fds = descriptor_pb2.FileDescriptorSet.FromString(data)
    pool = descriptor_pool.DescriptorPool()
    return message_factory.GetMessages(list(fds.file), pool=pool)[name]


def _binder(gray: bool, pool: DecodePool | None = None) -> Callable:
    pixel_format = "gray" if gray else "rgb24"
    return lambda proto: cpu_video_decoders(proto, pixel_format, pool=pool)


@dataclass(frozen=True)
class _DecodeNotice:
    code: int
    exc: Exception | None = None
    last_good_ns: Ns | None = None
    sequence: int | None = None


@dataclass(frozen=True, eq=False)
class _DecodeResult:
    image: object = None
    events: tuple[_DecodeNotice, ...] = ()
    error: Exception | None = None

    def notify(self, recovery: ReadRecovery | None, topic: str, t_ns: Ns) -> None:
        for event in self.events:
            recovery.event(event.code, topic=topic, timestamp_ns=t_ns,
                           last_good_ns=event.last_good_ns, exc=event.exc,
                           sequence=event.sequence)


@dataclass(frozen=True, eq=False)
class PendingFrame:
    """A camera frame whose decode is running on a `DecodePool` worker.

    Internal to one `Session.stream` call: it rides through the reorder heap in
    place of the `Frame` it will become, and `DecodePool.resolve` swaps it back
    before anything outside the reader sees it.
    """

    topic: str
    t_ns: Ns
    future: Future | _DecodeResult
    frame_id: str
    exposure: FrameExposure | None
    recovery: ReadRecovery | None = None

    def resolve(self) -> Frame | None:
        result = self.future if isinstance(self.future, _DecodeResult) else self.future.result()
        if isinstance(result, _DecodeResult):
            result.notify(self.recovery, self.topic, self.t_ns)
            if result.error is not None:
                raise result.error
            img = result.image
        else:
            img = result
        if img is None:
            return None
        return Frame(self.topic, self.t_ns, img, self.frame_id, exposure=self.exposure)


class DecodePool:
    """One single-thread executor per camera topic, plus an ordered resolver.

    Per-topic FIFO is load-bearing: a decoder carries GOP state, so one topic's
    access units must be decoded strictly in stream order, while different topics
    are independent and run concurrently (PyAV releases the GIL while decoding).
    Output is the synchronous path's output — same frames, same order, same
    pixels — only the wall clock changes.
    """

    def __init__(self, lookahead_per_topic: int = 3) -> None:
        self._executors: dict[str, ThreadPoolExecutor] = {}
        self._lookahead_per_topic = lookahead_per_topic

    def submit(self, topic: str, fn: Callable, *args) -> Future:
        ex = self._executors.get(topic)
        if ex is None:
            ex = self._executors[topic] = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix=f"decode{topic.replace('/', '-')}")
        return ex.submit(fn, *args)

    def resolve(self, items: Iterable[Element]) -> Iterator[Element]:
        """Yield ``items`` in order, waiting on each `PendingFrame`'s decode.

        Pulls ahead until ``lookahead_per_topic`` frames per known topic are in
        flight, which is what keeps every worker busy; a frame whose decode
        returned nothing (warm-up, corrupt AU) is dropped, as it would have been.
        """
        buf: deque = deque()
        pending = 0
        it = iter(items)
        exhausted = False
        while True:
            depth = self._lookahead_per_topic * max(1, len(self._executors))
            while not exhausted and pending < depth:
                try:
                    el = next(it)
                except StopIteration:
                    exhausted = True
                    break
                buf.append(el)
                pending += isinstance(el, PendingFrame)
            if not buf:
                return
            el = buf.popleft()
            if isinstance(el, PendingFrame):
                pending -= 1
                el = el.resolve()
                if el is None:
                    continue
            yield el

    def close(self) -> None:
        for ex in self._executors.values():
            ex.shutdown(wait=False, cancel_futures=True)
        self._executors.clear()


def cpu_video_decoders(
    video,
    pixel_format: str = "rgb24",
    exposure_at: Callable[[str, Ns], FrameExposure | None] | None = None,
    *, state: dict | None = None, pool: DecodePool | None = None,
    recovery: ReadRecovery | None = None,
) -> tuple[Callable, Callable]:
    """Per-camera PyAV decoders: 1-in-1-out, stamped with the current AU's ``t``.

    One decoder per topic, built on that topic's first access unit, because a
    decoder carries GOP state and two cameras interleaved on one stream would
    otherwise feed each other's reference frames.

    ``exposure_at`` is `Session`'s hook for the ``frame_info`` track; a row source
    has no such side channel and leaves it None, which is the same answer a
    recording without the (opt-in, off by default) stream gives.

    ``pool`` moves the decode itself onto that topic's `DecodePool` worker: the
    element becomes a `PendingFrame` holding the future, and `DecodePool.resolve`
    turns it back into the identical `Frame` (or drops it, exactly where the
    synchronous path would have returned nothing) after the reorder heap. Decoder
    construction and recovery state run on that same per-topic FIFO; event
    callbacks stay on the coordinating thread in `DecodePool.resolve`.
    """
    continuation = state is not None
    state = {} if state is None else state
    decoders = state.setdefault("decoders", {})
    formats = state.setdefault("formats", {})
    # Resolved once, not per frame: it is fixed when the binder is built.
    at = exposure_at or (lambda _topic, _t: None)

    waiting = state.setdefault("waiting", set())
    need_idr = state.setdefault("need_idr", set())
    last_good = state.setdefault("last_good", {})
    best_effort = recovery is not None and recovery.best_effort
    supported_formats = decodable_formats()

    def reset(topic: str) -> None:
        decoders.pop(topic, None)
        formats.pop(topic, None)
        waiting.add(topic)

    def compute(topic: str, t: Ns, fmt: str, frame_id: str, data: bytes,
                proto_error: Exception | None = None,
                sequence: int | None = None) -> _DecodeResult:
        events = []
        if best_effort:
            from visio_schema.v1.corrupt_event_pb2 import CorruptEvent as E

        def dropped(code: int, exc: Exception) -> _DecodeResult:
            reset(topic)
            return _DecodeResult(events=(
                _DecodeNotice(code, exc, last_good.get(topic), sequence),
                _DecodeNotice(E.VIDEO_AU_DECODE_RESET, exc, last_good.get(topic), sequence),
            ))

        if proto_error is not None:
            return dropped(E.VIDEO_AU_PROTOBUF_DROPPED, proto_error)
        # A changed/unknown codec must still be diagnosed, not silently gated.
        if best_effort and fmt.lower() not in supported_formats:
            return dropped(E.VIDEO_AU_CODEC_DROPPED,
                           VideoCodecError(f"unsupported format {fmt!r}"))
        if (topic in waiting or (topic in need_idr
                                 and (best_effort or fmt.lower() in KEYFRAME_FORMATS))):
            keyframe = is_keyframe(fmt, data)
            if best_effort and keyframe is None:
                # Resolve refusals in AU order, just like recovery notices.
                return _DecodeResult(error=VideoCodecError(
                    f"cannot recover format {fmt!r} on {topic!r}: "
                    "keyframe classification is unavailable"))
            if keyframe is not True:
                return _DecodeResult()
        dec = decoders.get(topic)
        if formats.get(topic) != (fmt, frame_id):
            dec = None
        if dec is None:
            decoders.pop(topic, None)
            formats.pop(topic, None)
            # Unknown codecs are data errors; installed-decoder failures are not.
            if (continuation and fmt.lower() in KEYFRAME_FORMATS
                    and not is_keyframe(fmt, data)):
                return _DecodeResult()
            dec = decoders[topic] = HevcDecoder(fmt, pixel_format)
            formats[topic] = (fmt, frame_id)
        img = dec.decode(data)
        if img is None and (topic in waiting or topic in need_idr):
            decoders.pop(topic, None)
            formats.pop(topic, None)
        error = getattr(dec, "last_error", None)
        if best_effort and error is not None:
            reset(topic)
            return _DecodeResult(events=(
                _DecodeNotice(E.VIDEO_AU_DECODE_RESET, error, last_good.get(topic), sequence),
            ))
        if img is not None:
            need_idr.discard(topic)
            if topic in waiting:
                waiting.remove(topic)
                events.append(_DecodeNotice(E.VIDEO_AU_DECODE_RECOVERED,
                                            last_good_ns=last_good.get(topic),
                                            sequence=sequence))
            last_good[topic] = t
        return _DecodeResult(img, tuple(events))

    def dispatch(topic: str, t: Ns, fmt: str, frame_id: str, data: bytes,
                 proto_error: Exception | None = None) -> Iterator[tuple[Ns, Ns, Element]]:
        sequence = recovery.message_sequence if recovery is not None else None
        if pool is not None:
            future = pool.submit(topic, compute, topic, t, fmt, frame_id, data,
                                 proto_error, sequence)
            yield t, t, PendingFrame(topic, t, future, frame_id, at(topic, t), recovery)
            return
        result = compute(topic, t, fmt, frame_id, data, proto_error, sequence)
        if best_effort:
            # Include dropped AUs so both paths advance the same reorder watermark.
            yield t, t, PendingFrame(topic, t, result, frame_id, at(topic, t), recovery)
        elif result.image is not None:
            yield t, t, Frame(topic, t, result.image, frame_id, exposure=at(topic, t))

    def emit(topic: str, t: Ns) -> Iterator[tuple[Ns, Ns, Element]]:
        # Copy the AU now: the adapter reuses its parsed proto for the next
        # message, long before the worker gets to this one.
        yield from dispatch(topic, t, video.format, video.frame_id, bytes(video.data))

    def drop(topic: str, t: Ns, exc: Exception) -> Iterator[tuple[Ns, Ns, Element]]:
        yield from dispatch(topic, t, "", "", b"", exc)

    emit.drop = drop

    def clear_topic(topic: str) -> None:
        decoders.pop(topic, None)
        formats.pop(topic, None)
        need_idr.add(topic)

    def reset_topic(topic: str) -> None:
        if pool is None:
            clear_topic(topic)
        else:
            pool.submit(topic, clear_topic, topic)

    state["reset_topic"] = reset_topic

    def flush() -> Iterator[tuple[Ns, Ns, Element]]:
        return
        yield  # pragma: no cover — CPU path holds no in-flight frames

    return emit, flush


def _reorder(
    items: Iterable[tuple[Ns, Ns, Element]], reorder_ns: Ns
) -> Iterator[Element]:
    """Release elements in ``t_ns`` order once safe (bounded watermark heap).

    Each item is ``(t_ns, arrival_ns, element)``. The watermark follows the
    **arrival** (the message stamp), NOT the element ``t_ns``: a single IMU bundle
    expands to samples whose ``t_ns`` reaches ~1 s past its arrival, but no *future*
    message can produce a ``t_ns`` below its own arrival, so an element is safe to
    release once the arrival watermark has passed its ``t_ns`` by ``reorder_ns``.
    Bounded: at most ~one IMU-bundle span of samples (+ a couple of frames) buffered.

    The invariant is unconditional because ``t_ns`` is never shifted off the wire
    clock (see `reader`'s module docstring). What ``reorder_ns`` buys differs by
    source: for a file it covers chunk-seam arrival overlap, for a live bus it is the
    lateness budget for cross-topic delivery jitter. An element later than the budget
    is still yielded — out of order — rather than dropped.
    """
    def release(el):
        if isinstance(el, PendingFrame) and isinstance(el.future, _DecodeResult):
            el = el.resolve()
            if el is None:
                return
        yield el

    heap: list[tuple[Ns, int, Element]] = []
    seq = 0
    watermark: Ns = 0
    for t_ns, arrival, el in items:
        watermark = max(watermark, arrival)
        heapq.heappush(heap, (t_ns, seq, el))
        seq += 1
        cutoff = watermark - reorder_ns
        while heap and heap[0][0] <= cutoff:
            yield from release(heapq.heappop(heap)[2])
    while heap:  # drain the tail in order
        yield from release(heapq.heappop(heap)[2])
