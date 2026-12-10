// visio_schema/plugin/host.hpp - the plugin host core.
//
// The one implementation of the plugin ABI (docs/plugin/abi.md): it loads a
// plugin's WebAssembly module into WAMR's interpreter, checks its imports,
// serves the `visio` imports and the WASI subset (docs/plugin/environment.md),
// queues and delivers events, meters every call and keeps the /data quota.
//
// What it does NOT do is reach anything outside the plugin: the bus, the card,
// the network and the speaker sit behind `Backend`. The device implements it
// with its own; the SDK's host runner implements it with emulations. The core
// is passive and single-threaded: the driver posts events, owns the clock and
// calls Pump().
#ifndef VISIO_SCHEMA_PLUGIN_HOST_HPP
#define VISIO_SCHEMA_PLUGIN_HOST_HPP

#include <cstddef>
#include <cstdint>
#include <memory>
#include <string>
#include <utility>
#include <vector>

namespace visio_schema {
namespace plugin {

// visio_schema.v1.plugin.EventKind and ErrorCode (plugin/abi.proto).
enum EventKind : std::int32_t {
    kEventTopic = 1,
    kEventMessage = 2,
    kEventCommandResult = 3,
    kEventHttpHead = 4,
    kEventHttpBody = 5,
    kEventHttpDone = 6,
    kEventTimer = 7,
    kEventConfigChanged = 8,
    kEventShutdown = 9,
    kEventDigestDone = 10,
};

enum ErrorCode : std::int32_t {
    kErrorNone = 0,
    kErrorPermission = -1,
    kErrorLimit = -2,
    kErrorInvalid = -3,
    kErrorOffline = -4,
    kErrorBusy = -5,
    kErrorUnsupported = -6,
    kErrorTimeout = -7,
    kErrorNetwork = -8,
    kErrorIo = -9,
};

// The ABI versions this core runs. 0 is the unstable preview.
constexpr std::uint32_t kAbiVersions[] = {0};

// The schema of the plugin's log topic, `/<device>/plugin/log`: a client
// finds the log by it (docs/plugin/debugging.md).
inline constexpr const char* kLogSchema = "foxglove.Log";

// The parts of PluginManifest the core enforces. The package store (device)
// or the SDK (host) decodes the manifest and fills this in.
struct Manifest {
    std::string id;
    std::uint32_t abi_version = 0;
    std::vector<std::string> outputs;  // Output.topic patterns
    bool network = false;
    std::uint32_t memory_kb = 0;
    std::uint32_t storage_kb = 0;
    std::vector<std::string> sounds;   // the package's sound names
};

// The board's limits that the core applies (a limit profile, docs/plugin/limits.md).
struct Limits {
    std::uint32_t stack_kb = 64;
    // Instructions one call into the plugin may run before it traps. 0: no
    // limit (the call is still counted).
    std::uint32_t instructions_per_call = 0;
    std::uint32_t max_http_in_flight = 2;
    std::uint32_t max_digests_in_flight = 2;
    std::uint32_t max_output_topics = 16;
    std::uint32_t max_timers = 32;
    std::uint32_t max_open_files = 32;
    // Bytes of MESSAGE payload the event queue holds; past it, messages are
    // dropped and counted. Other events are never dropped.
    std::size_t queue_bytes = 1u << 20;
    // Log lines per second, stdout/stderr included; past it, lines are dropped.
    std::uint32_t log_lines_per_second = 50;
    // What publish and command may cost the device each second: the bus,
    // every client and the recording carry what a plugin sends, and none of
    // that is the plugin's CPU. Past one, the call answers ERROR_LIMIT and
    // sends nothing; a message larger than publish_bytes_per_second never fits.
    std::uint32_t publish_messages_per_second = 1000;
    std::uint32_t publish_bytes_per_second = 1u << 20;
    std::uint32_t commands_per_second = 50;
};

// Host directories behind the preopens. /recordings is the backend's.
struct Directories {
    std::string data;    // read-write, quota = Manifest::storage_kb
    std::string config;  // read-only
};

// One piece of a body or digest input, with any file already resolved to a
// host file descriptor. The core keeps it open until the request's DONE event
// is posted or it is cancelled — or until the file is revoked, so a backend
// ends every request streaming a file before it revokes the file. A range
// lies within the file when the request is made.
struct Segment {
    bool is_file = false;
    std::string data;
    int host_fd = -1;
    std::uint64_t offset = 0;
    std::uint64_t length = 0;
};

struct HttpRequest {
    std::string method;
    std::string url;
    std::vector<std::pair<std::string, std::string>> headers;
    std::vector<Segment> body;
    std::uint32_t timeout_ms = 0;
    bool follow_redirects = false;
    std::vector<std::string> required_features;
    std::vector<std::int32_t> body_digests;  // DigestAlgorithm values
};

struct DigestRequest {
    std::vector<std::int32_t> algorithms;
    std::vector<Segment> input;
};

// One entry of the /recordings tree.
struct RecordingEntry {
    std::string name;
    bool is_dir = false;
    std::uint64_t size = 0;
    std::int64_t mtime_ns = 0;
};

// Everything outside the plugin. Methods returning int32 answer an ErrorCode
// (or a non-negative id); methods returning int answer a POSIX errno (0 = ok).
class Backend {
 public:
    virtual ~Backend() = default;

    // "/<device>": the root plugin outputs live under ("/<device>/plugin/...").
    virtual std::string DeviceRoot() = 0;
    // A new output topic. A non-negative id the backend publishes it under.
    virtual std::int32_t Announce(const std::string& topic, const std::string& schema) = 0;
    virtual std::int32_t Publish(std::int32_t id, const std::uint8_t* data, std::size_t len,
                                 std::int64_t capture_ns) = 0;
    // An encoded visio_schema.v1.control.Command. The answer is posted later as
    // EVENT_COMMAND_RESULT with this request id.
    virtual std::int32_t Command(std::uint32_t request_id, const std::uint8_t* data,
                                 std::size_t len) = 0;
    // Already checked: scheme, the network permission, the in-flight limit and
    // every file segment. Answers arrive as HTTP_HEAD / HTTP_BODY / HTTP_DONE.
    // `raw` is the encoded HttpRequest as the plugin sent it.
    virtual std::int32_t Http(std::uint32_t request_id, const HttpRequest& request,
                              const std::string& raw) = 0;
    // No event for this id is delivered after this returns.
    virtual void HttpCancel(std::uint32_t request_id) = 0;
    // The answer arrives as EVENT_DIGEST_DONE.
    virtual std::int32_t Digest(std::uint32_t request_id, const DigestRequest& request) = 0;
    virtual std::int32_t PlaySound(const std::string& name) = 0;
    // level: foxglove.Log.Level.
    virtual void Log(std::int32_t level, const std::string& line) = 0;
    // The device's capture clock, and wall time.
    virtual std::int64_t MonotonicNs() = 0;
    virtual std::int64_t RealtimeNs() = 0;

    // /recordings. Paths are relative: "" (the root), "<session>" or
    // "<session>/<file>".
    virtual int ListRecordings(const std::string& dir, std::vector<RecordingEntry>& out) = 0;
    virtual int StatRecording(const std::string& path, RecordingEntry& out) = 0;
    // A pull: the backend holds the storage lease until CloseRecording.
    virtual int OpenRecording(const std::string& path, int& host_fd) = 0;
    virtual void CloseRecording(int host_fd) = 0;
    virtual int RemoveSession(const std::string& session) = 0;
    // A read on a recording failed (errno); the device counts it toward the
    // card's health.
    virtual void RecordingReadError(int host_fd, int error) { (void)host_fd; (void)error; }
};

// Exact counters, never samples.
struct Counters {
    std::uint64_t calls = 0;
    std::uint64_t instructions = 0;
    std::uint64_t max_instructions_per_call = 0;
    std::uint64_t init_instructions = 0;
    std::uint32_t peak_memory_kb = 0;  // linear memory
    std::uint64_t storage_used_bytes = 0;
    std::uint64_t messages_published = 0;
    std::uint64_t events_delivered = 0;
    std::uint64_t events_dropped = 0;
    std::uint64_t log_lines_dropped = 0;
    std::uint32_t traps = 0;
};

enum class HostState { kNew, kRunning, kStopped };

class Host {
 public:
    Host(Backend& backend, Manifest manifest, Limits limits, Directories dirs);
    ~Host();
    Host(const Host&) = delete;
    Host& operator=(const Host&) = delete;

    // The import names (module.name) a module declares, or empty with `error`.
    static std::vector<std::string> ModuleImports(const std::uint8_t* module, std::size_t len,
                                                  std::string* error);
    // Imports the core serves; anything else refuses the module.
    static bool ImportAllowed(const std::string& module_dot_name);

    // Load, check, instantiate, run _initialize and visio_init. False with
    // last_error(); the host is then stopped.
    bool Start(const std::uint8_t* module, std::size_t len);
    // Start's checks without running the plugin: load, imports, exports,
    // instantiation within memory_kb, the ABI version. What a device runs on a
    // package at install. False with last_error(); either way the host is then
    // stopped.
    bool Validate(const std::uint8_t* module, std::size_t len);

    // Queue an event. A MESSAGE past Limits::queue_bytes is dropped and counted.
    void Post(std::int32_t kind, std::int32_t handle, std::string payload, std::int64_t value);
    // EVENT_TOPIC for a newly matched topic.
    void PostTopic(std::int32_t handle, const std::string& topic, const std::string& schema);

    // Fire due timers, then deliver up to `max_events` queued events. False
    // once the plugin has stopped (a trap, proc_exit or a failed call).
    bool Pump(std::size_t max_events = static_cast<std::size_t>(-1));
    bool HasPending() const;
    // The next timer's deadline on the backend's clock; -1 when none.
    std::int64_t NextTimerNs() const;

    // The storage lease behind a recording file was cancelled: the core closes
    // it (Backend::CloseRecording) and the plugin's reads fail with EBUSY.
    // End the requests streaming it first.
    void Revoke(int host_fd);
    // Deliver EVENT_SHUTDOWN with the milliseconds left, then stop.
    void Shutdown(std::int64_t ms_left);

    HostState state() const;
    const std::string& last_error() const;
    // proc_exit's code, when the plugin exited.
    int exit_code() const;
    const Counters& counters() const;

    struct Impl;

 private:
    std::unique_ptr<Impl> impl_;
};

// TopicInfo (plugin/abi.proto), encoded: EVENT_TOPIC's payload.
std::string EncodeTopicInfo(const std::string& topic, const std::string& schema);

// HttpResponseHead, encoded: EVENT_HTTP_HEAD's payload.
std::string EncodeHttpHead(std::uint32_t status,
                           const std::vector<std::pair<std::string, std::string>>& headers);

// HttpDone, encoded: EVENT_HTTP_DONE's payload. `digests` pairs each
// requested body digest's algorithm with its value.
struct HttpDone {
    std::int32_t error = kErrorNone;
    std::string message;
    std::uint32_t status = 0;
    std::uint64_t bytes_sent = 0;
    std::uint64_t bytes_received = 0;
    std::vector<std::pair<std::int32_t, std::string>> digests;
};
std::string EncodeHttpDone(const HttpDone& done);

// '*' stands for exactly one segment of [a-z0-9_]; other segments match
// literally. Paths are '/'-separated, without a leading '/'.
bool OutputMatches(const std::string& pattern, const std::string& name);

}  // namespace plugin
}  // namespace visio_schema

#endif  // VISIO_SCHEMA_PLUGIN_HOST_HPP
