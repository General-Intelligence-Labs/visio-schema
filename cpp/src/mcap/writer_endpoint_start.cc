#include <stdexcept>
#include <system_error>

#include "visio_schema/mcap/writer_endpoint.hpp"

namespace visio_schema::mcap {

McapWriterEndpoint::~McapWriterEndpoint() { Stop(); }

void McapWriterEndpoint::Start(InboundFn /*on_inbound*/,
                               ClosedFn /*on_closed*/) {
  std::lock_guard<std::mutex> serial(stop_mu_);
  std::lock_guard<std::mutex> lk(mu_);
  SpawnWorker(false);
}

void McapWriterEndpoint::PrepareStart() {
  std::lock_guard<std::mutex> serial(stop_mu_);
  std::lock_guard<std::mutex> lk(mu_);
  SpawnWorker(true);
}

void McapWriterEndpoint::SpawnWorker(bool deferred) {
  if (stop_) return;
  if (thread_.joinable()) {
    if (deferred && !deferred_start_)
      throw std::logic_error("cannot prepare a running writer");
    return;
  }
  const bool previous = deferred_start_;
  deferred_start_ = deferred;
  try {
    thread_ = std::thread([this] { WriterLoop(); });
  } catch (...) {
    deferred_start_ = previous;
    throw;
  }
}

void McapWriterEndpoint::ActivatePrepared() {
  {
    std::lock_guard<std::mutex> lk(mu_);
    deferred_start_ = false;
  }
  cv_.notify_one();
}

void McapWriterEndpoint::ArmStart(wire::SyncPoint target,
                                  std::chrono::milliseconds wait) {
  std::lock_guard<std::mutex> lk(mu_);
  // StopFor joins without mu_. Once stop_ is set, never inspect thread_:
  // its join may be changing that object on the stopping thread.
  if (stop_ || (thread_.joinable() && !deferred_start_))
    throw std::logic_error("recording target requires a prepared writer");
  writer_->ArmStart(target, wait);
}

void McapWriterEndpoint::Stop() { StopFor(std::chrono::milliseconds::max()); }

bool McapWriterEndpoint::finalized() const {
  std::lock_guard<std::mutex> lk(mu_);
  return finalized_;
}

bool McapWriterEndpoint::StopFor(std::chrono::milliseconds timeout) {
  std::unique_lock<std::mutex> serial(stop_mu_);
  std::unique_lock<std::mutex> lk(mu_);
  stop_ = true;
  start_cv_.notify_all();
  cv_.notify_all();
  // A prepared writer can be abandoned before Start(). Its close still belongs
  // to the same I/O owner and must obey the caller's completion budget.
  if (!finalized_ && !finalizing_inline_ && !thread_.joinable()) {
    try {
      thread_ = std::thread([this] { WriterLoop(); });
    } catch (const std::system_error&) {
      NoteFailure("unable to start finalization worker");
      if (timeout != std::chrono::milliseconds::max()) return false;
      // Destructor/indefinite stop must not create another failing thread or
      // throw through noexcept. No I/O owner exists in this branch.
      finalizing_inline_ = true;
      NoteDrop(queue_.size());
      serial.unlock();
      while (!queue_.empty()) {
        const auto bytes = queue_.front().size;
        ReleaseFront(queue_, lk);
        queue_bytes_ -= bytes;
      }
      lk.unlock();
      Finalize();
      return true;
    }
  }
  serial.unlock();
  if (timeout == std::chrono::milliseconds::max())
    stopped_cv_.wait(lk, [this] { return finalized_; });
  else if (!stopped_cv_.wait_for(lk, timeout, [this] { return finalized_; }))
    return false;
  lk.unlock();
  serial.lock();
  if (thread_.joinable()) thread_.join();
  return true;
}

void McapWriterEndpoint::Finalize() noexcept {
  OperationStats close;
  try {
    OperationScope measured(close, 0);
    writer_->Close();
  } catch (...) {
    NoteFailure("finalize failed");
  }
  {
    std::lock_guard<std::mutex> lk(mu_);
    close_work_.Merge(close);
    finalized_ = true;
  }
  stopped_cv_.notify_all();
}

bool McapWriterEndpoint::WaitForStart(std::chrono::milliseconds timeout) {
  std::unique_lock<std::mutex> lock(mu_);
  start_cv_.wait_for(lock, timeout, [this] {
    return stop_ || write_failed() ||
           writer_->start_status() != McapWriter::StartStatus::Waiting;
  });
  return !stop_ && !write_failed() &&
         writer_->start_status() == McapWriter::StartStatus::Ready;
}

}  // namespace visio_schema::mcap
