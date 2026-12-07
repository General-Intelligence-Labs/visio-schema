#pragma once

#include <cstddef>
#include <cstdint>
#include <optional>

namespace visio_schema::transport {

// First policy drop since the preceding TakeDrop(). Queue values describe
// that operation, before the incoming frame is appended. Not resident memory.
struct OutboxDrop {
  enum class Reason { Depth, Bytes, Age, Rejected };
  Reason reason = Reason::Depth;
  std::int64_t mono_us = 0;
  std::uint64_t first_drop = 0;
  std::uint64_t count = 0;
  std::uint64_t dropped_at_take = 0;
  std::size_t frames_before = 0;
  std::size_t bytes_before = 0;
  std::size_t frames_after = 0;
  std::size_t bytes_after = 0;
  std::size_t incoming_bytes = 0;
  bool has_incoming = false;
};

struct DropNotice {
  // Assigned by the owning bus before Start; zero for a standalone endpoint.
  std::uint64_t link_id = 0;
  // Consumer's fd generation, not the drop's. Max means exhausted/unknown.
  std::uint64_t open_at_read = 0;
  bool cleanup = false;
  // A concurrent producer can advance Dropped after the original I/O read.
  // Preserve that original state-machine read; an unavailable slot is unknown.
  std::optional<OutboxDrop> drop;
  // Borrowed only during this synchronous I/O-thread observer call. Never
  // close, duplicate, configure, retain or pass it to another thread. The
  // observer must not re-enter the endpoint lifecycle (including Stop).
  // Cleanup notices never lend an fd, even before the old fd is closed.
  int borrowed_fd_at_read = -1;
};

}  // namespace visio_schema::transport
