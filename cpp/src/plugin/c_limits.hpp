// c_limits.hpp - vph_limits (visio_plugin_host.h) and host.hpp's Limits, each
// into the other: the one place the C API copies them field by field.
#ifndef VISIO_SCHEMA_PLUGIN_C_LIMITS_HPP
#define VISIO_SCHEMA_PLUGIN_C_LIMITS_HPP

#include <cstddef>

#include "visio_schema/plugin/host.hpp"
#include "visio_schema/plugin/visio_plugin_host.h"

namespace visio_schema {
namespace plugin {

inline Limits LimitsFromC(const vph_limits& c) {
    Limits l;
    l.stack_kb = c.stack_kb;
    l.instructions_per_call = c.instructions_per_call;
    l.max_http_in_flight = c.max_http_in_flight;
    l.max_digests_in_flight = c.max_digests_in_flight;
    l.max_output_topics = c.max_output_topics;
    l.max_timers = c.max_timers;
    l.max_open_files = c.max_open_files;
    l.log_lines_per_second = c.log_lines_per_second;
    l.publish_messages_per_second = c.publish_messages_per_second;
    l.publish_bytes_per_second = c.publish_bytes_per_second;
    l.commands_per_second = c.commands_per_second;
    l.queue_bytes = static_cast<std::size_t>(c.queue_bytes);
    return l;
}

inline vph_limits LimitsToC(const Limits& l) {
    vph_limits c{};
    c.stack_kb = l.stack_kb;
    c.instructions_per_call = l.instructions_per_call;
    c.max_http_in_flight = l.max_http_in_flight;
    c.max_digests_in_flight = l.max_digests_in_flight;
    c.max_output_topics = l.max_output_topics;
    c.max_timers = l.max_timers;
    c.max_open_files = l.max_open_files;
    c.log_lines_per_second = l.log_lines_per_second;
    c.publish_messages_per_second = l.publish_messages_per_second;
    c.publish_bytes_per_second = l.publish_bytes_per_second;
    c.commands_per_second = l.commands_per_second;
    c.queue_bytes = l.queue_bytes;
    return c;
}

}  // namespace plugin
}  // namespace visio_schema

#endif  // VISIO_SCHEMA_PLUGIN_C_LIMITS_HPP
