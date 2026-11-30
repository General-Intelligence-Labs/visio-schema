#include <gtest/gtest.h>

#include <cerrno>
#include <limits>

#include "visio_schema/mcap/operation_stats.hpp"

namespace {
using namespace visio_schema::mcap;

TEST(OperationStats, PreservesCurrentErrno) {
  OperationStats stats;
  errno = EBUSY;
  {
    OperationScope work(stats, 13);
    EXPECT_EQ(errno, EBUSY);
    work.Completed(7);
    errno = ENOSPC;  // The operation's error replaces its entry errno.
  }
  EXPECT_EQ(errno, ENOSPC);
  EXPECT_TRUE(stats.valid);
  EXPECT_EQ(stats.calls, 1u);
  EXPECT_EQ(stats.requested_bytes, 13u);
  EXPECT_EQ(stats.completed_bytes, 7u);
  EXPECT_EQ(stats.in_flight, 0u);
}

TEST(OperationStats, InvalidClockDoesNotWrap) {
  for (const auto begin :
       {OperationStamp{}, OperationStamp{UINT64_MAX, UINT64_MAX, true}}) {
    OperationStats stats;
    {
      OperationScope work(stats, 5, begin);
    }
    EXPECT_FALSE(stats.valid);
    EXPECT_EQ(stats.calls, 1u);
    EXPECT_EQ(stats.requested_bytes, 5u);
    EXPECT_EQ(stats.wall_ns, 0u);
    EXPECT_EQ(stats.cpu_ns, 0u);
  }
}

TEST(OperationStats, OverflowIsExplicit) {
  OperationStats stats;
  stats.calls = UINT64_MAX;
  {
    OperationScope work(stats, 0);
  }
  EXPECT_FALSE(stats.valid);
  EXPECT_EQ(stats.calls, UINT64_MAX);
  OperationStats other;
  other.requested_bytes = UINT64_MAX;
  OperationStats total;
  total.Merge(other);
  other.requested_bytes = 1;
  total.Merge(other);
  EXPECT_FALSE(total.valid);
  EXPECT_EQ(total.requested_bytes, UINT64_MAX);
}
}  // namespace
