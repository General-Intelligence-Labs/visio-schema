// FramedFdEndpoint — COBS-delimited core-frames over a raw fd, as a self-threaded
// ACTIVE OBJECT. Start() spawns one I/O thread that polls the fd, drains the
// bounded outbox (non-blocking writes), reads + decodes inbound frames (delivered
// via on_inbound), and reopens the fd (Tick). Send() is a thread-safe, non-
// blocking enqueue. Transport-neutral: SerialEndpoint and TcpEndpoint are thin
// subclasses (SerialEndpoint overrides Tick() to run the watchdog).
//
//   - fixed fd (factory null): a read EOF/dead fd reports on_closed(this) once and
//     the I/O thread exits; the owner detaches it.
//   - reopenable (factory set): a dead fd is dropped and Tick() reopens it with
//     backoff. Self-heals; never calls on_closed.
#pragma once

#include <atomic>
#include <cstdint>
#include <functional>
#include <deque>
#include <memory>
#include <mutex>
#include <thread>
#include <unordered_map>
#include <utility>
#include <vector>

#include "visio_schema/transport/endpoint.hpp"
#include "visio_schema/transport/framed_outbox.hpp"
#include "visio_schema/transport/operation_stats.hpp"
#include "visio_schema/transport/link.hpp"   // fd I/O helpers + FdFactory
#include "visio_schema/transport/wake_fd.hpp"  // pollable cross-thread wakeup
#include "visio_schema/transport/write_policy.hpp"

namespace visio_schema::transport {

class FramedFdEndpoint : public Endpoint {
 public:
  // No-progress window before stalled() latches. 3 s: long enough that a
  // congested-but-alive Wi-Fi link (which still accepts something every few
  // hundred ms) never trips it. Constructor-injected (like reopen_backoff_ns)
  // so tests can shrink it; immutable after construction.
  static constexpr std::int64_t kDefaultStallNs = 3'000'000'000;

  // Eviction-free window before a congestion-degraded leg resumes full-rate
  // video (Send's keyframes-only gate). Long enough that a link still choking
  // re-evicts inside the window and stays degraded; short enough that a
  // healed link is back to full rate within a few GOPs.
  static constexpr std::int64_t kDefaultDegradeHoldNs = 5'000'000'000;

  // Fixed fd — no reconnect. Takes ownership of `fd` (-1 = already down).
  explicit FramedFdEndpoint(int fd,
                            WritePolicy policy = WritePolicy::drop_oldest(),
                            std::int64_t stall_ns = kDefaultStallNs,
                            std::int64_t degrade_hold_ns = kDefaultDegradeHoldNs);
  // Reopenable — `factory` is called now and on each reconnect (Tick).
  explicit FramedFdEndpoint(FdFactory factory,
                            WritePolicy policy = WritePolicy::drop_oldest(),
                            std::int64_t reopen_backoff_ns = 500'000'000,
                            std::int64_t stall_ns = kDefaultStallNs,
                            std::int64_t degrade_hold_ns = kDefaultDegradeHoldNs);
  ~FramedFdEndpoint() override;

  void Start(InboundFn on_inbound, ClosedFn on_closed) override;
  void SetDropObserver(std::uint64_t link_id, DropObserver observer) override;
  void Send(const Message& msg) override;
  void SendTimed(Message msg, TimedFinalize finalize, TimedSent sent) override;
  void SendBatch(const Message* msgs, std::size_t n) override;
  bool SupportsReliable() const override { return true; }
  SendResult TrySendReliable(const Message& msg) override;
  std::uint64_t ReliableGeneration() const override;
  SendResult TrySendReliableAt(std::uint64_t expected,
                               const Message& msg) override;
  void DiscardReliable() override;
  void Stop() override;

  // This client's delivery filter (endpoint.hpp). Replaced whole rather than
  // mutated, so a reader works from a consistent table. Serialized with Send()
  // by the bus dispatch mutex — the same contract decim_grid_us_ relies on, and
  // the reason this needs no atomic (libstdc++'s atomic shared_ptr ops take a
  // process-global pthread mutex, which would be ~100x this gate's cost).
  void SetStreamPolicy(
      std::shared_ptr<const ResolvedStreamPolicy> policy) override;

  // Honoured by Pump() at a frame boundary (never mid-write, or the reader
  // desyncs on a half-written COBS frame).
  void RequestBulkFlush() override {
    bulk_flush_.store(true, std::memory_order_relaxed);
    Wake();
  }

  // Arms the keyframes-only latch for one degrade_hold_ns window
  // (endpoint.hpp). Thread-safe: one relaxed store, same as an eviction edge.
  void RequestVideoDegrade() override;

  // Diagnostics (thread-safe).
  std::size_t pending_bytes() const {
    return ctrl_outbox_.PendingBytes() + reliable_outbox_.PendingBytes() + outbox_.PendingBytes();
  }
  std::uint64_t dropped() const { return ctrl_outbox_.Dropped() + outbox_.Dropped(); }
  // Frames refused at Send's stalled-gate, before any framing or enqueue.
  // Separate from dropped(): those were queued then shed; these never entered.
  std::uint64_t door_dropped() const {
    return door_dropped_.load(std::memory_order_relaxed);
  }
  // Frames refused at Send's congestion gate: non-keyframe video sent while
  // this leg was degraded to keyframes-only (its video outbox had evicted).
  std::uint64_t degrade_dropped() const {
    return degrade_dropped_.load(std::memory_order_relaxed);
  }
  // True while Send delivers only keyframe video on this leg.
  bool video_degraded() const {
    return degrade_hold_until_ns_.load(std::memory_order_relaxed) != 0;
  }
  bool link_up() const { return fd_ >= 0; }
  // True while no bytes are being accepted with bytes pending (see
  // UpdateStallState) — i.e. nobody is reading this leg. Producers may use it
  // to skip building payloads that Send() would only drop at the door.
  bool Stalled() const override {
    return link_stalled_.load(std::memory_order_relaxed);
  }
  // Not stalled, and not a stream this client's policy drops: the same two
  // gates Send() applies, so "wanted" cannot disagree with "delivered". A
  // rate cap still delivers, so it still wants. Serialized with Send() by the
  // bus dispatch mutex — policy_'s contract.
  bool WantsStream(std::uint32_t stream_id) const override {
    if (Stalled()) return false;
    const StreamRule* rule = RuleFor(stream_id);
    return rule == nullptr || !rule->drop;
  }

 protected:
  // Called from the I/O thread each loop iteration (~kTickMs). Base: reopen a
  // down fd with backoff. SerialEndpoint overrides to drive the watchdog.
  virtual void Tick(std::int64_t now_ns);

  bool link_up_unlocked() const { return fd_ >= 0; }
  // Monotonic across the endpoint's life, NOT reset by MarkLinkDead: a watchdog
  // comparing it against its own previous reading only needs it to advance.
  std::uint64_t accepted_total() const {
    return accepted_total_.load(std::memory_order_relaxed);
  }
  std::size_t outbox_pending() const {
    return ctrl_outbox_.PendingBytes() + reliable_outbox_.PendingBytes() + outbox_.PendingBytes();
  }
  void MarkLinkDead();   // I/O thread: close fd + clear outbox; Tick reopens
  bool Reopen();         // I/O thread: fresh fd via factory; returns link_up
  FdFactory factory_;    // null = fixed fd

 private:
  void Loop();           // the I/O thread body
  void Pump();           // drain outbox to the fd (I/O thread)
  long PumpTimed();
  long WriteMeasured(int fd, const std::uint8_t* data, std::size_t size);
  void BeginWriteWork();
  void ReportWriteWork() const;
  void ClearTimed();
  struct TimedFrame {
    Message msg;
    TimedFinalize finalize;
    TimedSent sent;
    std::vector<std::uint8_t> bytes;
    std::size_t offset = 0;
    std::int64_t stamp_ns = 0;
  };
  std::mutex timed_mu_;
  std::deque<TimedFrame> timed_queue_;  // bounded to 16 uncommitted heartbeats
  std::unique_ptr<TimedFrame> timed_active_;  // I/O thread only
  std::atomic<std::size_t> timed_pending_{0};
  // Stall bookkeeping after each Pump: `accepted` is the bytes the fd took
  // this pass. With bytes pending and none accepted for stall_ns_ the link is
  // STALLED (a serial gadget nobody reads, a peer gone silent): Send then
  // drops bulk + decimatable frames at the door so the CPU stops framing
  // data whose stale backlog is worthless to a recovering reader. Everything
  // else — control streams and one-shot data like ButtonEvent — still
  // enqueues into the bounded control outbox: control is the probe that
  // detects the reader coming back, and the events must survive the stall to
  // be delivered on recovery. When the gate lifts, the bulk backlog is
  // flushed for a clean keyframe re-sync.
  void UpdateStallState(long accepted);
  void ReportDrop(std::optional<OutboxDrop> event, bool cleanup);
  void ReportPendingDrop();
  bool ReadInbound(int fd);  // read+decode; returns true if the thread should exit
  void Wake();           // poke the I/O thread (from Send/Stop)
  SendResult EnqueueReliable(const Message& msg);  // reliable_send_mu_ held
  void AdoptFd(int fd);  // O_NONBLOCK-or-close a freshly opened fd into fd_

  int fd_ = -1;                    // I/O-thread-owned after Start
  std::uint64_t diagnostic_link_id_ = 0;  // assigned before Start
  std::uint64_t open_generation_ = 0;     // I/O writes under reliable mutex
  DropObserver drop_observer_;           // assigned before Start
  // Control, finite responses, then video; switch only at COBS-frame boundaries.
  FramedOutbox ctrl_outbox_;       // non-bulk: control/sensor; near-lossless
  FramedOutbox reliable_outbox_{WritePolicy::lossless()};
  FramedOutbox outbox_;            // bulk: camera video; lossy backpressure
  // Serializes reliable admission with link death/reopen; fd_ itself stays
  // I/O-thread-owned and is never inspected by a producer.
  mutable std::mutex reliable_send_mu_;
  bool reliable_link_up_ = false;
  std::atomic<bool> bulk_flush_{false};     // shed queued video at a frame boundary
  std::atomic<bool> link_stalled_{false};   // set by I/O thread, read in Send
  std::atomic<std::uint64_t> door_dropped_{0};  // refused at the stalled gate
  // Bytes the fd has ACCEPTED, ever. The one signal that a peer is really
  // reading: queue depth is not, because a bounded outbox evicting its own
  // backlog lowers pending with nobody on the other end (see
  // SerialWatchdog::tick, which was fooled by exactly that).
  std::atomic<std::uint64_t> accepted_total_{0};
  // Congestion tier between healthy and stalled (see Send's keyframes-only
  // gate). This ONE atomic is the whole latch: 0 = healthy, otherwise the
  // deadline after which the next keyframe resumes full rate. Armed/extended
  // by the I/O thread per eviction; lifted in Send by CAS on the exact value
  // it validated, so a lift can never clobber a concurrent re-arm and a
  // single relaxed load is always self-consistent (no dependent pair).
  std::atomic<std::int64_t> degrade_hold_until_ns_{0};
  std::atomic<std::uint64_t> degrade_dropped_{0};
  std::uint64_t evictions_seen_ = 0;        // I/O-thread-private
  std::int64_t last_progress_ns_ = 0;       // I/O-thread-private
  const std::int64_t stall_ns_;             // see kDefaultStallNs
  const std::int64_t degrade_hold_ns_;      // see kDefaultDegradeHoldNs
  // This client's filter; null = deliver everything. Guarded by the bus dispatch
  // serialization, like decim_grid_us_ below.
  std::shared_ptr<const ResolvedStreamPolicy> policy_;
  // The rule for `stream_id` in an arbitrary table, or null when nothing
  // restricts it. Takes the table because SetStreamPolicy has to consult the
  // incoming one alongside the installed one.
  static const StreamRule* RuleIn(const ResolvedStreamPolicy* policy,
                                  std::uint32_t stream_id) {
    if (policy == nullptr) return nullptr;
    const auto it = policy->find(stream_id);
    return it == policy->end() ? nullptr : &it->second;
  }
  const StreamRule* RuleFor(std::uint32_t stream_id) const {
    return RuleIn(policy_.get(), stream_id);
  }
  // Per rate-capped stream: the earliest CAPTURE time (us) that may pass next —
  // a grid, not a last-seen stamp — plus which clock this stream established on
  // its first message. See PassesRateGate for why each of those is load-bearing.
  // Touched only from Send/SendBatch and SetStreamPolicy, which the bus
  // serializes under its dispatch mutex (every send path — Publish, Relay,
  // ReplyTo — takes it), so this needs no lock of its own. Bounded by the number
  // of channels a rule matched.
  struct RateGate {
    std::int64_t grid_us = 0;
    bool capture_timed = false;  // set from the stream's first message
    bool mixed_warned = false;   // one complaint per stream, not per message
  };
  std::unordered_map<std::uint32_t, RateGate> decim_grid_us_;
  // Shared body of Send/SendBatch: every gate plus the framing and enqueue, but
  // NOT the wake — the caller owns that, which is the whole difference between
  // them. Returns whether the message actually entered an outbox. `stalled` is a
  // per-GROUP snapshot: a link that recovers mid-batch still sheds the rest of
  // that batch's shed-safe frames, which is one tick of staleness at worst.
  bool EnqueueOne(const Message& msg, bool stalled);
  // The rate gate. Advances decim_grid_us_[stream_id]; call only under the same
  // serialization as Send.
  bool PassesRateGate(const Message& msg, std::int64_t min_gap_us);
  std::int64_t reopen_backoff_ns_ = 0;
  std::int64_t next_reopen_ns_ = 0;
  std::vector<std::uint8_t> rx_buf_;
  WakeFd wake_;
  std::thread thread_;
  std::atomic<bool> stop_{false};
  InboundFn on_inbound_;
  ClosedFn on_closed_;
  // A fixed link dies once, but two paths can notice — a read EOF and a write
  // failure. One helper so a third can't forget the latch.
  void ReportClosedOnce();
  bool closed_reported_ = false;
  // Only the I/O owner writes or reports these. Reset per Loop, not per
  // reopen. No live getter or lock: final output precedes the owner's exit.
  struct IoWriteWork {
    OperationStats operation;
    std::uint64_t partial_returns = 0, zero_returns = 0, fatal_returns = 0;
    std::uint64_t begin_ns = 0, open_at_start = 0;
    bool begin_known = false;
  } io_write_;
};

}  // namespace visio_schema::transport
