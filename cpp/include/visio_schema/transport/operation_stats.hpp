// Owner-serialized work counters. Inclusive scopes must not be added together.
#pragma once

#include <time.h>

#include <cerrno>
#include <cstdint>
#include <limits>

namespace visio_schema::transport {

struct OperationStats {
  std::uint64_t calls = 0;
  std::uint64_t requested_bytes = 0;
  std::uint64_t completed_bytes = 0;
  std::uint64_t wall_ns = 0;
  std::uint64_t cpu_ns = 0;
  std::uint64_t in_flight = 0;
  bool valid = true;

  void Add(std::uint64_t& total, std::uint64_t value) noexcept {
    if (value > std::numeric_limits<std::uint64_t>::max() - total) {
      total = std::numeric_limits<std::uint64_t>::max();
      valid = false;
    } else {
      total += value;
    }
  }

  void Merge(const OperationStats& other) noexcept {
    valid = valid && other.valid && other.in_flight == 0;
    Add(calls, other.calls);
    Add(requested_bytes, other.requested_bytes);
    Add(completed_bytes, other.completed_bytes);
    Add(wall_ns, other.wall_ns);
    Add(cpu_ns, other.cpu_ns);
  }
};

struct OperationStamp {
  std::uint64_t wall_ns = 0, cpu_ns = 0;
  bool valid = false;
};

inline bool ReadOperationClock(clockid_t clock, std::uint64_t& ns) noexcept {
  const int saved_errno = errno;
  timespec time{};
  const int result = ::clock_gettime(clock, &time);
  errno = saved_errno;
  constexpr auto maximum = std::numeric_limits<std::uint64_t>::max();
  if (result != 0 || time.tv_sec < 0 || time.tv_nsec < 0 ||
      time.tv_nsec >= 1'000'000'000 ||
      static_cast<std::uint64_t>(time.tv_sec) >
          (maximum - time.tv_nsec) / 1'000'000'000)
    return false;
  ns = static_cast<std::uint64_t>(time.tv_sec) * 1'000'000'000 +
       static_cast<std::uint64_t>(time.tv_nsec);
  return true;
}

inline OperationStamp ReadOperationStamp() noexcept {
  OperationStamp stamp;
  const bool wall = ReadOperationClock(CLOCK_MONOTONIC, stamp.wall_ns);
  const bool cpu = ReadOperationClock(CLOCK_THREAD_CPUTIME_ID, stamp.cpu_ns);
  stamp.valid = wall && cpu;
  return stamp;
}

// Construction/destruction use the owner's existing serialization. A caller
// may capture begin before acquiring that lock to include its admission wait.
// Each clock read preserves the errno current at that read, not the entry
// errno: a measured operation's own error must survive the ending clocks.
class OperationScope {
 public:
  OperationScope(OperationStats& stats, std::uint64_t requested,
                 OperationStamp begin = ReadOperationStamp()) noexcept
      : stats_(stats), begin_(begin), requested_(requested) {
    counted_ = stats_.in_flight != std::numeric_limits<std::uint64_t>::max();
    stats_.Add(stats_.in_flight, 1);
  }
  OperationScope(const OperationScope&) = delete;
  OperationScope& operator=(const OperationScope&) = delete;
  ~OperationScope() noexcept {
    const auto end = ReadOperationStamp();
    if (counted_) --stats_.in_flight;
    stats_.Add(stats_.calls, 1);
    stats_.Add(stats_.requested_bytes, requested_);
    stats_.Add(stats_.completed_bytes, completed_);
    if (!begin_.valid || !end.valid || end.wall_ns < begin_.wall_ns ||
        end.cpu_ns < begin_.cpu_ns) {
      stats_.valid = false;
      return;
    }
    stats_.Add(stats_.wall_ns, end.wall_ns - begin_.wall_ns);
    stats_.Add(stats_.cpu_ns, end.cpu_ns - begin_.cpu_ns);
  }

  void Completed(std::uint64_t bytes) noexcept { completed_ = bytes; }

 private:
  OperationStats& stats_;
  const OperationStamp begin_;
  const std::uint64_t requested_;
  std::uint64_t completed_ = 0;
  bool counted_ = false;
};

}  // namespace visio_schema::transport
