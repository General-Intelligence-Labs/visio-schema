// host.cc - Host: loading, checking, metering and the event queue.
#include <fcntl.h>
#include <unistd.h>

#include <algorithm>
#include <climits>
#include <cstring>
#include <mutex>
#include <utility>

#include "plugin/host_impl.hpp"
#include "plugin/pb_wire.hpp"

namespace visio_schema {
namespace plugin {

namespace {

constexpr std::size_t kMessageOverhead = 32;  // so empty messages still fill the queue
constexpr std::size_t kMaxLogLine = 4096;
constexpr std::int64_t kNsPerMs = 1000000;

bool InitRuntime() {
    static std::once_flag once;
    static bool ok = false;
    std::call_once(once, [] {
        RuntimeInitArgs args;
        std::memset(&args, 0, sizeof args);
        args.mem_alloc_type = Alloc_With_System_Allocator;
        if (!wasm_runtime_full_init(&args)) return;
        wasm_runtime_set_log_level(WASM_LOG_LEVEL_FATAL);  // errors come back in error_buf
        for (const NativeTable& t : {VisioNatives(), WasiNatives()}) {
            if (!wasm_runtime_register_natives(t.module, t.symbols, t.count)) return;
        }
        ok = true;
    });
    return ok;
}

struct Module {
    std::vector<std::uint8_t> bytes;
    wasm_module_t m = nullptr;
    ~Module() {
        if (m != nullptr) wasm_runtime_unload(m);
    }
};

bool Load(const std::uint8_t* data, std::size_t len, std::vector<std::uint8_t>& bytes,
          wasm_module_t& out, std::string& error) {
    if (!InitRuntime()) {
        error = "the WebAssembly runtime did not start";
        return false;
    }
    if (len > UINT32_MAX) {
        error = "the module is too large";
        return false;
    }
    bytes.assign(data, data + len);
    char buf[256] = {0};
    out = wasm_runtime_load(bytes.data(), static_cast<std::uint32_t>(bytes.size()), buf,
                            sizeof buf);
    if (out == nullptr) {
        error = std::string("not a valid WebAssembly module: ") + buf;
        return false;
    }
    if (wasm_runtime_get_module_package_type(out) != Wasm_Module_Bytecode) {
        error = "not a WebAssembly bytecode module";
        return false;
    }
    return true;
}

std::string ImportName(wasm_module_t m, std::int32_t i, bool* linked) {
    wasm_import_t imp;
    std::memset(&imp, 0, sizeof imp);
    wasm_runtime_get_import_type(m, i, &imp);
    if (linked != nullptr) {
        *linked = imp.kind == WASM_IMPORT_EXPORT_KIND_FUNC && imp.linked;
    }
    return std::string(imp.module_name ? imp.module_name : "") + "." +
           (imp.name ? imp.name : "");
}

std::string Join(const std::vector<std::string>& v) {
    std::string out;
    for (const std::string& s : v) out += (out.empty() ? "" : ", ") + s;
    return out;
}

bool Signature(wasm_function_inst_t f, wasm_module_inst_t inst,
               const std::vector<wasm_valkind_t>& params,
               const std::vector<wasm_valkind_t>& results) {
    if (wasm_func_get_param_count(f, inst) != params.size() ||
        wasm_func_get_result_count(f, inst) != results.size()) {
        return false;
    }
    std::vector<wasm_valkind_t> p(params.size() + 1), r(results.size() + 1);
    wasm_func_get_param_types(f, inst, p.data());
    wasm_func_get_result_types(f, inst, r.data());
    return std::equal(params.begin(), params.end(), p.begin()) &&
           std::equal(results.begin(), results.end(), r.begin());
}

bool ValidSegment(const std::string& s) {
    if (s.empty()) return false;
    return std::all_of(s.begin(), s.end(), [](char c) {
        return (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_';
    });
}

std::vector<std::string> Split(const std::string& path) {
    std::vector<std::string> out;
    std::size_t start = 0;
    while (true) {
        const std::size_t end = path.find('/', start);
        out.push_back(path.substr(start, end == std::string::npos ? std::string::npos
                                                                   : end - start));
        if (end == std::string::npos) return out;
        start = end + 1;
    }
}

}  // namespace

// ---- Impl --------------------------------------------------------------------

Host::Impl::Impl(Backend& b, Manifest m, Limits l, Directories d)
    : backend(b),
      manifest(std::move(m)),
      limits(l),
      files(b, std::move(d), static_cast<std::uint64_t>(manifest.storage_kb) * 1024,
            l.max_open_files) {}

Host::Impl::~Impl() {
    Stop("");
    if (env != nullptr) wasm_runtime_destroy_exec_env(env);
    if (inst != nullptr) wasm_runtime_deinstantiate(inst);
    if (module != nullptr) wasm_runtime_unload(module);
    if (urandom >= 0) ::close(urandom);
}

Host::Impl* Host::Impl::From(wasm_exec_env_t e) {
    return static_cast<Impl*>(wasm_runtime_get_custom_data(wasm_runtime_get_module_inst(e)));
}

std::uint8_t* Host::Impl::Mem(std::uint32_t offset, std::uint32_t len) const {
    wasm_memory_inst_t mem = wasm_runtime_get_default_memory(inst);
    if (mem == nullptr) return nullptr;
    const std::uint64_t size = wasm_memory_get_cur_page_count(mem) *
                               static_cast<std::uint64_t>(wasm_memory_get_bytes_per_page(mem));
    if (static_cast<std::uint64_t>(offset) + len > size) return nullptr;
    return static_cast<std::uint8_t*>(wasm_memory_get_base_address(mem)) + offset;
}

bool Host::Impl::ReadString(std::uint32_t offset, std::uint32_t len, std::string& out) const {
    const std::uint8_t* p = Mem(offset, len);
    if (p == nullptr) return false;
    out.assign(reinterpret_cast<const char*>(p), len);
    return true;
}

void Host::Impl::NotePeakMemory() {
    wasm_memory_inst_t mem = wasm_runtime_get_default_memory(inst);
    if (mem == nullptr) return;
    const std::uint64_t kb = wasm_memory_get_cur_page_count(mem) *
                             static_cast<std::uint64_t>(wasm_memory_get_bytes_per_page(mem)) /
                             1024;
    counters.peak_memory_kb =
        std::max(counters.peak_memory_kb, static_cast<std::uint32_t>(std::min<std::uint64_t>(
                                              kb, UINT32_MAX)));
}

bool Host::Impl::Call(wasm_function_inst_t f, std::uint32_t argc, std::uint32_t* argv,
                      bool init) {
    if (state != HostState::kRunning) return false;
    // Unlimited still counts: the meter runs from INT32_MAX down.
    const int budget = limits.instructions_per_call != 0
                           ? static_cast<int>(std::min<std::uint32_t>(
                                 limits.instructions_per_call, INT32_MAX))
                           : INT32_MAX;
    wasm_runtime_set_instruction_count_limit(env, budget);
    const bool ok = wasm_runtime_call_wasm(env, f, argc, argv);
    // The interpreter counts the budget down to 0, where it traps.
    const std::uint64_t used =
        static_cast<std::uint64_t>(budget - visio_wamr_instructions_left(env));
    ++counters.calls;
    counters.instructions += used;
    if (init) {
        counters.init_instructions += used;
    } else {
        counters.max_instructions_per_call = std::max(counters.max_instructions_per_call, used);
    }
    NotePeakMemory();
    if (ok) return state == HostState::kRunning;

    const char* ex = wasm_runtime_get_exception(inst);
    std::string what = ex != nullptr ? ex : "unknown failure";
    const std::string prefix = "Exception: ";
    if (what.compare(0, prefix.size(), prefix) == 0) what.erase(0, prefix.size());
    wasm_runtime_clear_exception(inst);
    if (exited) {
        Stop("the plugin exited with code " + std::to_string(exit_code));
    } else {
        ++counters.traps;
        Stop("trap: " + what);
    }
    return false;
}

void Host::Impl::Stop(const std::string& why) {
    if (state == HostState::kStopped) return;
    if (state == HostState::kRunning) FlushStdio();
    state = HostState::kStopped;
    if (error.empty()) error = why;
    for (std::uint32_t id : http_in_flight) {
        backend.HttpCancel(id);
        pins.erase(id);
    }
    http_in_flight.clear();
    // A digest's files stay pinned until its DONE: the backend may still read them.
    timers.clear();
    queue.clear();
    queued_message_bytes = 0;
}

void Host::Impl::Fail(const std::string& why) {
    error = why;
    Stop(why);
}

std::int32_t Host::Impl::NextRequest() {
    const std::int32_t id = next_request;
    next_request = next_request == INT32_MAX ? 1 : next_request + 1;
    return id;
}

void Host::Impl::Release(std::uint32_t id) { pins.erase(id); }

void Host::Impl::Purge(std::initializer_list<std::int32_t> kinds, std::int32_t handle) {
    queue.erase(std::remove_if(queue.begin(), queue.end(),
                               [&](const Event& e) {
                                   return e.handle == handle &&
                                          std::find(kinds.begin(), kinds.end(), e.kind) !=
                                              kinds.end();
                               }),
                queue.end());
}

bool PerSecond::Fits(std::int64_t now_ns, std::uint64_t amount, std::uint64_t limit) {
    if (now_ns - start_ns >= 1000 * kNsPerMs || now_ns < start_ns) {
        start_ns = now_ns;
        used = 0;
    }
    return amount <= limit && used <= limit - amount;
}

void Host::Impl::LogLine(std::int32_t level, std::string line) {
    if (!log_lines.Fits(backend.MonotonicNs(), 1, limits.log_lines_per_second)) {
        ++counters.log_lines_dropped;
        return;
    }
    log_lines.Charge(1);
    if (line.size() > kMaxLogLine) line.resize(kMaxLogLine);
    backend.Log(level, line);
}

void Host::Impl::Stdio(std::uint32_t fd, const std::uint8_t* data, std::size_t len) {
    std::string& buf = stdio_buf[fd == Files::kStdout ? 0 : 1];
    const std::int32_t level = fd == Files::kStdout ? kLogInfo : kLogWarning;
    for (std::size_t i = 0; i < len; ++i) {
        const char c = static_cast<char>(data[i]);
        if (c == '\n') {
            LogLine(level, std::move(buf));
            buf.clear();
        } else {
            buf.push_back(c);
            if (buf.size() >= kMaxLogLine) {
                LogLine(level, std::move(buf));
                buf.clear();
            }
        }
    }
}

void Host::Impl::FlushStdio() {
    for (int i = 0; i < 2; ++i) {
        if (stdio_buf[i].empty()) continue;
        LogLine(i == 0 ? kLogInfo : kLogWarning, std::move(stdio_buf[i]));
        stdio_buf[i].clear();
    }
}

void Host::Impl::FireTimers() {
    const std::int64_t now = backend.MonotonicNs();
    std::vector<std::pair<std::int64_t, std::int32_t>> due;
    for (auto& kv : timers) {
        if (!kv.second.queued && kv.second.deadline_ns <= now) {
            due.emplace_back(kv.second.deadline_ns, kv.first);
        }
    }
    std::sort(due.begin(), due.end());
    for (const auto& d : due) {
        Timer& t = timers[d.second];
        queue.push_back(Event{kEventTimer, d.second, std::string(), 0});
        t.queued = true;
        if (t.period_ms != 0) {  // missed periods are skipped, not caught up
            const std::int64_t period = static_cast<std::int64_t>(t.period_ms) * kNsPerMs;
            t.deadline_ns += period;
            if (t.deadline_ns <= now) t.deadline_ns = now + period;
        }
    }
}

// ---- Host --------------------------------------------------------------------

Host::Host(Backend& backend, Manifest manifest, Limits limits, Directories dirs)
    : impl_(new Impl(backend, std::move(manifest), limits, std::move(dirs))) {}

Host::~Host() = default;

std::vector<std::string> Host::ModuleImports(const std::uint8_t* module, std::size_t len,
                                             std::string* error) {
    Module m;
    std::string err;
    if (!Load(module, len, m.bytes, m.m, err)) {
        if (error != nullptr) *error = err;
        return {};
    }
    std::vector<std::string> out;
    const std::int32_t n = wasm_runtime_get_import_count(m.m);
    for (std::int32_t i = 0; i < n; ++i) out.push_back(ImportName(m.m, i, nullptr));
    return out;
}

bool Host::ImportAllowed(const std::string& module_dot_name) {
    for (const NativeTable& t : {VisioNatives(), WasiNatives()}) {
        const std::string prefix = std::string(t.module) + ".";
        if (module_dot_name.compare(0, prefix.size(), prefix) != 0) continue;
        const std::string name = module_dot_name.substr(prefix.size());
        for (std::uint32_t i = 0; i < t.count; ++i) {
            if (name == t.symbols[i].symbol) return true;
        }
    }
    return false;
}

namespace {

// Everything Start checks before any of the plugin's own code runs, the ABI
// version export aside (a metered call that returns a constant): the module
// loads, imports only what the core serves with the right signatures, is a
// reactor with the ABI's exports, instantiates within memory_kb and was built
// for an ABI this core runs. True with the module instantiated and `h` running.
bool Prepare(Host::Impl& h, const std::uint8_t* module, std::size_t len,
             wasm_function_inst_t& init, wasm_function_inst_t& initialize) {
    std::string err;
    if (h.manifest.memory_kb == 0) {
        h.Fail("the manifest's resources.memory_kb is 0");
        return false;
    }
    if (!h.files.Init(err) || !Load(module, len, h.bytes, h.module, err)) {
        h.Fail(err);
        return false;
    }

    std::vector<std::string> refused, mismatched;
    const std::int32_t n = wasm_runtime_get_import_count(h.module);
    for (std::int32_t i = 0; i < n; ++i) {
        bool linked = false;
        const std::string name = ImportName(h.module, i, &linked);
        if (!Host::ImportAllowed(name)) {
            refused.push_back(name);
        } else if (!linked) {
            mismatched.push_back(name);
        }
    }
    if (!refused.empty()) {
        h.Fail("imports the runtime does not provide: " + Join(refused));
        return false;
    }
    if (!mismatched.empty()) {
        h.Fail("imports with the wrong signature: " + Join(mismatched));
        return false;
    }

    InstantiationArgs ia;
    std::memset(&ia, 0, sizeof ia);
    ia.default_stack_size = h.limits.stack_kb * 1024;
    ia.host_managed_heap_size = 0;  // malloc lives in the plugin's own memory
    ia.max_memory_pages = (h.manifest.memory_kb + 63) / 64;
    char buf[256] = {0};
    h.inst = wasm_runtime_instantiate_ex(h.module, &ia, buf, sizeof buf);
    if (h.inst == nullptr) {
        h.Fail(std::string("cannot instantiate the module: ") + buf);
        return false;
    }
    wasm_runtime_set_custom_data(h.inst, &h);
    h.env = wasm_runtime_create_exec_env(h.inst, ia.default_stack_size);
    if (h.env == nullptr) {
        h.Fail("cannot create the execution environment");
        return false;
    }

    if (wasm_runtime_lookup_function(h.inst, "_start") != nullptr) {
        h.Fail("a command module (it exports _start): build a reactor (-mexec-model=reactor)");
        return false;
    }
    wasm_function_inst_t abi = wasm_runtime_lookup_function(h.inst, "visio_abi_version");
    init = wasm_runtime_lookup_function(h.inst, "visio_init");
    initialize = wasm_runtime_lookup_function(h.inst, "_initialize");
    h.fn_event = wasm_runtime_lookup_function(h.inst, "visio_event");
    std::vector<std::string> missing;
    if (abi == nullptr || !Signature(abi, h.inst, {}, {WASM_I32})) {
        missing.push_back("visio_abi_version() -> i32");
    }
    if (init == nullptr || !Signature(init, h.inst, {}, {WASM_I32})) {
        missing.push_back("visio_init() -> i32");
    }
    if (h.fn_event == nullptr ||
        !Signature(h.fn_event, h.inst, {WASM_I32, WASM_I32, WASM_I32, WASM_I64}, {})) {
        missing.push_back("visio_event(i32, i32, i32, i64)");
    }
    if (initialize != nullptr && !Signature(initialize, h.inst, {}, {})) {
        missing.push_back("_initialize()");
    }
    if (!missing.empty()) {
        h.Fail("missing or mistyped exports: " + Join(missing));
        return false;
    }

    h.state = HostState::kRunning;
    std::uint32_t argv[5] = {0};
    if (!h.Call(abi, 0, argv, true)) return false;
    const std::uint32_t version = argv[0];
    if (version != h.manifest.abi_version) {
        h.Fail("the module was built for ABI " + std::to_string(version) +
               ", its manifest says " + std::to_string(h.manifest.abi_version));
        return false;
    }
    if (std::find(std::begin(kAbiVersions), std::end(kAbiVersions), version) ==
        std::end(kAbiVersions)) {
        h.Fail("this runtime does not run ABI " + std::to_string(version));
        return false;
    }
    return true;
}

}  // namespace

bool Host::Validate(const std::uint8_t* module, std::size_t len) {
    Impl& h = *impl_;
    if (h.state != HostState::kNew) {
        h.error = "already started";
        return false;
    }
    wasm_function_inst_t init = nullptr, initialize = nullptr;
    const bool ok = Prepare(h, module, len, init, initialize);
    h.state = HostState::kStopped;
    return ok;
}

bool Host::Start(const std::uint8_t* module, std::size_t len) {
    Impl& h = *impl_;
    if (h.state != HostState::kNew) {
        h.error = "already started";
        return false;
    }
    wasm_function_inst_t init = nullptr, initialize = nullptr;
    if (!Prepare(h, module, len, init, initialize)) return false;
    std::uint32_t argv[5] = {0};
    if (initialize != nullptr && !h.Call(initialize, 0, argv, true)) return false;
    if (!h.Call(init, 0, argv, true)) return false;
    const std::int32_t rc = static_cast<std::int32_t>(argv[0]);
    if (rc != 0) {
        h.Fail("visio_init returned " + std::to_string(rc));
        return false;
    }
    return true;
}

void Host::Post(std::int32_t kind, std::int32_t handle, std::string payload,
                std::int64_t value) {
    Impl& h = *impl_;
    const std::uint32_t id = static_cast<std::uint32_t>(handle);
    if (kind == kEventHttpDone) {
        h.http_in_flight.erase(id);
        h.Release(id);
    } else if (kind == kEventDigestDone) {
        h.digests_in_flight.erase(id);
        h.Release(id);
    }
    if (h.state == HostState::kStopped) return;
    if (kind == kEventMessage) {
        const std::size_t cost = payload.size() + kMessageOverhead;
        if (h.queued_message_bytes + cost > h.limits.queue_bytes) {
            ++h.counters.events_dropped;
            return;
        }
        h.queued_message_bytes += cost;
    }
    h.queue.push_back(Impl::Event{kind, handle, std::move(payload), value});
}

void Host::PostTopic(std::int32_t handle, const std::string& topic, const std::string& schema) {
    Post(kEventTopic, handle, EncodeTopicInfo(topic, schema), 0);
}

// visio_on_event(kind, handle, payload length, value low, value high), with
// `ev` readable through visio_event_read while it runs.
bool Host::Impl::Deliver(Event& ev) {
    current = &ev;
    const auto value = static_cast<std::uint64_t>(ev.value);
    std::uint32_t argv[5] = {
        static_cast<std::uint32_t>(ev.kind), static_cast<std::uint32_t>(ev.handle),
        static_cast<std::uint32_t>(std::min<std::size_t>(ev.payload.size(), INT32_MAX)),
        static_cast<std::uint32_t>(value), static_cast<std::uint32_t>(value >> 32)};
    ++counters.events_delivered;
    const bool ok = Call(fn_event, 5, argv, false);
    current = nullptr;
    return ok;
}

bool Host::Pump(std::size_t max_events) {
    Impl& h = *impl_;
    if (h.state != HostState::kRunning) return false;
    h.FireTimers();
    for (std::size_t n = 0; n < max_events && !h.queue.empty(); ++n) {
        Impl::Event ev = std::move(h.queue.front());
        h.queue.pop_front();
        if (ev.kind == kEventMessage) h.queued_message_bytes -= ev.payload.size() + kMessageOverhead;
        if (ev.kind == kEventTimer) {
            auto t = h.timers.find(ev.handle);
            if (t == h.timers.end()) continue;  // cancelled meanwhile
            t->second.queued = false;
            if (t->second.period_ms == 0) h.timers.erase(t);
        }
        if (!h.Deliver(ev)) return false;
    }
    return h.state == HostState::kRunning;
}

bool Host::HasPending() const { return !impl_->queue.empty(); }

std::int64_t Host::NextTimerNs() const {
    std::int64_t next = -1;
    for (const auto& kv : impl_->timers) {
        if (kv.second.queued) continue;
        if (next < 0 || kv.second.deadline_ns < next) next = kv.second.deadline_ns;
    }
    return next;
}

void Host::Revoke(int host_fd) { impl_->files.Revoke(host_fd); }

void Host::Shutdown(std::int64_t ms_left) {
    Impl& h = *impl_;
    if (h.state != HostState::kRunning) {
        h.Stop("");
        return;
    }
    h.queue.clear();
    h.queued_message_bytes = 0;
    Impl::Event ev{kEventShutdown, 0, std::string(), ms_left};
    h.Deliver(ev);
    h.Stop("");
}

HostState Host::state() const { return impl_->state; }
const std::string& Host::last_error() const { return impl_->error; }
int Host::exit_code() const { return impl_->exit_code; }

const Counters& Host::counters() const {
    impl_->counters.storage_used_bytes = impl_->files.storage_used();
    return impl_->counters;
}

std::string EncodeTopicInfo(const std::string& topic, const std::string& schema) {
    std::string out;
    pb::PutBytes(out, 1, topic);
    pb::PutBytes(out, 2, schema);
    return out;
}

bool ValidOutputName(const std::string& name) {
    const std::vector<std::string> n = Split(name);
    return std::all_of(n.begin(), n.end(), ValidSegment);
}

bool OutputMatches(const std::string& pattern, const std::string& name) {
    const std::vector<std::string> p = Split(pattern), n = Split(name);
    if (p.size() != n.size()) return false;
    for (std::size_t i = 0; i < p.size(); ++i) {
        if (!ValidSegment(n[i])) return false;
        if (p[i] != "*" && p[i] != n[i]) return false;
    }
    return true;
}

}  // namespace plugin
}  // namespace visio_schema
