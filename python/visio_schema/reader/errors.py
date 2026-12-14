"""Recording data failures and synchronous reader observations."""
from __future__ import annotations

import struct
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from google.protobuf.message import DecodeError
from mcap.exceptions import DecoderNotFoundError, McapError, UnsupportedCompressionError
from mcap.stream_reader import CRCValidationError

from visio_schema.v1.corrupt_event_pb2 import CorruptEvent


class RecordingReadError(ValueError):
    """Recording data cannot be read; transport and environment errors are separate."""

    def __init__(self, shard: str, detail: str):
        self.shard = shard
        super().__init__(f"{shard}: {detail}")


class RecordingCorruption(ValueError):
    """An explicit validation failure, not an arbitrary application ValueError."""


@dataclass(frozen=True)
class ShardBoundary:
    source: str
    phase: Literal["start", "complete", "abort"]


DATA_ERRORS = (McapError, DecodeError, struct.error, UnicodeDecodeError,
               CRCValidationError, RecordingCorruption, RecordingReadError)
try:
    from zstandard import ZstdError

    DATA_ERRORS += (ZstdError,)
except ImportError:
    pass


class ReadRecovery:
    """Share callback-failure identity across per-shard reading contexts."""

    def __init__(self, source: str = "", *, best_effort: bool = False,
                 on_event: Callable[[ShardBoundary | CorruptEvent], None] | None = None,
                 callback_errors: list[BaseException] | None = None):
        self.source = source
        self.best_effort = best_effort
        self.on_event = on_event
        self.message_sequence: int | None = None
        self._callback_errors = [] if callback_errors is None else callback_errors

    def for_shard(self, source: str) -> ReadRecovery:
        return ReadRecovery(source, best_effort=self.best_effort, on_event=self.on_event,
                            callback_errors=self._callback_errors)

    def is_data_error(self, exc: BaseException) -> bool:
        return (isinstance(exc, DATA_ERRORS)
                and not isinstance(exc, (DecoderNotFoundError, UnsupportedCompressionError))
                and not any(exc is error for error in self._callback_errors))

    def notify(self, event: ShardBoundary | CorruptEvent) -> None:
        if self.on_event is not None:
            try:
                self.on_event(event)
            except BaseException as exc:
                self._callback_errors.append(exc)
                raise

    def event(self, code: int, *, topic: str = "", timestamp_ns: int | None = None,
              last_good_ns: int | None = None, exc: BaseException | None = None,
              detail: str = "", sequence: int | None = None,
              record_start_offset: int | None = None,
              inner_offset: int | None = None) -> CorruptEvent:
        if inner_offset is not None and record_start_offset is None:
            raise ValueError("inner_offset requires record_start_offset")
        event = CorruptEvent(code=code, part=self.source, topic=topic,
                             error_type=type(exc).__name__ if exc is not None else "",
                             detail=(detail or (str(exc) if exc is not None else ""))[:1024])
        for field, value in (("timestamp", timestamp_ns),
                             ("last_good_timestamp", last_good_ns)):
            if value is not None:
                getattr(event, field).FromNanoseconds(value)
        for field, value in (("sequence", sequence), ("record_start_offset", record_start_offset),
                             ("inner_offset", inner_offset)):
            if value is not None:
                setattr(event, field, value)
        self.notify(event)
        return event
