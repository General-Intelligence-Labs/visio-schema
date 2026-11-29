"""read_mcap — replay an MCAP recording as ``(Message, Channel)`` pairs.

The same shape :meth:`ChannelRegistry.resolved` yields from a live stream, so a
recording and a live link feed a sink identically. Each MCAP channel is
self-describing (topic + schema records), so the :class:`Channel` is rebuilt
straight from the file with no DeviceInfo. ``mcap`` is a default dependency,
imported lazily.
"""
from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path

from google.protobuf.timestamp_pb2 import Timestamp

from visio_schema.mcap.crypto import open_recording
from visio_schema.v1.service.device_info.device_info_pb2 import Channel
from visio_schema.wire.message import Message

__all__ = ["read_mcap"]

log = logging.getLogger(__name__)

_INSTALL_HINT = (
    "MCAP support needs the 'mcap' package — install it with "
    "`pip install mcap`."
)


_RotationIdentity = tuple[str, int, bool]


def _rotation_from_metadata(
    rows: Sequence[Mapping[str, str]], label: str | Path,
) -> _RotationIdentity | None:
    """Read zero or one `visio.rotation` record's string-to-string metadata.

    Example row: {"version": "1", "recording_id": "take-id", "part_index": "0",
    "video_continuation": "false"}. Multiple identities for one file are ambiguous.
    """
    if not rows:
        return None
    if len(rows) != 1:
        raise ValueError(f"{label}: duplicate rotation metadata")
    row = rows[0]
    try:
        part = int(row["part_index"])
        identity = row["recording_id"]
        valid = (row["version"] == "1" and row["video_continuation"] in {"true", "false"}
                 and identity and part >= 0)
    except (KeyError, ValueError) as exc:
        raise ValueError(f"{label}: invalid rotation metadata") from exc
    if not valid:
        raise ValueError(f"{label}: invalid rotation metadata")
    return identity, part, row["video_continuation"] == "true"


def _reader_api():
    try:
        from mcap.reader import make_reader
    except ImportError as exc:  # pragma: no cover
        raise ImportError(_INSTALL_HINT) from exc
    return make_reader


def read_mcap(path: str | Path) -> Iterator[tuple[Message, Channel]]:
    """Replay an MCAP recording as resolved ``(message, channel)`` rows.

    Yields the same shape `read_serial` produces from a live device, so live and
    replay code are identical. Each MCAP channel is self-describing, so payloads
    decode by name with `message_class` — no device or announce needed. Channels with
    no schema record are skipped (their payload type can't be resolved).

    Args:
        path: Path to the ``.mcap`` file.

    Yields:
        ``(message, channel)`` tuples in log order — a `Message` paired with the
        `Channel` (topic + schema) it was recorded on.

    Raises:
        ImportError: If the ``mcap`` dependency is missing from the environment
            (``pip install mcap``), or the recording is encrypted and the
            ``crypto`` extra is not installed.
        RecordingKeyUnavailable: If the recording is encrypted and no key was
            found. See :func:`visio_schema.mcap.crypto.open_recording` for the
            sources consulted; pass one explicitly by opening the file with
            ``open_recording(path, key)`` yourself.

    Example:
        for msg, channel in read_mcap("run.mcap"):
            payload = message_class(channel.schema_name)()
            payload.ParseFromString(msg.payload)
    """
    make_reader = _reader_api()
    # open_recording, not open(): a recording may be a `VREC` container, and
    # this one line is what makes every downstream consumer of read_mcap work
    # on encrypted footage. A plaintext MCAP comes back as the same plain file
    # object, needing no key and no `cryptography` install.
    with open_recording(path) as f:
        for schema, channel, message in make_reader(f).iter_messages():
            if schema is None:
                log.warning("skip: MCAP channel %r has no schema", channel.topic)
                continue
            ch = Channel(
                id=channel.id,
                topic=channel.topic,
                encoding=channel.message_encoding or "protobuf",
                schema_name=schema.name,
                schema=schema.data,
                schema_encoding=schema.encoding or "protobuf",
            )
            ts = Timestamp()
            ts.FromNanoseconds(message.log_time)
            msg = Message(
                stream_id=ch.id,
                payload=message.data,
                seq=message.sequence,
                timestamp=ts,
            )
            yield msg, ch
