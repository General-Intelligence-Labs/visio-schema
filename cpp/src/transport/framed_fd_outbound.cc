#include <limits>
#include <cerrno>
#if defined(__linux__)
#include <sys/syscall.h>
#include <unistd.h>
#endif
#include <utility>

#include "visio_schema/log.hpp"
#include "visio_schema/transport/framed_fd.hpp"
#include "visio_schema/transport/framing.hpp"
#include "visio_schema/transport/link.hpp"
#include "visio_schema/wire/time.hpp"

namespace visio_schema::transport {

void FramedFdEndpoint::BeginWriteWork() {
  io_write_ = {};
  io_write_.open_at_start = open_generation_;
  io_write_.begin_known =
      ReadOperationClock(CLOCK_MONOTONIC, io_write_.begin_ns);
}

long FramedFdEndpoint::WriteMeasured(int fd, const std::uint8_t* data,
                                     std::size_t size) {
  long result;
  {
    OperationScope measured(io_write_.operation, size);
    result = WriteSome(fd, data, size);
    if (result > 0) measured.Completed(static_cast<std::uint64_t>(result));
  }
  auto& work = io_write_.operation;
  if (result < 0)
    work.Add(io_write_.fatal_returns, 1);
  else if (result == 0)
    work.Add(io_write_.zero_returns, 1);
  else if (static_cast<std::size_t>(result) < size)
    work.Add(io_write_.partial_returns, 1);
  return result;
}

void FramedFdEndpoint::ReportWriteWork() const {
  using ull = unsigned long long;
  const int saved_errno = errno;
  std::uint64_t end_ns = 0;
  const bool end_known = ReadOperationClock(CLOCK_MONOTONIC, end_ns);
#if defined(__linux__)
  const long tid = ::syscall(SYS_gettid);
  const int tid_error = tid > 0 ? 0 : errno;
#else
  const long tid = -1;
  const int tid_error = ENOTSUP;
#endif
  const auto thread = tid > 0 ? static_cast<ull>(tid) : 0;
  const auto link = static_cast<ull>(diagnostic_link_id_);
  // Exactly two final rows per normally exiting I/O run. Every WriteSome
  // call is counted; this caller bound bypasses a second format-site limit.
  // Missing final rows (still alive, killed, exception) are not measured zero.
  log::WriteSampled(
      log::Severity::kInfo,
      "[LEDGER] io_write kind=header link=%llu link_known=%d "
      "tid=%llu tid_known=%d tid_error=%d open_at_start=%llu "
      "open_at_read=%llu begin_ns=%llu end_ns=%llu range_clocks=%u "
      "scope=io_run_including_reopens",
      link, diagnostic_link_id_ != 0, thread, tid > 0, tid_error,
      static_cast<ull>(io_write_.open_at_start),
      static_cast<ull>(open_generation_), static_cast<ull>(io_write_.begin_ns),
      static_cast<ull>(end_ns),
      unsigned(io_write_.begin_known) | (unsigned(end_known) << 1));
  const auto& work = io_write_.operation;
  log::WriteSampled(
      log::Severity::kInfo,
      "[LEDGER] io_write kind=work link=%llu tid=%llu op=write_some "
      "measured=1 valid=%d complete=1 in_flight=%llu calls=%llu "
      "requested_bytes=%llu completed_bytes=%llu partial_returns=%llu "
      "zero_returns=%llu fatal_returns=%llu wall_ns=%llu cpu_ns=%llu "
      "byte_scope=framed_input_attempts_fd_acceptance "
      "scope=io_run_including_reopens inclusive=1",
      link, thread, work.valid, static_cast<ull>(work.in_flight),
      static_cast<ull>(work.calls), static_cast<ull>(work.requested_bytes),
      static_cast<ull>(work.completed_bytes),
      static_cast<ull>(io_write_.partial_returns),
      static_cast<ull>(io_write_.zero_returns),
      static_cast<ull>(io_write_.fatal_returns), static_cast<ull>(work.wall_ns),
      static_cast<ull>(work.cpu_ns));
  errno = saved_errno;
}

void FramedFdEndpoint::SetDropObserver(std::uint64_t link_id,
                                       DropObserver observer) {
  diagnostic_link_id_ = link_id;
  drop_observer_ = std::move(observer);
}

void FramedFdEndpoint::ReportDrop(std::optional<OutboxDrop> event,
                                  bool cleanup) {
  using ull = unsigned long long;
  const DropNotice notice{diagnostic_link_id_, open_generation_, cleanup,
                          std::move(event)};
  log::WriteSampled(
      log::Severity::kWarning,
      "visio-schema: outbox_drop link=%llu open_at_read=%llu cleanup=%d "
      "event_known=%d",
      static_cast<ull>(notice.link_id), static_cast<ull>(notice.open_at_read),
      notice.cleanup, notice.drop.has_value());
  if (notice.drop) {
    const auto& e = *notice.drop;
    const char* reason = "depth";
    if (e.reason == OutboxDrop::Reason::Bytes) reason = "bytes";
    if (e.reason == OutboxDrop::Reason::Age) reason = "age";
    if (e.reason == OutboxDrop::Reason::Rejected) reason = "rejected";
    log::WriteSampled(
        log::Severity::kWarning,
        "visio-schema: outbox_drop link=%llu drop_us=%lld reason=%s "
        "first_drop=%llu first_count=%llu dropped_at_take=%llu "
        "frames_before=%zu bytes_before=%zu frames_after=%zu "
        "bytes_after=%zu has_incoming=%d incoming_bytes=%zu "
        "scope=queued_framed_bytes rss=unknown",
        static_cast<ull>(notice.link_id), static_cast<long long>(e.mono_us),
        reason, static_cast<ull>(e.first_drop), static_cast<ull>(e.count),
        static_cast<ull>(e.dropped_at_take), e.frames_before, e.bytes_before,
        e.frames_after, e.bytes_after, e.has_incoming, e.incoming_bytes);
  }
  if (drop_observer_) drop_observer_(notice);
}

void FramedFdEndpoint::ReportPendingDrop() {
  auto event = outbox_.TakeDrop();
  if (event) ReportDrop(std::move(event), true);
}

void FramedFdEndpoint::SendTimed(Message msg, TimedFinalize finalize,
                                 TimedSent sent) {
  {
    std::lock_guard<std::mutex> lock(timed_mu_);
    if (timed_queue_.size() >= 16) {
      timed_queue_.pop_front();
      timed_pending_.fetch_sub(1, std::memory_order_relaxed);
    }
    timed_queue_.push_back(
        {std::move(msg), std::move(finalize), std::move(sent), {}, 0, 0});
    timed_pending_.fetch_add(1, std::memory_order_relaxed);
  }
  Wake();
}

void FramedFdEndpoint::ClearTimed() {
  std::lock_guard<std::mutex> lock(timed_mu_);
  timed_queue_.clear();
  timed_active_.reset();
  timed_pending_.store(0, std::memory_order_relaxed);
}

long FramedFdEndpoint::PumpTimed() {
  if (!timed_active_) {
    std::lock_guard<std::mutex> lock(timed_mu_);
    if (timed_queue_.empty()) return 0;
    timed_active_ =
        std::make_unique<TimedFrame>(std::move(timed_queue_.front()));
    timed_queue_.pop_front();
  }
  auto& f = *timed_active_;
  if (f.offset == 0) {
    f.stamp_ns = MonotonicNs();
    f.finalize(f.msg, f.stamp_ns);
    f.msg.framed.reset();
    f.bytes = EncodeFramed(f.msg);
  }
  const long n =
      WriteMeasured(fd_, f.bytes.data() + f.offset, f.bytes.size() - f.offset);
  if (n <= 0) return n;  // zero-byte retry must get a fresh timestamp
  if (f.offset == 0 && f.sent) f.sent(f.stamp_ns);
  f.offset += static_cast<std::size_t>(n);
  if (f.offset == f.bytes.size()) {
    timed_active_.reset();
    timed_pending_.fetch_sub(1, std::memory_order_relaxed);
  }
  return n;
}

Endpoint::SendResult FramedFdEndpoint::TrySendReliable(const Message& msg) {
  std::lock_guard<std::mutex> lk(reliable_send_mu_);
  if (stop_.load() || !reliable_link_up_) return SendResult::Closed;
  return EnqueueReliable(msg);
}

std::uint64_t FramedFdEndpoint::ReliableGeneration() const {
  std::lock_guard<std::mutex> lock(reliable_send_mu_);
  if (stop_.load() || !reliable_link_up_ ||
      open_generation_ == std::numeric_limits<std::uint64_t>::max())
    return 0;
  return open_generation_;
}

Endpoint::SendResult FramedFdEndpoint::TrySendReliableAt(
    std::uint64_t expected, const Message& msg) {
  std::lock_guard<std::mutex> lock(reliable_send_mu_);
  if (stop_.load() || !reliable_link_up_ || expected == 0 ||
      expected == std::numeric_limits<std::uint64_t>::max() ||
      expected != open_generation_)
    return SendResult::Closed;
  return EnqueueReliable(msg);
}

Endpoint::SendResult FramedFdEndpoint::EnqueueReliable(const Message& msg) {
  if (!msg.framed) {
    msg.framed =
        std::make_shared<const std::vector<std::uint8_t>>(EncodeFramed(msg));
  }
  if (msg.framed->size() > kReliableQueueBytes) return SendResult::Unsupported;
  if (!reliable_outbox_.TryEnqueue(msg.framed, kReliableQueueBytes))
    return SendResult::Backpressure;
  Wake();
  return SendResult::Accepted;
}

void FramedFdEndpoint::Pump() {
  // Release stale bulk even while another lane owns the wire. Explicit
  // video flushing retains precedence over policy expiry/drop accounting.
  if (!bulk_flush_.load(std::memory_order_relaxed)) outbox_.ExpireQueued();
  if (fd_ < 0) return;
  const int fd = fd_;
  long accepted = 0;  // bytes the fd took this pass — feeds stall detection
  struct WriteContext {
    FramedFdEndpoint* endpoint;
    int fd;
  } context{this, fd};
  // Two references preserve the original std::function small-buffer fit.
  const auto wr = [&context, &accepted](const std::uint8_t* p, std::size_t n) {
    const long r = context.endpoint->WriteMeasured(context.fd, p, n);
    if (r > 0) accepted += r;
    return r;
  };
  // Keep draining while the link keeps accepting. A OneAtATime Drain()
  // promotes exactly ONE frame, so a single Drain() per poll wakeup caps this
  // leg at one frame per wakeup. That is invisible on a fast link (writes
  // never EAGAIN, so poll returns immediately and the loop spins), but on a
  // real one it throttles the leg to the POLLOUT rate — and this device
  // publishes ~550 messages/s
  // (~60 video + ~467 IMU + audio), so the backlog grows, frames age past the
  // outbox's max_age and are evicted. Measured symptom: the kernel send queue
  // sat EMPTY in 94 of 100 samples while the viewer saw 0.4-0.6 s gaps and its
  // decoder lost sync — we simply weren't feeding the socket.
  //
  // Each iteration re-picks, so control frames still interleave at frame
  // boundaries; the loop stops the moment a write reports EAGAIN (bytes left
  // in flight) or nothing is pending. Bounded so a saturating producer can't
  // starve this thread's inbound reads.
  constexpr int kMaxFramesPerPump = 64;
  for (int i = 0; i < kMaxFramesPerPump; ++i) {
    // Finish committed bytes before flushing queued video. Consume the
    // request first so a new request during the flush stays pending.
    if (bulk_flush_.load(std::memory_order_relaxed) &&
        !outbox_.InFlightActive()) {
      bulk_flush_.store(false, std::memory_order_relaxed);
      outbox_.DiscardQueued();
    }
    // Once a timed frame starts, finish it before switching lanes. Otherwise
    // enter this lane only at a boundary in every existing outbox.
    if (timed_active_ ||
        (timed_pending_.load(std::memory_order_relaxed) != 0 &&
         !ctrl_outbox_.InFlightActive() &&
         !reliable_outbox_.InFlightActive() && !outbox_.InFlightActive())) {
      const long progress = PumpTimed();
      if (progress < 0) {
        MarkLinkDead();
        return;
      }
      accepted += progress;
      if (timed_active_) break;
      continue;
    }
    // Multiplex the two outboxes over the one fd WITHOUT splitting a frame: if
    // either has a frame mid-write (bytes already on the wire), finish exactly
    // that one — switching now would inject the other queue's bytes into a
    // half-written COBS frame and desync the reader. Only at a frame boundary
    // (neither in-flight) do we choose, and then control goes first so a reply
    // never waits behind the video backlog. The video outbox is OneAtATime, so
    // "finish the in-flight frame" is bounded to a single video frame.
    FramedOutbox* pick = &outbox_;
    if (ctrl_outbox_.InFlightActive())
      pick = &ctrl_outbox_;
    else if (reliable_outbox_.InFlightActive())
      pick = &reliable_outbox_;
    else if (!outbox_.InFlightActive()) {
      if (ctrl_outbox_.HasPending())
        pick = &ctrl_outbox_;
      else if (reliable_outbox_.HasPending())
        pick = &reliable_outbox_;
      else if (!outbox_.HasPending())
        break;
    }
    if (!pick->Drain(wr, pick != &ctrl_outbox_)) {
      MarkLinkDead();
      return;
    }
    // Bytes still in flight => the write hit EAGAIN; wait for the next POLLOUT
    // rather than spinning on a socket that isn't taking data.
    if (pick->InFlightActive()) break;
  }
  UpdateStallState(accepted);
}

void FramedFdEndpoint::UpdateStallState(long accepted) {
  const std::int64_t now_ns = MonotonicNs();
  if (accepted > 0) {
    accepted_total_.fetch_add(static_cast<std::uint64_t>(accepted),
                              std::memory_order_relaxed);
  }
  // Congestion latch (Send's keyframes-only gate): any NEW eviction from the
  // video outbox arms/extends the degrade hold. Eviction — not queue depth or
  // age — is the trigger, because transient CPU-starvation stalls routinely
  // age frames right up to the cap without loss (measured: ~1 s ages once a
  // second at 0% idle), while an eviction means the viewer's picture is
  // already breaking. Only outbox_ counts: control-queue drops say nothing
  // about video congestion.
  const std::uint64_t evicted = outbox_.Dropped();
  if (evicted != evictions_seen_) {
    evictions_seen_ = evicted;
    // Do not replace the original counter read with a later value from
    // TakeDrop: that would change when the congestion hold is extended.
    auto event = outbox_.TakeDrop();
    if (degrade_hold_until_ns_.exchange(now_ns + degrade_hold_ns_,
                                        std::memory_order_relaxed) == 0) {
      log::Write(
          log::Severity::kWarning,
          "visio-schema: link congested (video outbox evicting) — degrading "
          "to keyframes-only");
      ReportDrop(std::move(event), false);
    }
  }
  const bool pending = ctrl_outbox_.HasPending() ||
                       reliable_outbox_.HasPending() || outbox_.HasPending() ||
                       timed_pending_.load(std::memory_order_relaxed) != 0;
  if (accepted > 0 || !pending) {
    last_progress_ns_ = now_ns;
    if (link_stalled_.load(std::memory_order_relaxed) && accepted > 0) {
      link_stalled_.store(false, std::memory_order_relaxed);
      log::Write(
          log::Severity::kInfo,
          "visio-schema: link recovered (%llu frames door-dropped while "
          "stalled)",
          static_cast<unsigned long long>(
              door_dropped_.load(std::memory_order_relaxed)));
      // The reader is back. Whatever bulk survived queuing is stale; flush it
      // so the viewer re-syncs on the next keyframe instead of replaying a
      // dead backlog.
      RequestBulkFlush();
    }
    return;
  }
  if (last_progress_ns_ == 0) {
    last_progress_ns_ = now_ns;  // first pass with pending bytes: arm
  } else if (now_ns - last_progress_ns_ > stall_ns_ &&
             !link_stalled_.load(std::memory_order_relaxed)) {
    link_stalled_.store(true, std::memory_order_relaxed);
    log::Write(log::Severity::kWarning,
               "visio-schema: link stalled (no reader for %lld ms) — shedding "
               "bulk/decimatable",
               static_cast<long long>(stall_ns_ / 1'000'000));
  }
}

}  // namespace visio_schema::transport
