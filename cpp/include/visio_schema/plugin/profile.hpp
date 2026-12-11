// visio_schema/plugin/profile.hpp - a board class's plugin limit profile.
//
// The numbers live once, in python/visio_schema/plugin/sdk/limits/<name>.toml
// (docs/plugin/limits.md): the SDK checks every plugin against them, and a
// device of that class runs them and reports [limits] as PluginState.limits.
// This is the one reader of those files: the firmware, its plugin runtime and
// the SDK (through visio_plugin_host.h) all parse them here, so a limit added
// to the files is added to this table and nowhere else.
//
// The format is the TOML subset the files use: `[section]` headers and
// `key = value` lines, where a value is an integer, a "string" or a one-line
// [array] of either; `#` starts a comment. Every key is required, and a key
// this reader does not know is an error: a profile and the code reading it
// come from one visio-schema pin, so an unknown key means the two drifted.
//
// Needs nothing beyond the standard library: it is compiled into the firmware
// daemon, which carries no interpreter.
#ifndef VISIO_SCHEMA_PLUGIN_PROFILE_HPP
#define VISIO_SCHEMA_PLUGIN_PROFILE_HPP

#include <cstdint>
#include <string>
#include <vector>

#include "visio_schema/plugin/host.hpp"  // Limits

namespace visio_schema {
namespace plugin {

// visio_schema.v1.control.PluginLimits: what a device allows a plugin.
struct PluginLimits {
    std::vector<std::uint32_t> abi_versions;
    std::vector<std::string> features;
    std::uint32_t max_package_bytes = 0;
    std::uint32_t max_memory_kb = 0;
    std::uint32_t max_storage_kb = 0;
    std::uint32_t cpu_budget_percent = 0;
    std::uint32_t cpu_window_ms = 0;
    std::uint32_t max_http_in_flight = 0;
    std::uint32_t max_config_bytes = 0;
    std::uint32_t max_output_topics = 0;
    std::uint32_t max_sound_bytes = 0;
};

struct Profile {
    std::string name;
    std::string description;
    // [limits]: PluginLimits, as the device reports it.
    PluginLimits limits;
    // [runtime], and the two [limits] the core applies itself
    // (max_http_in_flight, max_output_topics): the host core's Limits for a
    // plugin on this board, ready to hand to Host.
    Limits runtime;
    // [measured]: the interpreter's speed on the board, for the SDK's CPU
    // estimate.
    std::uint32_t instructions_per_ms = 0;
};

// Parse a profile's text. False with `error` naming the line or the keys
// missing.
bool ParseProfile(const std::string& text, Profile& out, std::string& error);
// Read and parse <dir>/<name>.toml; the file must name itself `name`.
bool LoadProfile(const std::string& dir, const std::string& name, Profile& out,
                 std::string& error);

}  // namespace plugin
}  // namespace visio_schema

#endif  // VISIO_SCHEMA_PLUGIN_PROFILE_HPP
