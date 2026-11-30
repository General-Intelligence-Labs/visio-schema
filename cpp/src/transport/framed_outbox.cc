#include "visio_schema/transport/framed_outbox.hpp"

#include <chrono>

namespace visio_schema::transport {

std::int64_t FramedOutbox::SteadyNowUs() {
  return std::chrono::duration_cast<std::chrono::microseconds>(
             std::chrono::steady_clock::now().time_since_epoch())
      .count();
}

FramedOutbox::FramedOutbox(WritePolicy policy, NowFn now)
    : policy_(policy), now_(std::move(now)) {
  if (policy.drain == WritePolicy::DrainMode::BatchAll) batch_.emplace();
}

bool FramedOutbox::Enqueue(SharedFrame frame, bool keyframe) {
  if (!frame) return false;
  const std::size_t len = frame->size();
  const std::int64_t enqueue_us = now_();
  std::lock_guard<std::mutex> lk(mu_);
  const std::size_t before = queue_.size();
  const std::size_t bytes_before = queue_bytes_;
  if (!ApplyDropBound(policy_, queue_, queue_bytes_, len,
                      [](const Entry& e) { return e.data->size(); })) {
    dropped_.fetch_add(1, std::memory_order_relaxed);  // DropOnFail: rejected
    RecordDrop(OutboxDrop::Reason::Rejected, before, bytes_before, 1, len);
    return false;
  }
  if (const std::size_t evicted = before - queue_.size()) {
    dropped_.fetch_add(evicted, std::memory_order_relaxed);  // evicted-oldest
    const auto reason = policy_.drop == WritePolicy::DropMode::StaleEviction
                            ? OutboxDrop::Reason::Bytes
                            : OutboxDrop::Reason::Depth;
    RecordDrop(reason, before, bytes_before, evicted, len);
  }
  queue_.push_back({std::move(frame), enqueue_us, keyframe});
  queue_bytes_ += len;
  return true;
}

bool FramedOutbox::Enqueue(const std::uint8_t* frame, std::size_t len,
                           bool keyframe) {
  return Enqueue(std::make_shared<const std::vector<std::uint8_t>>(
                     frame, frame + len),
                 keyframe);
}

bool FramedOutbox::TryEnqueue(SharedFrame frame, std::size_t queued_byte_limit) {
  if (!frame || frame->empty() || frame->size() > queued_byte_limit) return false;
  const auto enqueue_us = now_();
  std::lock_guard<std::mutex> lk(mu_);
  if (queue_bytes_ > queued_byte_limit - frame->size()) return false;
  queue_bytes_ += frame->size();
  queue_.push_back({std::move(frame), enqueue_us, false});
  return true;
}

void FramedOutbox::DiscardQueued() {
  std::lock_guard<std::mutex> lk(mu_);
  queue_.clear();
  queue_bytes_ = 0;
}

// Three-phase drain (see header + umi_channel.hpp). The blocking WriteFn runs
// OUTSIDE mu_; only phase 2/3 (touching queue_) hold the lock. Eviction may only
// touch the uncommitted queue_; in_flight_ is already on the wire.
bool FramedOutbox::Drain(const WriteFn& wr, bool one_frame) {
  // Phase 1: finish what's in-flight (drainer-private; no lock). Committed bytes.
  if (in_flight_off_ < in_flight_size()) {
    const long r = wr(in_flight_->data() + in_flight_off_,
                      in_flight_->size() - in_flight_off_);
    if (r < 0) return false;  // link dead
    in_flight_off_ += static_cast<std::size_t>(r);
    committed_pending_.store(in_flight_size() - in_flight_off_,
                             std::memory_order_relaxed);
    if (in_flight_off_ < in_flight_size()) return true;  // partial/EAGAIN
    in_flight_.reset();
    in_flight_off_ = 0;
    if (one_frame) return true;  // let the endpoint re-check control priority
  }

  // Age-evict and transfer ownership under the queue lock. If an
  // allocation to coalesce a committed batch threw, resume it first.
  if (!batch_ || batch_->empty()) {
    std::lock_guard<std::mutex> lk(mu_);
    if (policy_.drop == WritePolicy::DropMode::StaleEviction &&
        policy_.max_age.count() > 0) {
      const std::int64_t now_us = now_();
      const std::int64_t max_age_us = policy_.max_age.count();
      // Evict stale frames, but keep small control frames (< protect_below_bytes)
      // even when stale — on a leg flooded with bulk video they age out behind it,
      // yet the host still needs them (command results, OTA status, DeviceInfo).
      // With protect_below_bytes==0 this is the original front-run shed: frames
      // are FIFO/time-ordered, so the stale run is contiguous at the front.
      for (auto it = queue_.begin(); it != queue_.end();) {
        if ((now_us - it->enqueue_us) <= max_age_us) {
          ++it;
        } else if (it->keyframe) {
          // Never evict a sync point. Shedding stale P-frames bounds latency and
          // costs a few frames; shedding the keyframe they reference costs the
          // decoder its whole GOP — it renders NOTHING until the next one, which
          // is what showed up as a camera staying black for seconds after a
          // viewer joined. Keep it and let the stale run around it go.
          ++it;
        } else if (policy_.protect_below_bytes > 0 &&
                   it->data->size() < policy_.protect_below_bytes) {
          ++it;  // keep this stale-but-small control frame
        } else {
          const auto frames_before = queue_.size();
          const auto bytes_before = queue_bytes_;
          queue_bytes_ -= it->data->size();
          it = queue_.erase(it);
          // Count it. Age eviction used to drop frames without touching
          // dropped_, so a leg shedding hard still reported shed=0 and the only
          // symptom was a viewer quietly missing frames — the counter has to see
          // every drop or it is worse than no counter at all.
          dropped_.fetch_add(1, std::memory_order_relaxed);
          RecordDrop(OutboxDrop::Reason::Age, frames_before, bytes_before,
                     1, std::nullopt);
        }
      }
    }
    if (queue_.empty()) return true;
    if (batch_ && queue_.size() > 1) {
      batch_->swap(queue_);
      batch_bytes_ = queue_bytes_;
      committed_pending_.store(batch_bytes_, std::memory_order_relaxed);
      queue_bytes_ = 0;
    } else {
      in_flight_ = std::move(queue_.front().data);
      queue_bytes_ -= in_flight_->size();
      queue_.pop_front();
      committed_pending_.store(in_flight_->size(), std::memory_order_relaxed);
    }
  }

  if (batch_ && !batch_->empty()) CoalesceBatch();

  // Trailing best-effort write (no lock; in_flight_ is drainer-private now).
  if (in_flight_off_ < in_flight_size()) {
    const long r = wr(in_flight_->data() + in_flight_off_,
                      in_flight_->size() - in_flight_off_);
    if (r < 0) return false;
    in_flight_off_ += static_cast<std::size_t>(r);
    committed_pending_.store(in_flight_size() - in_flight_off_,
                             std::memory_order_relaxed);
    if (in_flight_off_ == in_flight_size()) {
      in_flight_.reset();
      in_flight_off_ = 0;
    }
  }
  return true;
}

void FramedOutbox::CoalesceBatch() {
  auto bytes = std::make_shared<std::vector<std::uint8_t>>();
  bytes->reserve(batch_bytes_);
  while (!batch_->empty()) {
    const auto& frame = *batch_->front().data;
    bytes->insert(bytes->end(), frame.begin(), frame.end());
    batch_->pop_front();
  }
  in_flight_ = std::move(bytes);
  batch_bytes_ = 0;
}

void FramedOutbox::RecordDrop(OutboxDrop::Reason reason,
                             std::size_t frames_before,
                             std::size_t bytes_before, std::size_t count,
                             std::optional<std::size_t> incoming) {
  if (first_drop_) return;
  OutboxDrop event;
  event.reason = reason;
  event.mono_us = now_();
  event.first_drop = dropped_.load(std::memory_order_relaxed) - count + 1;
  event.count = count;
  event.frames_before = frames_before;
  event.bytes_before = bytes_before;
  event.frames_after = queue_.size();
  event.bytes_after = queue_bytes_;
  event.has_incoming = incoming.has_value();
  event.incoming_bytes = incoming.value_or(0);
  first_drop_ = event;
}

std::optional<OutboxDrop> FramedOutbox::TakeDrop() {
  std::lock_guard<std::mutex> lock(mu_);
  auto event = first_drop_;
  if (event) event->dropped_at_take = dropped_.load(std::memory_order_relaxed);
  first_drop_.reset();
  return event;
}

void FramedOutbox::Clear() {
  {
    std::lock_guard<std::mutex> lk(mu_);
    queue_.clear();
    queue_bytes_ = 0;
  }
  if (batch_) batch_->clear();
  batch_bytes_ = 0;
  in_flight_.reset();
  in_flight_off_ = 0;
  committed_pending_.store(0, std::memory_order_relaxed);
}

}  // namespace visio_schema::transport
