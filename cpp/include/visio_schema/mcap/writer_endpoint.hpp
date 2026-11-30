// McapWriterEndpoint — a write-only sink ACTIVE OBJECT that records to MCAP.
// Send() (called on the bus dispatch thread) resolves + snapshots the channel
// and enqueues into a bounded queue (WritePolicy); the endpoint's OWN writer
// thread drains it to disk, so the blocking SD write never touches the bus.
// Resolution happens on the Send() caller (dispatch, serialized) and is
// snapshotted, so the writer thread never touches the (non-thread-safe)
// ChannelRegistry. Ignores on_inbound (write-only). Mirrors
// python/visio_schema/mcap/writer_endpoint.py, except that a byte-bounded
// queue here keeps its payloads in a PayloadArena.
#pragma once

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <deque>
#include <functional>
#include <map>
#include <memory>
#include <mutex>
#include <optional>
#include <string>
#include <string_view>
#include <thread>
#include <unordered_map>
#include <unordered_set>
#include <variant>

#include "visio_schema/mcap/payload_arena.hpp"
#include "visio_schema/mcap/writer.hpp"
#include "visio_schema/transport/monotonic_cv.hpp"
#include "visio_schema/routing/channel.hpp"  // Channel
#include "visio_schema/transport/endpoint.hpp"
#include "visio_schema/transport/write_policy.hpp"
#include "visio_schema/wire/message.hpp"

namespace visio_schema::mcap {

using visio_schema::wire::Message;

// resolve(stream_id) -> const Channel* (nullptr if unmapped). Called only on
// the Send() caller's thread (the bus dispatch thread).
using StreamResolver = std::function<const Channel*(std::uint32_t)>;

// One owner-serialized observation. Payload counts and touched arena chunks
// are separate quantities: neither is an allocation/RSS total. The release
// payload has already left its entry; its chunk is being returned outside mu_.
struct McapMemoryStats {
  std::uint64_t read_ns = 0;
  std::size_t queued_payload_bytes = 0;
  std::size_t batch_payload_bytes = 0;
  std::size_t release_payload_bytes = 0;
  std::uint64_t peak_held_payload_bytes = 0;
  bool reclaim_in_flight = false;
  PayloadArena::Memory arena;
  std::uint64_t arena_fallbacks = 0;
  // Admission includes its capacity wait, Put and inline eviction reclaim.
  // Values describe this writer's lifetime, including finalization.
  OperationStats admission, capacity_wait;
  // Normal-return input payload, not accepted/stored/durable bytes. A pending
  // batch makes this observation unknown; the final scalar is complete.
  std::optional<OperationStats> write;
  // Only the endpoint's outer FlushDue, not the calls nested inside Write.
  // An active batch/outer call is unknown, including an empty timed batch.
  std::optional<OperationStats> flush_due;
  // The final Close includes its nested work; unknown until finalized.
  // Neither operation takes input bytes or measures durable storage bytes.
  std::optional<OperationStats> close;
  // Live entry counts/sizeof only; deque storage and allocator overhead
  // remain separate. Neither these nor the arena counters measure RSS.
  std::size_t queued_entries = 0;
  std::size_t batch_entries = 0;
  std::size_t entry_size = 0;
};

// The writer thread's view of the storage device — its write-stall pattern.
struct McapWriterStats {
  std::uint64_t writes = 0;
  // Accepted CompressedVideo messages; see McapWriter::video_frames_written.
  // Final only after StopFor succeeds, including queue and staging drain.
  std::uint64_t video_frames = 0;
  std::uint64_t blocked_ns = 0;
  std::uint64_t max_block_ns = 0;
  std::uint64_t slow_writes = 0;
  // Frames shed by the bounded queue (same count as dropped_frames()) — any
  // nonzero value means the recording is missing data.
  std::uint64_t dropped = 0;
  // Enqueue-side high watermark of queued bytes: how much of the policy's
  // byte bound the storage device's stalls have ever consumed. The distance
  // to max_bytes is the recording's proven margin against loss.
  // Peak bytes QUEUED (not including a batch in flight — see inflight_bytes_).
  std::uint64_t max_pending_bytes = 0;
  // Frames queued in the producer's own buffer because the endpoint's arena
  // (PayloadArena) had no room or the frame was larger than its chunk: heap
  // the process may keep after the backlog drains. 0 while the arena copes.
  std::uint64_t arena_fallbacks = 0;
  // Address space the arena reserved; 0 when the policy has no byte bound or
  // the reservation failed, and every frame is held in its producer's buffer.
  std::uint64_t arena_capacity_bytes = 0;
  // Frames discarded because their stream id resolved to no channel. A
  // DIFFERENT failure from `dropped`, and it must not be folded into it: that
  // one means storage is too slow, this one means the recording is missing a
  // whole TOPIC and no amount of faster storage would help. It went uncounted
  // until an Ego Pro recording was found to be silently missing every relayed
  // limb camera while every health field read clean.
  std::uint64_t unmapped = 0;
  McapRotationStats rotation;
  // Video frames the writer's keyframe gate dropped at a part rotation (a
  // part opens each video stream on a keyframe). Missing from the recording,
  // and not `dropped`: storage speed has nothing to do with it.
  std::uint64_t keyframe_gated = 0;
  // Parts closed with their durability unconfirmed
  // (McapWriter::unconfirmed_parts): a storage step of theirs failed; the
  // part was kept and the recording went on into the next part.
  std::uint64_t unconfirmed_parts = 0;
  // Part opens tried again as a fresh part (McapWriter::part_open_retries).
  std::uint64_t part_open_retries = 0;
};

class McapWriterEndpoint : public transport::Endpoint {
 public:
  // rotate_on_keyframe + pair_guard_ns are forwarded to the inner McapWriter;
  // see McapWriter's ctor for their contract (opt-in keyframe-aligned
  // rotation).
  McapWriterEndpoint(
      std::string_view path, StreamResolver resolve,
      std::uint64_t max_bytes = 0, double max_duration_s = 0.0,
      transport::WritePolicy policy = transport::WritePolicy::lossless(),
      std::map<std::string, std::string> metadata = {},
      bool rotate_on_keyframe = false, std::int64_t pair_guard_ns = 0,
      std::uint64_t sync_span_bytes = 0,
      // Present -> each part is a VREC container instead of
      // plaintext MCAP. Passthrough; see McapWriter.
      std::optional<RecordingKey> recording_key = std::nullopt,
      // Write-time read-back. Passthrough; see McapWriter.
      McapReadbackOptions readback = {},
      std::shared_ptr<WriterStorage> storage = {},
      std::chrono::milliseconds checkpoint_interval = {},
      std::optional<McapRotationPolicy> rotation_policy = std::nullopt);
  ~McapWriterEndpoint() override;

  McapWriterEndpoint(const McapWriterEndpoint&) = delete;
  McapWriterEndpoint& operator=(const McapWriterEndpoint&) = delete;

  void Start(InboundFn on_inbound,
             ClosedFn on_closed) override;  // spawn writer thread
  // Setup-only: create the same worker, paused before it reads the writer.
  // ArmStart may then set the target. Always ActivatePrepared, even without
  // video or traffic. Start alone does not release a prepared worker.
  // Preparing an already running worker is a programming error.
  void PrepareStart();
  void ActivatePrepared();  // release the prepared worker; never spawn
  void Send(const Message& msg) override;  // resolve + enqueue
  // Same caller serialization and reclaim wait as Send. Accepted means this
  // call entered the queue, not retained/written/durable data: the original
  // policy may evict older entries now or this entry on a later call.
  // Unsupported preserves resolve/filter order, including after Stop.
  // Exceptions propagate; this does not add a retry or nonblocking promise.
  transport::Endpoint::SendResult Enqueue(const Message& msg);
  void Stop() override;                    // stop+join, finalize
  // Requests drain + durable close on mcap_wr. False means still in flight;
  // caller MUST retain this endpoint and its storage claim until completion.
  bool StopFor(std::chrono::milliseconds timeout);
  bool finalized() const;

  // Frames still QUEUED — the depth the policy's max_depth bounds. Frames the
  // writer thread has already taken are not counted here (see pending_bytes
  // for why the two differ: depth is a policy question, bytes are a memory
  // one).
  std::size_t pending_frames() const;
  // Payload bytes the endpoint still HOLDS: queued, plus the batch the writer
  // thread has taken but not yet written. Counting only the queue would have
  // read 0 for the whole time a batch is being written to storage — the very
  // window in which the endpoint is at its fattest.
  std::size_t pending_bytes() const;
  std::uint64_t dropped_frames() const {
    return dropped_.load(std::memory_order_relaxed);
  }
  std::uint64_t unmapped_frames() const {
    return unmapped_.load(std::memory_order_relaxed);
  }
  // Lifetime total of payload bytes written to disk (passthrough to the inner
  // McapWriter; monotonic across part rotation). 0 until the first message
  // drains to the writer thread.
  std::uint64_t bytes_written() const;
  McapWriterStats stats() const;
  // Bounded try-lock: contention is unknown, never a zero-memory reading.
  // Does not touch the writer's private staging or perform storage I/O.
  std::optional<McapMemoryStats> memory_stats() const;

  // True once the recording cannot go on: storage refused a write for good
  // (read-only, full, or its device gone) or the next part could not be
  // opened. Everything sent afterwards is shed. LATCHED — recording cannot
  // resume on this endpoint; the owner stops and reopens. The reason is
  // logged where it happened, not stored (see NoteFailure). A part whose
  // durability went unconfirmed does not set it: that part is kept, it is
  // storage_fault(), and recording continues past it.
  //
  // Deliberately NOT reported through on_closed: that contract means "fixed
  // link hit EOF, detach me", and a write-only sink ignores both callbacks.
  bool write_failed() const {
    return failed_.load(std::memory_order_relaxed) ||
           writer_->storage_refused();
  }

  // Wait only on the command worker. SD I/O and bus dispatch never wait here.
  bool WaitForStart(std::chrono::milliseconds timeout);
  // Only before worker start or while prepared. Stop/activation ends setup;
  // later calls throw rather than race the writer's target and deadline.
  void ArmStart(wire::SyncPoint target, std::chrono::milliseconds wait =
                                            std::chrono::milliseconds::zero());
  McapWriter::StartStatus start_status() const {
    return writer_->start_status();
  }

  // Write-time read-back passthrough (see McapReadbackOptions). Step from
  // any ONE thread of the caller's choosing while recording; the writer
  // thread is never blocked by it, and Stop() runs the bounded close flush.
  bool ReadbackStep(std::chrono::milliseconds budget);
  std::size_t readback_pending() const;
  McapReadbackStats readback_stats() const;
  // Latched: a part's durability went unconfirmed, or storage did not hold
  // what was written and a rewrite did not fix it (McapWriter::storage_fault).
  // Unlike write_failed(), recording continues — the owner decides.
  bool storage_fault() const;

 private:
  // A queued frame. Its payload is a copy in arena_, so the producer's buffer
  // is freed at Send(), or, when the arena has no room, the producer's buffer.
  // An arena record frees itself when its Entry is destroyed, which happens
  // only under mu_ (the arena is not thread-safe).
  struct Entry {
    std::shared_ptr<const Channel> channel;  // snapshot — writer-thread safe
    google_protobuf_Timestamp timestamp = google_protobuf_Timestamp_init_zero;
    std::uint32_t seq = 0;
    bool keyframe = false;
    wire::SyncPoint sync_point;
    std::size_t size = 0;
    std::variant<PayloadArena::Record, wire::Payload> payload;
  };
  static std::string_view PayloadOf(const Entry& e);
  void WriterLoop();
  void Finalize() noexcept;
  void SpawnWorker(bool deferred);            // stop_mu_ and mu_ held
  void DrainBatch(std::deque<Entry>& batch, OperationStats& write);
  void ReleaseFront(std::deque<Entry>& entries,
                    std::unique_lock<std::mutex>& lock);
  void NoteDrop(std::size_t n);
  void NoteUnmapped(std::uint32_t stream_id);
  // First occurrence, then every thousandth. Bucket-crossing rather than a
  // modulo so it stays correct when n > 1 (NoteDrop sheds whole batches).
  static bool CrossedLogThreshold(std::uint64_t prev, std::size_t n);
  void NoteFailure(const char* what) noexcept;  // latch + log once

  static constexpr std::uint64_t kSlowWriteNs = 50'000'000;  // 50 ms

  const StreamResolver resolve_;
  std::unique_ptr<visio_schema::mcap::McapWriter> writer_;
  transport::WritePolicy policy_;
  // Send()-caller-thread-only (the serialized bus dispatch thread); no lock.
  std::unordered_map<std::uint32_t, std::shared_ptr<const Channel>>
      channel_cache_;
  // Recording membership is logical: a reconnect changes the bus link/id,
  // while the same camera topic retains its original recording channel.
  std::unordered_set<std::uint32_t> selected_video_ids_;
  bool freeze_video_membership_ = false;
  std::unordered_map<std::string, std::shared_ptr<const Channel>>
      selected_video_topics_;

  // guards arena_, queue_, queue_bytes_, batch_ (pop/clear), stop_
  mutable std::mutex mu_;
  transport::MonotonicConditionVariable cv_, start_cv_, stopped_cv_;
  std::mutex stop_mu_;  // serializes Start/StopFor and the single join
  // Sized for a full queue plus a full batch in flight, so every backlog
  // the policy allows is held here rather than in the producers' heap.
  // Declared before the queues: their records free into it on destruction.
  PayloadArena arena_;
  std::deque<Entry> queue_;
  std::size_t queue_bytes_ = 0;
  // The batch the writer thread swapped out and is writing. Only that thread
  // touches it; it pops and clears under mu_, because that frees arena_.
  std::deque<Entry> batch_;
  std::size_t batch_payload_bytes_ = 0;
  std::size_t release_payload_bytes_ = 0;
  bool release_from_queue_ = false;
  std::uint64_t peak_held_payload_bytes_ = 0;
  bool stop_ = false, finalized_ = false, finalizing_inline_ = false;
  bool deferred_start_ = false;     // guarded by mu_; startup wait only
  bool reclaim_in_flight_ = false;  // writer claim only; guarded by mu_
  OperationStats admission_work_, capacity_wait_work_;  // guarded by mu_
  OperationStats write_work_;  // merged only under mu_; no writer owner lease
  OperationStats flush_due_work_, close_work_;  // merged only under mu_
  bool flush_due_in_flight_ = false;            // guarded by mu_
  std::thread thread_;

  // Bytes of the swapped-out batch not yet written, i.e. taken off queue_
  // and still held. Written ONLY by the writer thread (relaxed: it is a
  // gauge, not a handshake) and read by pending_bytes(), so honest accounting
  // across the swap costs no lock and nothing at all on the Send() path.
  // Deliberately NOT part of the shed decision or of max_pending_bytes. Both
  // are the QUEUE's relationship to the policy bound: folding the batch into
  // the shed would drop frames that today reach the disk (a change to what a
  // recording contains, which this is not the place to make), and folding it
  // into the watermark would make that number depend on writer timing. What it
  // is for is pending_bytes(), the one honest answer to "how much does this
  // endpoint hold right now".
  std::atomic<std::uint64_t> inflight_bytes_{0};

  std::atomic<bool> failed_{false};  // unrecoverable storage error, latched
  std::atomic<std::uint64_t> dropped_{0};
  std::atomic<std::uint64_t> unmapped_{0};
  // Written only under mu_ (Send), read lock-free by stats().
  std::atomic<std::uint64_t> stat_max_pending_bytes_{0};
  std::atomic<std::uint64_t> stat_writes_{0};
  std::atomic<std::uint64_t> stat_blocked_ns_{0};
  std::atomic<std::uint64_t> stat_max_block_ns_{0};
  std::atomic<std::uint64_t> stat_slow_writes_{0};
  std::atomic<std::uint64_t> stat_arena_fallbacks_{0};
};

}  // namespace visio_schema::mcap
