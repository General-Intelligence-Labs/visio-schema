// manifest.cc - the manifest: decoded with the nanopb bindings, and its rules
// (docs/plugin/manifest.md). See visio_schema/plugin/package.hpp.
#include <pb_decode.h>

#include <regex>
#include <set>

#include "text.hpp"
#include "visio_schema/plugin/package.hpp"
#include "visio_schema/v1/plugin/manifest.pb.h"

namespace visio_schema {
namespace plugin {

namespace {

using PbManifest = visio_schema_v1_plugin_PluginManifest;

std::string Str(const char* s) { return s ? std::string(s) : std::string(); }

void Copy(const PbManifest& pb, PackageManifest& m) {
    m.id = Str(pb.id);
    m.name = Str(pb.name);
    m.version = Str(pb.version);
    m.author = Str(pb.author);
    m.description = Str(pb.description);
    m.abi_version = pb.abi_version;
    for (pb_size_t i = 0; i < pb.subscribe_count; ++i)
        m.subscribe.push_back({Str(pb.subscribe[i].topic), pb.subscribe[i].max_rate_hz});
    for (pb_size_t i = 0; i < pb.outputs_count; ++i)
        m.outputs.push_back({Str(pb.outputs[i].topic), Str(pb.outputs[i].schema_name)});
    m.network = pb.network;
    m.memory_kb = pb.resources.memory_kb;
    m.storage_kb = pb.resources.storage_kb;
    for (pb_size_t i = 0; i < pb.settings_count; ++i) {
        const auto& s = pb.settings[i];
        m.settings.push_back({Str(s.key), Str(s.label), static_cast<std::uint32_t>(s.type),
                              s.secret, Str(s.default_value), Str(s.description)});
    }
    for (pb_size_t i = 0; i < pb.required_features_count; ++i)
        m.required_features.push_back(Str(pb.required_features[i]));
    m.record_switch = pb.record_switch;
}

bool IsSegment(const std::string& s) {
    if (s.empty()) return false;
    for (const char c : s) {
        if (!((c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_')) return false;
    }
    return true;
}

bool ValidOutputTopic(const std::string& topic) {
    if (topic.size() > 64) return false;
    std::size_t start = 0;
    while (true) {
        const auto slash = topic.find('/', start);
        const std::string seg = topic.substr(start, slash - start);
        if (seg != "*" && !IsSegment(seg)) return false;
        if (slash == std::string::npos) return true;
        start = slash + 1;
    }
}

// Text of at most `max` characters (code points); a non-UTF-8 string fails.
bool FitsChars(const std::string& s, std::size_t max) {
    std::size_t n = 0;
    return Utf8Length(s, n) && n <= max;
}

// Bytes of a code point's continuation, from its lead byte; -1 for a byte
// that cannot lead one.
int Continuations(unsigned char lead) {
    if (lead < 0x80) return 0;
    if (lead >= 0xc2 && lead <= 0xdf) return 1;
    if (lead >= 0xe0 && lead <= 0xef) return 2;
    if (lead >= 0xf0 && lead <= 0xf4) return 3;
    return -1;
}

// The code point at `p` (its lead and `n` continuations) is the shortest
// form, not a surrogate and at most U+10FFFF.
bool WellFormed(const unsigned char* p, int n) {
    std::uint32_t cp = p[0] & (0x3f >> n);
    for (int i = 1; i <= n; ++i) {
        if ((p[i] & 0xc0) != 0x80) return false;
        cp = (cp << 6) | (p[i] & 0x3f);
    }
    static const std::uint32_t kMin[] = {0, 0x80, 0x800, 0x10000};
    return cp >= kMin[n] && cp <= 0x10ffff && (cp < 0xd800 || cp > 0xdfff);
}

void OutputProblems(const PackageManifest& m, std::vector<std::string>& p) {
    std::set<std::string> names;
    for (const auto& out : m.outputs) {
        if (!ValidOutputTopic(out.topic))
            p.push_back("output " + Quote(out.topic) +
                        ": segments of [a-z0-9_] or '*', at most 64 characters");
        if (out.schema_name.empty()) p.push_back("output " + Quote(out.topic) + ": no schema_name");
        if (!names.insert(out.topic).second)
            p.push_back("output " + Quote(out.topic) + ": listed twice");
    }
}

void SettingProblems(const PackageManifest& m, std::vector<std::string>& p) {
    std::set<std::string> keys;
    for (const auto& s : m.settings) {
        const std::string what = "setting " + Quote(s.key);
        if (!IsSegment(s.key) || s.key.size() > 32)
            p.push_back(what + ": [a-z0-9_], at most 32 characters");
        if (!FitsChars(s.label, 64)) p.push_back(what + ": label at most 64 characters");
        if (!FitsChars(s.description, 256))
            p.push_back(what + ": description at most 256 characters");
        if (!keys.insert(s.key).second) p.push_back(what + ": listed twice");
    }
}

}  // namespace

bool Utf8Length(const std::string& s, std::size_t& out) {
    const auto* p = reinterpret_cast<const unsigned char*>(s.data());
    const std::size_t len = s.size();
    std::size_t n = 0;
    for (std::size_t i = 0; i < len; ++n) {
        const int extra = Continuations(p[i]);
        if (extra < 0 || static_cast<std::size_t>(extra) > len - i - 1) return false;
        if (extra > 0 && !WellFormed(p + i, extra)) return false;
        i += static_cast<std::size_t>(extra) + 1;
    }
    out = n;
    return true;
}

const PackageManifest::Setting* PackageManifest::setting(const std::string& key) const {
    for (const Setting& s : settings)
        if (s.key == key) return &s;
    return nullptr;
}

bool DecodeManifest(const void* data, std::size_t len, PackageManifest& out) {
    out = PackageManifest{};
    PbManifest pb = visio_schema_v1_plugin_PluginManifest_init_zero;
    pb_istream_t is = pb_istream_from_buffer(static_cast<const pb_byte_t*>(data), len);
    const bool ok = pb_decode(&is, visio_schema_v1_plugin_PluginManifest_fields, &pb);
    // Released either way: a failed decode may have allocated part of it.
    if (ok) Copy(pb, out);
    pb_release(visio_schema_v1_plugin_PluginManifest_fields, &pb);
    return ok;
}

std::vector<std::string> ManifestProblems(const PackageManifest& m) {
    static const std::regex id_re("^[a-z0-9-]+(\\.[a-z0-9-]+)+$");
    static const std::regex semver_re(
        "^[0-9]+\\.[0-9]+\\.[0-9]+(-[0-9A-Za-z.-]+)?(\\+[0-9A-Za-z.-]+)?$");
    std::vector<std::string> p;
    if (!std::regex_match(m.id, id_re) || m.id.size() > 64)
        p.push_back("id " + Quote(m.id) +
                    ": reverse-DNS, lowercase, at most 64 characters (e.g. com.example.motion)");
    if (m.name.empty() || !FitsChars(m.name, 64)) p.push_back("name: 1 to 64 characters");
    if (!std::regex_match(m.version, semver_re))
        p.push_back("version " + Quote(m.version) + ": a semantic version, e.g. 1.0.0");
    if (!FitsChars(m.author, 64)) p.push_back("author: at most 64 characters");
    if (!FitsChars(m.description, 512)) p.push_back("description: at most 512 characters");
    if (m.memory_kb == 0)
        p.push_back("resources.memory_kb: say how much memory the plugin may grow to");
    for (const auto& sub : m.subscribe)
        if (sub.topic.empty()) p.push_back("subscribe: an empty topic");
    OutputProblems(m, p);
    SettingProblems(m, p);
    return p;
}

bool IsSoundName(const std::string& name) { return IsSegment(name) && name.size() <= 32; }

std::size_t ConfigBytes(const PackageManifest& m) {
    std::size_t n = 0;
    for (const auto& s : m.settings) n += s.key.size() + s.default_value.size();
    return n;
}

}  // namespace plugin
}  // namespace visio_schema
