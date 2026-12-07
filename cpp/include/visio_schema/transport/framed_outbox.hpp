// FramedOutbox — bounded outbound queue + non-blocking drain for one streaming
// sink. A port of an earlier channel implementation's write path (enqueue_locked_
// / drain_writes_ / promote_to_in_flight_locked_). It is transport-neutral — the
// owning Endpoint supplies a non-blocking WriteFn over its fd.
//
// Thread-safety (per-leg-thread bus): Enqueue() runs on the producer/dispatch
// thread; Drain() runs on the leg's own I/O thread. The queue (queue_/queue_bytes_)
// is guarded by mu_; `in_flight_` is touched ONLY by the single draining leg
// thread (Drain/Clear), so it needs no lock. The blocking WriteFn is invoked
// OUTSIDE mu_ — a slow/stalled write never blocks an Enqueue.
//
// The hard correctness property it preserves (the original's H.265-corruption
// fix): once bytes are promoted into `in_flight_` they are committed to the wire
// and eviction must NEVER touch them — only the uncommitted `queue_` is shed.
#pragma once

#include <atomic>
#include <cstddef>
#include <cstdint>
#include <deque>
#include <functional>
#include <memory>
#include <mutex>
#include <optional>
#include <vector>

#include "visio_schema/transport/drop_evidence.hpp"
#include "visio_schema/transport/write_policy.hpp"

namespace visio_schema::transport {

class FramedOutbox {
 public:
  // Non-blocking write of one buffer. Returns bytes accepted (0..len), 0 on
  // would-block (EAGAIN), or <0 if the link is dead. Mirrors ::write semantics.
  using WriteFn = std::function<long(const std::uint8_t*, std::size_t)>;
  // Monotonic clock in microseconds (injected so tests don't touch the clock).
  using NowFn = std::function<std::int64_t()>;

  explicit FramedOutbox(WritePolicy policy, NowFn now = SteadyNowUs);

  // A framed buffer as the queue holds it: shared and immutable, so one
  // EncodeFramed result fans out to N sinks' outboxes without N copies.
  using SharedFrame = std::shared_ptr<const std::vector<std::uint8_t>>;

  // Queue one already-framed payload. Applies the WritePolicy; never blocks.
  // Thread-safe. Returns false only when DropOnFail rejected this frame.
  // The SharedFrame overload is the cheap path (refcount, no copy); the raw
  // pointer overload copies and wraps for callers without a shared buffer.
  bool Enqueue(SharedFrame frame, bool keyframe = false);
  bool Enqueue(const std::uint8_t* frame, std::size_t len,
               bool keyframe = false);

  // A bounded, non-shedding enqueue. The limit counts queued bytes; the single
  // in-flight frame is owned by the drainer and is never read by the producer.
  bool TryEnqueue(SharedFrame frame, std::size_t queued_byte_limit);
  void DiscardQueued();  // thread-safe; leaves committed bytes intact
  // Release expired queued data even when a committed write is blocked.
  // Uses the same age/keyframe/control rules as Drain; never touches commits.
  void ExpireQueued();

  // True iff a frame is committed to the wire but not yet fully written (a
  // partial in_flight_). The owning endpoint uses this to multiplex two outboxes
  // (control + bulk) over one fd WITHOUT interleaving half-frames: it only
  // switches queues when neither has bytes mid-flight. Leg-thread-local read.
  bool InFlightActive() const {
    return in_flight_off_ < in_flight_size() ||
           (batch_ && !batch_->empty());
  }

  // Drain as much as the link will accept right now, non-blocking. one_frame
  // yields at the next frame boundary so the endpoint can re-check priority.
  // Returns false
  // if `wr` reported the link dead (<0). Call ONLY from the single leg I/O thread.
  bool Drain(const WriteFn& wr, bool one_frame = false);

  // True while there are committed-but-unwritten bytes or queued frames — i.e.
  // the sink wants POLLOUT. (in_flight_ read is leg-thread-local.)
  bool HasPending() const {
    if (InFlightActive()) return true;
    std::lock_guard<std::mutex> lk(mu_);
    return !queue_.empty();
  }
  // Total bytes the outbox is holding (in-flight remainder + queued).
  std::size_t PendingBytes() const {
    std::lock_guard<std::mutex> lk(mu_);
    return committed_pending_.load(std::memory_order_relaxed) + queue_bytes_;
  }
  std::size_t QueuedFrames() const {
    std::lock_guard<std::mutex> lk(mu_);
    return queue_.size();
  }
  // Cumulative frames shed by the WritePolicy (evicted-oldest or rejected).
  std::uint64_t Dropped() const { return dropped_.load(std::memory_order_relaxed); }

  // Scalar copy under the queue lock. Consuming evidence does not change
  // queue policy, contents, or cumulative Dropped(). Single I/O consumer.
  std::optional<OutboxDrop> TakeDrop();

  // Drop everything (e.g. on link reopen — a fresh reader would desync on stale
  // committed bytes). Call from the leg thread.
  void Clear();

  static std::int64_t SteadyNowUs();

 private:
  bool HasExpiry() const {
    return policy_.drop == WritePolicy::DropMode::StaleEviction &&
           policy_.max_age.count() > 0;
  }
  void EvictExpiredLocked(std::int64_t now_us);
  struct Entry {
    SharedFrame data;  // shared with sibling sinks; eviction drops a refcount
    std::int64_t enqueue_us;
    bool keyframe = false;  // never age-evicted: it is the decoder's sync point
  };
  void CoalesceBatch();  // drainer only, outside mu_
  void RecordDrop(OutboxDrop::Reason reason, std::size_t frames_before,
                  std::size_t bytes_before, std::size_t count,
                  std::optional<std::size_t> incoming);
  std::size_t in_flight_size() const {
    return in_flight_ ? in_flight_->size() : 0;
  }

  mutable std::mutex mu_;                  // guards queue_, queue_bytes_
  WritePolicy policy_;
  NowFn now_;
  std::deque<Entry> queue_;
  std::size_t queue_bytes_ = 0;
  std::optional<OutboxDrop> first_drop_;  // guarded by mu_; survives Clear
  // Drainer-private. BatchAll swaps the committed entries out under mu_
  // and copies their bytes afterward. OneAtATime moves one shared frame.
  std::optional<std::deque<Entry>> batch_;
  std::size_t batch_bytes_ = 0;
  SharedFrame in_flight_;
  std::size_t in_flight_off_ = 0;
  // Unsent committed bytes, including a batch while it is coalesced. Only
  // the drainer writes; other threads never inspect its private buffers.
  std::atomic<std::size_t> committed_pending_{0};
  std::atomic<std::uint64_t> dropped_{0};
};

}  // namespace visio_schema::transport
