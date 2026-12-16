// profile.cc - see visio_schema/plugin/profile.hpp.
#include "visio_schema/plugin/profile.hpp"

#include <cerrno>
#include <cstring>
#include <fstream>
#include <set>
#include <sstream>

namespace visio_schema {
namespace plugin {

namespace {

// One integer key: where its value goes.
struct U32Key {
    const char* section;
    const char* key;
    void (*set)(Profile&, std::uint32_t);
};

// Every integer key of a profile, the one table of them. A [limits] key the
// host core also applies is copied into Profile::runtime after the parse.
const U32Key kU32Keys[] = {
    {"limits", "max_package_bytes", [](Profile& p, std::uint32_t v) { p.limits.max_package_bytes = v; }},
    {"limits", "max_memory_kb", [](Profile& p, std::uint32_t v) { p.limits.max_memory_kb = v; }},
    {"limits", "max_storage_kb", [](Profile& p, std::uint32_t v) { p.limits.max_storage_kb = v; }},
    {"limits", "cpu_budget_percent", [](Profile& p, std::uint32_t v) { p.limits.cpu_budget_percent = v; }},
    {"limits", "cpu_window_ms", [](Profile& p, std::uint32_t v) { p.limits.cpu_window_ms = v; }},
    {"limits", "max_http_in_flight", [](Profile& p, std::uint32_t v) { p.limits.max_http_in_flight = v; }},
    {"limits", "max_config_bytes", [](Profile& p, std::uint32_t v) { p.limits.max_config_bytes = v; }},
    {"limits", "max_output_topics", [](Profile& p, std::uint32_t v) { p.limits.max_output_topics = v; }},
    {"limits", "max_sound_bytes", [](Profile& p, std::uint32_t v) { p.limits.max_sound_bytes = v; }},
    {"runtime", "stack_kb", [](Profile& p, std::uint32_t v) { p.runtime.stack_kb = v; }},
    {"runtime", "instructions_per_call", [](Profile& p, std::uint32_t v) { p.runtime.instructions_per_call = v; }},
    {"runtime", "max_digests_in_flight", [](Profile& p, std::uint32_t v) { p.runtime.max_digests_in_flight = v; }},
    {"runtime", "max_timers", [](Profile& p, std::uint32_t v) { p.runtime.max_timers = v; }},
    {"runtime", "max_open_files", [](Profile& p, std::uint32_t v) { p.runtime.max_open_files = v; }},
    {"runtime", "queue_bytes", [](Profile& p, std::uint32_t v) { p.runtime.queue_bytes = v; }},
    {"runtime", "log_lines_per_second", [](Profile& p, std::uint32_t v) { p.runtime.log_lines_per_second = v; }},
    {"runtime", "publish_messages_per_second", [](Profile& p, std::uint32_t v) { p.runtime.publish_messages_per_second = v; }},
    {"runtime", "publish_bytes_per_second", [](Profile& p, std::uint32_t v) { p.runtime.publish_bytes_per_second = v; }},
    {"runtime", "commands_per_second", [](Profile& p, std::uint32_t v) { p.runtime.commands_per_second = v; }},
    {"measured", "instructions_per_ms", [](Profile& p, std::uint32_t v) { p.instructions_per_ms = v; }},
};

std::string Trimmed(const std::string& s) {
    const auto b = s.find_first_not_of(" \t\r");
    if (b == std::string::npos) return {};
    const auto e = s.find_last_not_of(" \t\r");
    return s.substr(b, e - b + 1);
}

// The line without its comment: a '#' outside a string.
std::string StripComment(const std::string& line) {
    bool quoted = false;
    for (std::size_t i = 0; i < line.size(); ++i) {
        if (line[i] == '"') quoted = !quoted;
        if (line[i] == '#' && !quoted) return line.substr(0, i);
    }
    return line;
}

bool ParseU32(const std::string& v, std::uint32_t& out) {
    std::uint64_t n = 0;
    bool any = false;
    for (char c : v) {
        if (c == '_' && any) continue;  // TOML allows 1_000
        if (c < '0' || c > '9') return false;
        n = n * 10 + static_cast<std::uint64_t>(c - '0');
        if (n > 0xffffffffull) return false;
        any = true;
    }
    if (!any) return false;
    out = static_cast<std::uint32_t>(n);
    return true;
}

bool ParseString(const std::string& v, std::string& out) {
    if (v.size() < 2 || v.front() != '"' || v.back() != '"') return false;
    out = v.substr(1, v.size() - 2);
    return out.find('"') == std::string::npos && out.find('\\') == std::string::npos;
}

// The items of a one-line "[a, b]".
bool ParseArray(const std::string& v, std::vector<std::string>& items) {
    if (v.size() < 2 || v.front() != '[' || v.back() != ']') return false;
    std::stringstream ss(v.substr(1, v.size() - 2));
    std::string item;
    while (std::getline(ss, item, ',')) {
        item = Trimmed(item);
        if (!item.empty()) items.push_back(item);
    }
    return true;
}

bool ReadList(const std::string& key, const std::string& value, Profile& out) {
    std::vector<std::string> items;
    if (!ParseArray(value, items)) return false;
    for (const std::string& item : items) {
        if (key == "abi_versions") {
            std::uint32_t n = 0;
            if (!ParseU32(item, n)) return false;
            out.limits.abi_versions.push_back(n);
            continue;
        }
        std::string s;
        if (!ParseString(item, s)) return false;
        out.limits.features.push_back(s);
    }
    return true;
}

// One key of a section. False when it is unknown or malformed.
bool ReadKey(const std::string& section, const std::string& key, const std::string& value,
             Profile& out) {
    if (section.empty() && key == "name") return ParseString(value, out.name);
    if (section.empty() && key == "description") return ParseString(value, out.description);
    if (section == "limits" && (key == "abi_versions" || key == "features"))
        return ReadList(key, value, out);
    for (const U32Key& k : kU32Keys) {
        if (section != k.section || key != k.key) continue;
        std::uint32_t n = 0;
        if (!ParseU32(value, n)) return false;
        k.set(out, n);
        return true;
    }
    return false;
}

// Every key a profile must set, as "section.key" ("name" at the top): the SDK
// holds a plugin to all of them, so a device must not run on a default.
std::string MissingKeys(const std::set<std::string>& seen) {
    std::vector<std::string> required = {"name", "limits.abi_versions", "limits.features"};
    for (const U32Key& k : kU32Keys) required.push_back(std::string(k.section) + "." + k.key);
    std::string missing;
    for (const std::string& key : required) {
        if (seen.count(key)) continue;
        missing += (missing.empty() ? "" : ", ") + key;
    }
    return missing;
}

}  // namespace

bool ParseProfile(const std::string& text, Profile& out, std::string& error) {
    out = Profile{};
    std::stringstream ss(text);
    std::string raw, section;
    std::set<std::string> seen;
    int line_no = 0;
    while (std::getline(ss, raw)) {
        ++line_no;
        const std::string line = Trimmed(StripComment(raw));
        if (line.empty()) continue;
        if (line.front() == '[') {
            section = line.size() > 2 && line.back() == ']' ? line.substr(1, line.size() - 2)
                                                             : std::string("?");
            continue;
        }
        const auto eq = line.find('=');
        const std::string key = Trimmed(line.substr(0, eq));
        const std::string value = eq == std::string::npos ? "" : Trimmed(line.substr(eq + 1));
        const std::string qualified = section.empty() ? key : section + "." + key;
        if (eq == std::string::npos || seen.count(qualified) ||
            !ReadKey(section, key, value, out)) {
            error = "line " + std::to_string(line_no) + ": " + line;
            return false;
        }
        seen.insert(qualified);
    }
    const std::string missing = MissingKeys(seen);
    if (!missing.empty()) {
        error = "incomplete profile, missing " + missing;
        return false;
    }
    if (out.name.empty() || out.limits.abi_versions.empty() || out.limits.cpu_window_ms == 0 ||
        out.limits.max_memory_kb == 0) {
        error = "incomplete profile";
        return false;
    }
    out.runtime.max_http_in_flight = out.limits.max_http_in_flight;
    out.runtime.max_output_topics = out.limits.max_output_topics;
    return true;
}

bool LoadProfile(const std::string& dir, const std::string& name, Profile& out,
                 std::string& error) {
    const std::string path = dir + "/" + name + ".toml";
    std::ifstream f(path, std::ios::binary);
    if (!f) {
        error = path + ": " + std::strerror(errno ? errno : ENOENT);
        return false;
    }
    std::string text;
    char buf[4096];
    // A profile is a few hundred bytes; past 64 KiB it is not one.
    while (f.read(buf, sizeof buf) || f.gcount() > 0) {
        text.append(buf, static_cast<std::size_t>(f.gcount()));
        if (text.size() > 64 * 1024) {
            error = path + ": larger than a profile";
            return false;
        }
    }
    if (!ParseProfile(text, out, error)) {
        error = path + ": " + error;
        return false;
    }
    if (out.name != name) {
        error = path + ": names profile " + out.name;
        return false;
    }
    return true;
}

}  // namespace plugin
}  // namespace visio_schema
