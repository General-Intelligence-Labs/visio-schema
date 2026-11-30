// Preserve the existing MCAP source names for the shared checked counters.
// All consumers must rebuild: the actual type's namespace is now transport.
#pragma once

#include "visio_schema/transport/operation_stats.hpp"

namespace visio_schema::mcap {
using transport::OperationScope;
using transport::OperationStamp;
using transport::OperationStats;
using transport::ReadOperationClock;
using transport::ReadOperationStamp;
}  // namespace visio_schema::mcap
