// host_impl.hpp - Host's state, shared by host.cc and the import tables
// (abi.cc for module "visio", wasi.cc for wasi_snapshot_preview1).
#ifndef VISIO_SCHEMA_PLUGIN_HOST_IMPL_HPP
#define VISIO_SCHEMA_PLUGIN_HOST_IMPL_HPP

#include <cstdint>
#include <deque>
#include <map>
#include <set>
#include <string>
#include <vector>

#include "plugin/files.hpp"
#include "visio_schema/plugin/host.hpp"
#include "wasm_export.h"

namespace visio_schema {
namespace plugin {

// foxglove.Log levels for what the plugin writes to stdout and stderr.
inline constexpr std::int32_t kLogInfo = 2;
inline constexpr std::int32_t kLogWarning = 3;

// The import tables, registered once per process (host.cc).
struct NativeTable {
    const char* module;
    NativeSymbol* symbols;
    std::uint32_t count;
};
NativeTable VisioNatives();
NativeTable WasiNatives();

// Segments of [a-z0-9_]+, '/'-separated: what an output name may be.
bool ValidOutputName(const std::string& name);

// A fixed one-second window of something limited per second.
struct PerSecond {
    std::int64_t start_ns = 0;
    std::uint64_t used = 0;
    // Whether `amount` more fits under `limit` in the window `now_ns` falls
    // in, starting a new window when `now_ns` is past this one. Adds nothing
    // to `used`: Charge does, once every limit on a call agrees.
    bool Fits(std::int64_t now_ns, std::uint64_t amount, std::uint64_t limit);
    void Charge(std::uint64_t amount) { used += amount; }
};

// Instructions still left in the last call (wamr_meter.c, compiled with WAMR's
// own configuration so it sees WASMExecEnv as WAMR does).
extern "C" int visio_wamr_instructions_left(wasm_exec_env_t env);

struct Host::Impl {
    Impl(Backend& b, Manifest m, Limits l, Directories d);
    ~Impl();

    // The Impl behind a native call.
    static Impl* From(wasm_exec_env_t env);

    // Plugin memory: the native address of [offset, offset + len), or nullptr
    // when any of it lies outside the linear memory.
    std::uint8_t* Mem(std::uint32_t offset, std::uint32_t len) const;
    bool ReadString(std::uint32_t offset, std::uint32_t len, std::string& out) const;

    // Call into the plugin, metered. False when it trapped or exited; the
    // plugin is then stopped.
    bool Call(wasm_function_inst_t f, std::uint32_t argc, std::uint32_t* argv, bool init);
    void Stop(const std::string& why);
    void Fail(const std::string& why);

    // Requests: the next id, and the files a request keeps open.
    std::int32_t NextRequest();
    void Release(std::uint32_t id);
    // Drop queued events of these kinds for `handle`.
    void Purge(std::initializer_list<std::int32_t> kinds, std::int32_t handle);

    // A line for the log, rate-limited. stdout and stderr land here too.
    void LogLine(std::int32_t level, std::string line);
    void Stdio(std::uint32_t fd, const std::uint8_t* data, std::size_t len);
    void FlushStdio();

    void FireTimers();
    void NotePeakMemory();

    Backend& backend;
    Manifest manifest;
    Limits limits;
    Files files;

    std::vector<std::uint8_t> bytes;  // WAMR keeps pointers into the module
    wasm_module_t module = nullptr;
    wasm_module_inst_t inst = nullptr;
    wasm_exec_env_t env = nullptr;
    wasm_function_inst_t fn_event = nullptr;

    HostState state = HostState::kNew;
    std::string error;
    int exit_code = 0;
    bool exited = false;
    Counters counters;

    struct Event {
        std::int32_t kind;
        std::int32_t handle;
        std::string payload;
        std::int64_t value;
    };
    std::deque<Event> queue;
    std::size_t queued_message_bytes = 0;
    const Event* current = nullptr;  // during visio_event
    // Runs visio_on_event for `ev`; false when the call trapped or stopped the plugin.
    bool Deliver(Event& ev);

    struct Timer {
        std::int64_t deadline_ns;
        std::uint32_t period_ms;
        bool queued = false;  // one TIMER event at most waits per timer
    };
    std::map<std::int32_t, Timer> timers;
    std::int32_t next_timer = 1;

    std::int32_t next_request = 1;
    std::set<std::uint32_t> http_in_flight;
    std::set<std::uint32_t> digests_in_flight;
    std::map<std::uint32_t, std::vector<FilePin>> pins;

    std::map<std::string, std::int32_t> output_handles;  // name -> handle
    std::vector<std::int32_t> output_ids;                // handle -> backend id

    PerSecond log_lines;
    PerSecond published_messages;
    PerSecond published_bytes;
    PerSecond commands;
    std::string stdio_buf[2];  // stdout, stderr: the unfinished line
    int urandom = -1;
};

}  // namespace plugin
}  // namespace visio_schema

#endif  // VISIO_SCHEMA_PLUGIN_HOST_IMPL_HPP
