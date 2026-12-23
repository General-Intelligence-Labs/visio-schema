// abi.cc - the "visio" imports (docs/plugin/abi.md).
//
// Pointers arrive as plain i32 offsets and are checked here, so a bad one is
// ERROR_INVALID, as documented, rather than a trap.
#include <algorithm>
#include <climits>
#include <cstring>

#include "plugin/host_impl.hpp"
#include "plugin/pb_wire.hpp"
#include "plugin/requests.hpp"

namespace visio_schema {
namespace plugin {

namespace {

using Impl = Host::Impl;

constexpr std::uint32_t kMaxLogBytes = 4096;

bool ValidWire(const std::uint8_t* data, std::size_t len) {
    pb::Reader r(data, len);
    std::uint32_t field;
    int type;
    while (r.Next(field, type)) {
        if (!r.Skip(type)) return false;
    }
    return r.ok();
}

// Swap each file segment's WASI fd for the host fd behind it, pinned for the
// request. Answers an ErrorCode.
std::int32_t Resolve(Impl& h, std::vector<Segment>& segments, std::vector<FilePin>& pins) {
    for (Segment& seg : segments) {
        if (!seg.is_file) continue;
        FilePin pin;
        std::uint64_t size = 0;
        const std::uint16_t err = h.files.Pin(static_cast<std::uint32_t>(seg.host_fd), pin, size);
        if (err == wasi::kBusy) return kErrorBusy;  // revoked
        if (err != wasi::kSuccess) return kErrorInvalid;
        if (seg.offset > size || seg.length > size - seg.offset) return kErrorInvalid;
        seg.host_fd = pin->fd;
        pins.push_back(std::move(pin));
    }
    return kErrorNone;
}

// ---- the imports ----------------------------------------------------------------

// Registers a request that keeps `pins` open while the backend runs it; a refused start undoes it.
template <typename Start>
std::int32_t Begin(Impl& h, std::set<std::uint32_t>& in_flight, std::vector<FilePin> pins,
                   Start start) {
    const std::int32_t id = h.NextRequest();
    const std::uint32_t uid = static_cast<std::uint32_t>(id);
    in_flight.insert(uid);
    h.pins[uid] = std::move(pins);
    const std::int32_t rc = start(uid);
    if (rc < 0) {
        in_flight.erase(uid);
        h.Release(uid);
        return rc;
    }
    return id;
}

std::int32_t EventRead(wasm_exec_env_t env, std::uint32_t offset, std::uint32_t buf,
                       std::uint32_t len) {
    Impl& h = *Impl::From(env);
    if (h.current == nullptr) return kErrorInvalid;
    std::uint8_t* dst = h.Mem(buf, len);
    if (dst == nullptr) return kErrorInvalid;
    const std::string& p = h.current->payload;
    if (offset >= p.size()) return 0;
    const std::size_t n = std::min<std::size_t>({len, p.size() - offset, INT32_MAX});
    std::memcpy(dst, p.data() + offset, n);
    return static_cast<std::int32_t>(n);
}

std::int32_t Output(wasm_exec_env_t env, std::uint32_t name_ptr, std::uint32_t name_len,
                    std::uint32_t schema_ptr, std::uint32_t schema_len) {
    Impl& h = *Impl::From(env);
    std::string name, schema;
    if (!h.ReadString(name_ptr, name_len, name) || !h.ReadString(schema_ptr, schema_len, schema) ||
        schema.empty() || !ValidOutputName(name)) {
        return kErrorInvalid;
    }
    auto known = h.output_handles.find(name);
    if (known != h.output_handles.end()) return known->second;
    if (std::none_of(h.manifest.outputs.begin(), h.manifest.outputs.end(),
                     [&](const std::string& pattern) { return OutputMatches(pattern, name); })) {
        return kErrorPermission;
    }
    if (h.output_ids.size() >= h.limits.max_output_topics) return kErrorLimit;
    const std::int32_t id = h.backend.Announce(h.backend.DeviceRoot() + "/plugin/" + name, schema);
    if (id < 0) return id;
    const std::int32_t handle = static_cast<std::int32_t>(h.output_ids.size());
    h.output_ids.push_back(id);
    h.output_handles.emplace(name, handle);
    return handle;
}

std::int32_t Publish(wasm_exec_env_t env, std::int32_t handle, std::uint32_t data,
                     std::uint32_t len, std::int64_t capture_ns) {
    Impl& h = *Impl::From(env);
    if (handle < 0 || static_cast<std::size_t>(handle) >= h.output_ids.size()) {
        return kErrorInvalid;
    }
    const std::uint8_t* p = h.Mem(data, len);
    if (p == nullptr) return kErrorInvalid;
    const std::int64_t now = h.backend.MonotonicNs();
    if (!h.published_messages.Fits(now, 1, h.limits.publish_messages_per_second) ||
        !h.published_bytes.Fits(now, len, h.limits.publish_bytes_per_second)) {
        return kErrorLimit;
    }
    if (capture_ns == 0) capture_ns = now;
    const std::int32_t rc =
        h.backend.Publish(h.output_ids[static_cast<std::size_t>(handle)], p, len, capture_ns);
    if (rc < 0) return rc;
    h.published_messages.Charge(1);
    h.published_bytes.Charge(len);
    ++h.counters.messages_published;
    return kErrorNone;
}

std::int32_t Command(wasm_exec_env_t env, std::uint32_t data, std::uint32_t len) {
    Impl& h = *Impl::From(env);
    const std::uint8_t* p = h.Mem(data, len);
    if (p == nullptr || len == 0) return kErrorInvalid;
    // The rate first: it is the cheap check, and a plugin past it may retry.
    if (!h.commands.Fits(h.backend.MonotonicNs(), 1, h.limits.commands_per_second)) {
        return kErrorLimit;
    }
    if (!ValidWire(p, len)) return kErrorInvalid;
    const std::int32_t id = h.NextRequest();
    const std::int32_t rc = h.backend.Command(static_cast<std::uint32_t>(id), p, len);
    if (rc < 0) return rc;
    h.commands.Charge(1);
    return id;
}

std::int32_t HttpRequestImport(wasm_exec_env_t env, std::uint32_t data, std::uint32_t len) {
    Impl& h = *Impl::From(env);
    if (!h.manifest.network) return kErrorPermission;
    if (h.http_in_flight.size() >= h.limits.max_http_in_flight) return kErrorLimit;
    std::string raw;
    if (!h.ReadString(data, len, raw)) return kErrorInvalid;

    HttpRequest req;
    if (!ParseHttpRequest(raw, req)) return kErrorInvalid;
    // ABI 1 defines no request features, so any it names is one this host does not know.
    if (!req.required_features.empty()) return kErrorUnsupported;
    std::vector<FilePin> pins;
    if (const std::int32_t err = Resolve(h, req.body, pins)) return err;

    return Begin(h, h.http_in_flight, std::move(pins),
                 [&](std::uint32_t uid) { return h.backend.Http(uid, req, raw); });
}

std::int32_t HttpCancel(wasm_exec_env_t env, std::int32_t id) {
    Impl& h = *Impl::From(env);
    const std::uint32_t uid = static_cast<std::uint32_t>(id);
    if (id <= 0 || h.http_in_flight.count(uid) == 0) return kErrorInvalid;
    h.backend.HttpCancel(uid);
    h.http_in_flight.erase(uid);
    h.Release(uid);
    h.Purge({kEventHttpHead, kEventHttpBody, kEventHttpDone}, id);
    return kErrorNone;
}

std::int32_t DigestImport(wasm_exec_env_t env, std::uint32_t data, std::uint32_t len) {
    Impl& h = *Impl::From(env);
    if (h.digests_in_flight.size() >= h.limits.max_digests_in_flight) return kErrorLimit;
    std::string raw;
    if (!h.ReadString(data, len, raw)) return kErrorInvalid;
    DigestRequest req;
    if (!ParseDigestRequest(raw, req)) return kErrorInvalid;
    std::vector<FilePin> pins;
    if (const std::int32_t err = Resolve(h, req.input, pins)) return err;

    return Begin(h, h.digests_in_flight, std::move(pins),
                 [&](std::uint32_t uid) { return h.backend.Digest(uid, req); });
}

std::int32_t TimerImport(wasm_exec_env_t env, std::uint32_t delay_ms, std::uint32_t period_ms) {
    Impl& h = *Impl::From(env);
    if (h.timers.size() >= h.limits.max_timers) return kErrorLimit;
    std::int32_t id = h.next_timer;
    while (h.timers.count(id) != 0) id = id == INT32_MAX ? 1 : id + 1;
    h.next_timer = id == INT32_MAX ? 1 : id + 1;
    Impl::Timer t;
    t.deadline_ns = h.backend.MonotonicNs() + static_cast<std::int64_t>(delay_ms) * 1000000;
    t.period_ms = period_ms;
    h.timers.emplace(id, t);
    return id;
}

std::int32_t TimerCancel(wasm_exec_env_t env, std::int32_t id) {
    Impl& h = *Impl::From(env);
    if (h.timers.erase(id) == 0) return kErrorInvalid;
    h.Purge({kEventTimer}, id);
    return kErrorNone;
}

std::int32_t Log(wasm_exec_env_t env, std::int32_t level, std::uint32_t msg, std::uint32_t len) {
    Impl& h = *Impl::From(env);
    if (level < 1 || level > 5) return kErrorInvalid;  // foxglove.Log.Level DEBUG..FATAL
    std::string line;
    if (!h.ReadString(msg, std::min(len, kMaxLogBytes), line)) return kErrorInvalid;
    h.LogLine(level, std::move(line));
    return kErrorNone;
}

std::int32_t PlaySound(wasm_exec_env_t env, std::uint32_t name_ptr, std::uint32_t name_len) {
    Impl& h = *Impl::From(env);
    std::string name;
    if (!h.ReadString(name_ptr, name_len, name)) return kErrorInvalid;
    if (std::find(h.manifest.sounds.begin(), h.manifest.sounds.end(), name) ==
        h.manifest.sounds.end()) {
        return kErrorInvalid;
    }
    return h.backend.PlaySound(name);
}

NativeSymbol kVisio[] = {
    {"event_read", reinterpret_cast<void*>(EventRead), "(iii)i", nullptr},
    {"output", reinterpret_cast<void*>(Output), "(iiii)i", nullptr},
    {"publish", reinterpret_cast<void*>(Publish), "(iiiI)i", nullptr},
    {"command", reinterpret_cast<void*>(Command), "(ii)i", nullptr},
    {"http_request", reinterpret_cast<void*>(HttpRequestImport), "(ii)i", nullptr},
    {"http_cancel", reinterpret_cast<void*>(HttpCancel), "(i)i", nullptr},
    {"digest", reinterpret_cast<void*>(DigestImport), "(ii)i", nullptr},
    {"timer", reinterpret_cast<void*>(TimerImport), "(ii)i", nullptr},
    {"timer_cancel", reinterpret_cast<void*>(TimerCancel), "(i)i", nullptr},
    {"log", reinterpret_cast<void*>(Log), "(iii)i", nullptr},
    {"play_sound", reinterpret_cast<void*>(PlaySound), "(ii)i", nullptr},
};

}  // namespace

NativeTable VisioNatives() {
    return {"visio", kVisio, static_cast<std::uint32_t>(sizeof kVisio / sizeof kVisio[0])};
}

}  // namespace plugin
}  // namespace visio_schema
