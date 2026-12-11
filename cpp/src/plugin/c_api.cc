// c_api.cc - visio_plugin_host.h over Host.
#include <cerrno>
#include <cstring>
#include <memory>
#include <string>
#include <vector>

#include "c_limits.hpp"
#include "visio_schema/plugin/digest.hpp"
#include "visio_schema/plugin/host.hpp"
#include "visio_schema/plugin/visio_plugin_host.h"

using visio_schema::plugin::Backend;
using visio_schema::plugin::Counters;
using visio_schema::plugin::Digester;
using visio_schema::plugin::DigestRequest;
using visio_schema::plugin::Directories;
using visio_schema::plugin::Host;
using visio_schema::plugin::HttpRequest;
using visio_schema::plugin::Limits;
using visio_schema::plugin::Manifest;
using visio_schema::plugin::RecordingEntry;
using visio_schema::plugin::Segment;

struct vph_entries {
    std::vector<RecordingEntry>* out;
};

struct vph_digest {
    std::unique_ptr<Digester> digester;
    bool final = false;
    std::string value;  // once final
};

namespace {

std::vector<std::int32_t> Fds(const std::vector<Segment>& segments) {
    std::vector<std::int32_t> fds;
    for (const Segment& s : segments) fds.push_back(s.is_file ? s.host_fd : -1);
    return fds;
}

// DigestDone for `req`, its files read now.
std::string DigestNow(const DigestRequest& req) {
    std::vector<std::string> values;
    std::string error;
    int error_number = 0;
    if (!visio_schema::plugin::DigestSegments(req.algorithms, req.input, values, error,
                                              error_number)) {
        const std::int32_t code = error_number == EBUSY ? visio_schema::plugin::kErrorBusy
                                                        : visio_schema::plugin::kErrorIo;
        return visio_schema::plugin::EncodeDigestDone(code, error, {}, {});
    }
    return visio_schema::plugin::EncodeDigestDone(visio_schema::plugin::kErrorNone, "",
                                                  req.algorithms, values);
}

class CBackend : public Backend {
 public:
    explicit CBackend(const vph_backend& b) : b_(b), root_(b.device_root ? b.device_root : "") {}
    Host* host = nullptr;

    std::string DeviceRoot() override { return root_; }
    std::int32_t Announce(const std::string& topic, const std::string& schema) override {
        return b_.announce ? b_.announce(b_.ctx, topic.c_str(), schema.c_str())
                           : visio_schema::plugin::kErrorUnsupported;
    }
    std::int32_t Publish(std::int32_t id, const std::uint8_t* data, std::size_t len,
                         std::int64_t capture_ns) override {
        return b_.publish ? b_.publish(b_.ctx, id, data, len, capture_ns)
                          : visio_schema::plugin::kErrorUnsupported;
    }
    std::int32_t Command(std::uint32_t request_id, const std::uint8_t* data,
                         std::size_t len) override {
        return b_.command ? b_.command(b_.ctx, request_id, data, len)
                          : visio_schema::plugin::kErrorUnsupported;
    }
    std::int32_t Http(std::uint32_t request_id, const HttpRequest& request,
                      const std::string& raw) override {
        if (!b_.http) return visio_schema::plugin::kErrorOffline;
        const std::vector<std::int32_t> fds = Fds(request.body);
        return b_.http(b_.ctx, request_id, reinterpret_cast<const std::uint8_t*>(raw.data()),
                       raw.size(), fds.data(), fds.size());
    }
    void HttpCancel(std::uint32_t request_id) override {
        if (b_.http_cancel) b_.http_cancel(b_.ctx, request_id);
    }
    // Inline: the host runner has no worker to wait for.
    std::int32_t Digest(std::uint32_t request_id, const DigestRequest& request) override {
        host->Post(visio_schema::plugin::kEventDigestDone, static_cast<std::int32_t>(request_id),
                   DigestNow(request), 0);
        return visio_schema::plugin::kErrorNone;
    }
    std::int32_t PlaySound(const std::string& name) override {
        return b_.play_sound ? b_.play_sound(b_.ctx, name.c_str())
                             : visio_schema::plugin::kErrorUnsupported;
    }
    void Log(std::int32_t level, const std::string& line) override {
        if (b_.log) b_.log(b_.ctx, level, line.data(), line.size());
    }
    std::int64_t MonotonicNs() override { return b_.monotonic_ns ? b_.monotonic_ns(b_.ctx) : 0; }
    std::int64_t RealtimeNs() override { return b_.realtime_ns ? b_.realtime_ns(b_.ctx) : 0; }
    int ListRecordings(const std::string& dir, std::vector<RecordingEntry>& out) override {
        if (!b_.list_recordings) return ENODEV;
        vph_entries list{&out};
        return b_.list_recordings(b_.ctx, dir.c_str(), &list);
    }
    int StatRecording(const std::string& path, RecordingEntry& out) override {
        if (!b_.stat_recording) return ENODEV;
        vph_entry e;
        std::memset(&e, 0, sizeof e);
        const int err = b_.stat_recording(b_.ctx, path.c_str(), &e);
        out.is_dir = e.is_dir != 0;
        out.size = e.size;
        out.mtime_ns = e.mtime_ns;
        return err;
    }
    int OpenRecording(const std::string& path, int& host_fd) override {
        return b_.open_recording ? b_.open_recording(b_.ctx, path.c_str(), &host_fd) : ENODEV;
    }
    void CloseRecording(int host_fd) override {
        if (b_.close_recording) b_.close_recording(b_.ctx, host_fd);
    }
    int RemoveSession(const std::string& session) override {
        return b_.remove_session ? b_.remove_session(b_.ctx, session.c_str()) : ENODEV;
    }

 private:
    vph_backend b_;
    std::string root_;
};

std::vector<std::string> Strings(const char* const* v, std::size_t n) {
    std::vector<std::string> out;
    for (std::size_t i = 0; i < n; ++i) {
        if (v[i] != nullptr) out.emplace_back(v[i]);
    }
    return out;
}

}  // namespace

struct vph_host {
    CBackend backend;
    Host host;
    vph_host(const vph_backend& b, Manifest m, Limits l, Directories d)
        : backend(b), host(backend, std::move(m), l, std::move(d)) {
        backend.host = &host;
    }
};

extern "C" {

void vph_entries_add(vph_entries* list, const vph_entry* entry) {
    if (list == nullptr || entry == nullptr || entry->name == nullptr) return;
    RecordingEntry e;
    e.name = entry->name;
    e.is_dir = entry->is_dir != 0;
    e.size = entry->size;
    e.mtime_ns = entry->mtime_ns;
    list->out->push_back(std::move(e));
}

uint32_t vph_api_version(void) { return VPH_API_VERSION; }

size_t vph_abi_versions(uint32_t* out, size_t cap) {
    const size_t n = sizeof visio_schema::plugin::kAbiVersions /
                     sizeof visio_schema::plugin::kAbiVersions[0];
    for (size_t i = 0; i < n && i < cap; ++i) out[i] = visio_schema::plugin::kAbiVersions[i];
    return n;
}

vph_host* vph_create(const vph_backend* backend, const vph_manifest* manifest,
                     const vph_limits* limits, const char* data_dir, const char* config_dir) {
    if (backend == nullptr || manifest == nullptr || limits == nullptr || data_dir == nullptr ||
        config_dir == nullptr) {
        return nullptr;
    }
    Manifest m;
    m.id = manifest->id ? manifest->id : "";
    m.abi_version = manifest->abi_version;
    m.outputs = Strings(manifest->outputs, manifest->output_count);
    m.network = manifest->network != 0;
    m.memory_kb = manifest->memory_kb;
    m.storage_kb = manifest->storage_kb;
    m.sounds = Strings(manifest->sounds, manifest->sound_count);
    Directories d;
    d.data = data_dir;
    d.config = config_dir;
    return new vph_host(*backend, std::move(m), visio_schema::plugin::LimitsFromC(*limits),
                        std::move(d));
}

void vph_destroy(vph_host* host) { delete host; }

int vph_start(vph_host* host, const uint8_t* module, size_t len) {
    return host->host.Start(module, len) ? 1 : 0;
}

void vph_post(vph_host* host, int32_t kind, int32_t handle, const uint8_t* payload, size_t len,
              int64_t value) {
    host->host.Post(kind, handle,
                    std::string(reinterpret_cast<const char*>(payload), payload ? len : 0),
                    value);
}

void vph_post_topic(vph_host* host, int32_t handle, const char* topic, const char* schema) {
    host->host.PostTopic(handle, topic, schema);
}

int vph_pump(vph_host* host, size_t max_events) { return host->host.Pump(max_events) ? 1 : 0; }
int vph_has_pending(const vph_host* host) { return host->host.HasPending() ? 1 : 0; }
int64_t vph_next_timer_ns(const vph_host* host) { return host->host.NextTimerNs(); }
void vph_revoke(vph_host* host, int host_fd) { host->host.Revoke(host_fd); }
void vph_shutdown(vph_host* host, int64_t ms_left) { host->host.Shutdown(ms_left); }

int vph_state(const vph_host* host) { return static_cast<int>(host->host.state()); }
const char* vph_last_error(const vph_host* host) { return host->host.last_error().c_str(); }
int vph_exit_code(const vph_host* host) { return host->host.exit_code(); }

void vph_counters_get(const vph_host* host, vph_counters* out) {
    const Counters& c = host->host.counters();
    out->calls = c.calls;
    out->instructions = c.instructions;
    out->max_instructions_per_call = c.max_instructions_per_call;
    out->init_instructions = c.init_instructions;
    out->storage_used_bytes = c.storage_used_bytes;
    out->messages_published = c.messages_published;
    out->events_delivered = c.events_delivered;
    out->events_dropped = c.events_dropped;
    out->log_lines_dropped = c.log_lines_dropped;
    out->peak_memory_kb = c.peak_memory_kb;
    out->traps = c.traps;
}

long vph_module_imports(const uint8_t* module, size_t len, char* buf, size_t cap) {
    std::string error;
    const std::vector<std::string> names = Host::ModuleImports(module, len, &error);
    std::string text;
    long rc;
    if (!error.empty()) {
        text = error;
        rc = -1;
    } else {
        for (const std::string& n : names) text += n + "\n";
        rc = static_cast<long>(text.size());
    }
    if (buf != nullptr && cap > 0) {
        const size_t n = text.size() < cap - 1 ? text.size() : cap - 1;
        std::memcpy(buf, text.data(), n);
        buf[n] = '\0';
    }
    return rc;
}

int vph_import_allowed(const char* module_dot_name) {
    return module_dot_name != nullptr && Host::ImportAllowed(module_dot_name) ? 1 : 0;
}

vph_digest* vph_digest_new(int32_t algorithm) {
    std::unique_ptr<Digester> d = Digester::Create(algorithm);
    if (!d) return nullptr;
    auto* out = new vph_digest;
    out->digester = std::move(d);
    return out;
}

void vph_digest_update(vph_digest* digest, const uint8_t* data, size_t len) {
    if (!digest->final) digest->digester->Update(data, len);
}

long vph_digest_final(vph_digest* digest, uint8_t* buf, size_t cap) {
    if (!digest->final) {
        digest->value = digest->digester->Final();
        digest->final = true;
    }
    const std::string& v = digest->value;
    if (buf != nullptr && cap >= v.size()) std::memcpy(buf, v.data(), v.size());
    return static_cast<long>(v.size());
}

void vph_digest_free(vph_digest* digest) { delete digest; }

}  // extern "C"
