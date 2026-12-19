"""Failures caused by recording bytes or input contracts, not the runtime."""

from __future__ import annotations

import struct
from contextlib import contextmanager

from google.protobuf.message import DecodeError
from mcap.exceptions import DecoderNotFoundError, McapError, UnsupportedCompressionError
from mcap.stream_reader import CRCValidationError


class RecordingReadError(ValueError):
    """The recording cannot satisfy the requested read or data contract.

    Consumers may classify this separately from I/O, missing dependencies and
    resource failures. The reader preserves the original exception as its cause.
    """


@contextmanager
def recording_parse_errors(where: str):
    """Classify format failures only at a recording parser's call boundary."""
    try:
        yield
    except (UnsupportedCompressionError, DecoderNotFoundError):
        raise
    except (McapError, CRCValidationError, struct.error, UnicodeDecodeError, DecodeError) as exc:
        raise RecordingReadError(f"{where}: {type(exc).__name__}: {exc}") from exc


def parse_recording_message(proto, data: bytes, *, where: str) -> None:
    """Parse one recorded protobuf with its source context attached on failure."""
    with recording_parse_errors(where):
        proto.ParseFromString(data)
