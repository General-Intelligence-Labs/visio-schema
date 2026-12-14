# Best-effort recording reads

Strict reading is the default. `Session(..., best_effort=True, on_event=callback)`
and `OnDemandSession(..., best_effort=True, on_event=callback)` opt into isolating
recording damage. `Session.open()` and `ShardCatalogBuilder.from_provider()` take
the same options. Neither downloading nor cache policy moves into the reader.

## Damage boundaries

- Invalid MCAP structure quarantines the **whole shard**. There is no chunk skip,
  byte resynchronization, or copied MCAP parser.
- Existing summary-less reads and tail-truncated prefix recovery remain available.
  `require_index=True` never silently scans. A best-effort strict-index reader may
  only skip an unindexed shard.
- Once python-mcap delivers a complete Message, a bad video protobuf, codec, or
  explicitly identified bitstream failure can be reported without discarding
  another healthy shard. A damaged decoder waits for an independent keyframe.
  A legal format without a keyframe parser (for example AV1) can decode normally,
  but once a reset is needed its recovery must fail closed, not wait forever.
- Provider/transport/I/O errors, missing dependencies, hardware errors, callback
  errors, programming errors and allocation failures propagate. A provider raising
  an MCAP-shaped exception is still a provider failure, never a damaged shard or
  permission to acquire a fallback. If parser work and pin release both fail,
  both failures remain inspectable and the read cannot continue as successful.
  No `MemoryError` recovery or hostile-length allocation protection is claimed.
- GPU recovery only recognizes explicit bitstream errors. Generic NVDEC/CUDA
  exceptions remain fatal because they do not reliably identify corrupt input.

`RecordingReadError` and `ShardBoundary` are available from `visio_schema.reader`;
the frozen package-root facade is unchanged. `FileSummary.key` is the event's logical
part identity; `path` retains its existing local/provider path meaning. Optional
`recording_id` and `part_index` come only from `visio.rotation`, never an episode ID
or filename. Unreadable identities stay None. `FileSummary.status == "corrupt"`
retains a quarantined input in inventory. `index_source` distinguishes original
MCAP Summary bounds (`IndexSource.MCAP_SUMMARY`) from observed recovered-prefix
bounds (`IndexSource.LINEAR_SCAN`). Only the former can establish a complete
shard span or the original recording clock origin. `None` means unknown.
Summary bounds and a fresh `status="ok"` describe usable inventory, not healthy
record contents. Format damage can first appear during the actual read; a
consumer requiring complete coverage must reject the resulting loss observation.

### MCAP runtime compatibility

The published python-mcap 1.7.0 reader checks inner record ends against the
uncompressed chunk before topic/time filtering. This rejects the observed 6445
short-read case that python-mcap 1.4.0 silently accepted. The existing narrow LZ4
failure classifier recognizes both versions' decompression call sites; it does
not classify arbitrary RuntimeError as recording damage. No parser copy, global
monkeypatch or new chunk guard is introduced here.

A version upgrade is not a general allocation or file-integrity guarantee:
indexed Chunk field reads can still fail with MemoryError, and Summary/CRC0 are
not content proofs. Runtime dependency selection and deployment pins remain the
caller's release responsibility; this implementation does not silently replace
an installed MCAP package.

## Synchronous sparse transactions

For `keyframe_stream`, `on_event` runs on the consuming coordinator thread:

```text
ShardBoundary(source, "start")
frame yields
ShardBoundary(source, "complete")
next start
```

A structural data failure instead emits `abort`, followed by a
`CorruptEvent.MCAP_SHARD_SKIPPED` observation. Sampling counters roll back to the
start of that shard, so discarded shards do not advance `every_n` phase. Frames
already yielded cannot be retracted. A caller that needs whole-shard publication
must stage them until `complete` and discard them on `abort`.

Generator close or a caller-imposed frame limit is **not** damage. It can leave
an unterminated `start`; a caller may publish the successfully consumed prefix
without claiming that the unread suffix was checked. If all matching camera shards
fail, unrelated healthy IMU or sidecar files do not turn that read into an empty
success. Close partially consumed
generators to release provider pins. Event and Boundary sources are logical keys,
not temporary local filenames. Eager sessions use a unique basename, or a controlled
`stream-N/part-N/basename` key when basenames collide, using original input stream
and part positions rather than time-sorted read order. On-demand sessions retain the
provider's key. Inventory paths remain physical local paths in eager sessions so
fingerprinting and `part_session()` can still open the original files.

Full `Session.stream()` output is not transactional: its reorder heap may have
released data before a later structural failure. Consumers requiring complete
coverage of a requested interval must reject any relevant damage observation.
Corrupt/truncated shards break decoder continuation. Best-effort window reads
bound additional early IMU context to two seconds (or the reorder/exposure window
if larger); strict reads retain support for arbitrary bundle offsets.
`OnDemandSession.stream()` remains unsupported, and sparse `keyframe_records()`
remains strict: it checks `require_chunk_indexes()` before window filtering and
refuses any corrupt or scan-only shard, even if the requested window lies beyond
its observed prefix.

## Exposure and metadata

`Session.stream(..., attach_exposure=False)`,
`Session.keyframe_stream(..., attach_exposure=False)`, and the on-demand keyframe
entrypoint do not expand, read, or parse exposure tracks. Frames have
`exposure=None`. Explicitly selected raw topics remain explicitly selected.
The default is still `True`.

Metadata/calibration fallback stages each candidate's contribution before merging
it, prefers intact parts, and keeps per-topic first-wins behavior. Known different
recording/device identities may not supply one another's calibration. A fallback
is observable as `METADATA_FALLBACK`; it does not itself imply a missing interval.
A recording that never declared capture metadata or camera calibration still
returns the legacy empty values; the consumer decides whether its operation
requires calibration. Declared calibration topics must all be covered by successfully
read records; partial camera/IMU/extrinsics coverage is a read failure. Healthy
siblings can contribute different topics without being classified as corrupt.
An empty original recording group with healthy sidecars remains valid; a nonempty
original group whose shards are all unavailable still fails.

## Reader inventory and event ownership

Inventory is descriptive. Known entries follow recording/time order; a completely
unknown entry (no rotation and no start/end) stays in its original caller/provider
input slot. Known entries are sorted into the remaining slots. Active known-file
reading is unchanged. An input slot is not a part_index: if the supplied input has
no trustworthy order, schema cannot prove an unknown part's true ordinal and does
not infer it from a filename.

The reader emits `CorruptEvent` through `on_event`. Consumers own derived MCAP
metadata, persistence, report models, validation of their stage contracts, and
interval derivation. This package does not define a stage-specific report format
or generate a corruption sidecar.

## CorruptEvent provenance

The protobuf is `visio_schema.v1.CorruptEvent`. Its `part` field (tag 3) is the
same logical identity exposed by `FileSummary.key`; internal reader source/path
names and existing event code names are unchanged. Timestamp is source time when
known; unknown time stays absent rather than being invented from an offset or
sequence. Last-good time remains event evidence. Summary start/end and index_source
live only in FileSummary/stream_summaries inventory, not in each event; field
numbers 8/9 and their former names are reserved. Inventory is not an integrity proof.

Optional `sequence` (10) comes only from a complete source MCAP Message header,
including zero with presence. Parallel decode snapshots the sequence before
dispatch. GPU delayed output retains the source packet's sequence when correlation
is unambiguous; ambiguous or unretained provenance stays absent, never replaced by
a last-good sequence or an output-frame counter. Framing errors do not inherit a
previous message's sequence.

Optional `record_start_offset` (11) and `inner_offset` (12) identify an outer
record/Chunk in the physical file and an inner record in its decompressed payload.
An inner offset requires an outer offset. They are filled only when the upstream
reader explicitly supplies them; the current MCAP API does not, so ordinary reads
leave both absent. No MessageIndex, timestamp guess, private traceback provenance
or parser copy is used. Unknown is better than fabricated.

These fields do not provide a global ordering key. Consumers must retain observed
file order, including repeated timestamps/events, rather than sorting or removing
events by timestamp, sequence, or location. Events are evidence for the declared
read scope, not a recording-wide health certificate.
