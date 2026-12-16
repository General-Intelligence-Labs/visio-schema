// checks.cc - what a walked package is checked for beyond its manifest: its
// sounds, its output schemas, the device's ABI and features, and its limits.
// See visio_schema/plugin/package.hpp.
#include <pb_decode.h>

#include <algorithm>
#include <cstring>
#include <set>

#include "checks.hpp"
#include "text.hpp"
#include "visio_schema/plugin/package.hpp"
#include "visio_schema/wire/schema_blobs.gen.hpp"  // FileDescriptorSetFor

namespace visio_schema {
namespace plugin {

namespace {

// google/protobuf/descriptor.proto's field numbers (stable since proto2):
// there are no nanopb bindings for descriptor.proto, and these four are all
// the walk needs.
constexpr std::uint32_t kSetFile = 1;          // FileDescriptorSet.file
constexpr std::uint32_t kFilePackage = 2;      // FileDescriptorProto.package
constexpr std::uint32_t kFileMessageType = 4;  // FileDescriptorProto.message_type
constexpr std::uint32_t kMessageName = 1;      // DescriptorProto.name

// Each length-delimited field of `bytes`, by tag, in order. False at the
// first malformed byte, or when `fn` returns false.
template <typename F>
bool ForEachBytesField(const std::string& bytes, F&& fn) {
    pb_istream_t s =
        pb_istream_from_buffer(reinterpret_cast<const pb_byte_t*>(bytes.data()), bytes.size());
    while (s.bytes_left > 0) {
        pb_wire_type_t type;
        std::uint32_t tag = 0, n = 0;
        bool eof = false;
        if (!pb_decode_tag(&s, &type, &tag, &eof) || tag == 0) return false;
        if (type != PB_WT_STRING) {
            if (!pb_skip_field(&s, type)) return false;
            continue;
        }
        if (!pb_decode_varint32(&s, &n) || n > s.bytes_left) return false;
        std::string value(n, '\0');
        if (!pb_read(&s, reinterpret_cast<pb_byte_t*>(&value[0]), n)) return false;
        if (!fn(tag, value)) return false;
    }
    return true;
}

// A FileDescriptorProto's top-level message types, package-qualified, onto
// `types`. False when it does not decode.
bool FileMessageTypes(const std::string& file, std::vector<std::string>& types) {
    std::string package;
    std::vector<std::string> names;
    const bool ok = ForEachBytesField(file, [&](std::uint32_t tag, const std::string& v) {
        if (tag == kFilePackage) package = v;
        if (tag != kFileMessageType) return true;
        names.emplace_back();
        return ForEachBytesField(v, [&](std::uint32_t t, const std::string& n) {
            if (t == kMessageName) names.back() = n;
            return true;
        });
    });
    if (!ok) return false;
    for (const std::string& n : names) types.push_back(package.empty() ? n : package + "." + n);
    return true;
}

// DescriptorTypes, or false when the set does not decode: a package's
// descriptors are refused whole, never read as far as they go.
bool DecodeDescriptorTypes(const std::string& fds, std::vector<std::string>& types) {
    return ForEachBytesField(fds, [&](std::uint32_t tag, const std::string& file) {
        return tag != kSetFile || FileMessageTypes(file, types);
    });
}

std::uint32_t Le16(const std::uint8_t* p) { return p[0] | (std::uint32_t{p[1]} << 8); }
std::uint32_t Le32(const std::uint8_t* p) { return Le16(p) | (Le16(p + 2) << 16); }

// A WAV's format: (audio format, channels, sample rate, bits per sample).
struct WavFormat {
    std::uint32_t audio = 0, channels = 0, rate = 0, bits = 0;
};

// The chunk walk: a `fmt ` chunk, then a `data` chunk, none cut short. False
// with `why` naming what is wrong.
bool ReadWavFormat(const std::string& wav, WavFormat& fmt, std::string& why) {
    const auto* d = reinterpret_cast<const std::uint8_t*>(wav.data());
    const std::size_t len = wav.size();
    if (len < 44 || std::memcmp(d, "RIFF", 4) != 0 || std::memcmp(d + 8, "WAVE", 4) != 0)
        return Fail(why, "not a RIFF/WAVE file");
    bool have_fmt = false;
    std::size_t pos = 12;
    while (pos + 8 <= len) {
        const std::uint32_t size = Le32(d + pos + 4);
        const std::size_t body = pos + 8;
        // Against what is left: `body + size` wraps a 32-bit size_t.
        if (size > len - body) return Fail(why, "truncated chunk");
        const bool is_fmt = std::memcmp(d + pos, "fmt ", 4) == 0;
        if (is_fmt && size < 16) return Fail(why, "unsupported format (need PCM S16LE)");
        if (is_fmt) {
            fmt = {Le16(d + body), Le16(d + body + 2), Le32(d + body + 4), Le16(d + body + 14)};
            have_fmt = true;
        }
        if (std::memcmp(d + pos, "data", 4) == 0)
            return have_fmt || Fail(why, "data chunk before fmt");
        pos = body + size + (size & 1);
    }
    why = have_fmt ? "no data chunk" : "no fmt chunk";
    return false;
}

std::string SoundProblem(const std::string& wav) {
    WavFormat f;
    std::string why;
    if (!ReadWavFormat(wav, f, why)) return why;
    if (f.audio == 1 && f.channels == 1 && f.rate == 16000 && f.bits == 16) return {};
    return "format " + std::to_string(f.audio) + ", " + std::to_string(f.channels) +
           " channel(s), " + std::to_string(f.rate) + " Hz, " + std::to_string(f.bits) +
           "-bit; it must be PCM, mono, 16000 Hz, 16-bit";
}

// Each sound: a valid name, once, and a 16 kHz mono 16-bit PCM WAV.
void SoundProblems(const Package& pkg, std::vector<Problem>& p) {
    std::set<std::string> names;
    for (const auto& [name, wav] : pkg.sounds) {
        const std::string what = "sound " + Quote(name) + ": ";
        std::string bad_name = SoundNameProblem(name);
        if (!bad_name.empty()) p.push_back({kInvalidPackage, std::move(bad_name)});
        if (!names.insert(name).second) p.push_back({kInvalidPackage, what + "listed twice"});
        const std::string problem = SoundProblem(wav);
        if (!problem.empty()) p.push_back({kInvalidPackage, what + problem});
    }
}

template <typename T>
bool Contains(const std::vector<T>& v, const T& x) {
    return std::find(v.begin(), v.end(), x) != v.end();
}

// Each output's schema is visio-schema's, foxglove's or the package's own.
// Descriptors that do not decode are the one problem: which types they define
// cannot be told.
void SchemaProblems(const Package& pkg, std::vector<Problem>& p) {
    std::vector<std::string> own;
    if (!DecodeDescriptorTypes(pkg.descriptors, own)) {
        p.push_back({kInvalidPackage, "descriptors cannot be decoded"});
        return;
    }
    for (const auto& out : pkg.manifest.outputs) {
        if (out.schema_name.empty() || Contains(own, out.schema_name) ||
            !visio_schema::wire::FileDescriptorSetFor(out.schema_name).empty())
            continue;
        p.push_back({kInvalidPackage, "output " + Quote(out.topic) + ": schema " +
                                          Quote(out.schema_name) +
                                          " is not a visio-schema or foxglove type, nor one "
                                          "of the plugin's protos"});
    }
}

void AbiProblems(const PackageManifest& m, const PluginLimits& lim, std::vector<Problem>& p) {
    if (!Contains(lim.abi_versions, m.abi_version)) {
        std::string runs;
        for (const std::uint32_t v : lim.abi_versions)
            runs += (runs.empty() ? "" : ", ") + std::to_string(v);
        p.push_back({kAbiUnsupported, "ABI " + std::to_string(m.abi_version) +
                                          " is not one it runs (" +
                                          (runs.empty() ? "none" : runs) + ")"});
    }
    std::string missing;
    for (const std::string& f : m.required_features) {
        if (!Contains(lim.features, f)) missing += (missing.empty() ? "" : ", ") + f;
    }
    if (!missing.empty())
        p.push_back({kAbiUnsupported, "required features it lacks: " + missing});
}

void LimitProblems(const Package& pkg, const PluginLimits& lim, std::vector<Problem>& p) {
    std::uint64_t sound_bytes = 0;
    for (const auto& s : pkg.sounds) sound_bytes += s.second.size();
    const auto over = [&p](const char* what, std::uint64_t value, std::uint64_t ceiling,
                           const char* unit) {
        if (value <= ceiling) return;
        p.push_back({kExceedsLimits, std::string(what) + " " + std::to_string(value) + unit +
                                         " is over its " + std::to_string(ceiling) + unit});
    };
    const PackageManifest& m = pkg.manifest;
    over("package", pkg.file_size, lim.max_package_bytes, " bytes");
    over("resources.memory_kb", m.memory_kb, lim.max_memory_kb, " KiB");
    over("resources.storage_kb", m.storage_kb, lim.max_storage_kb, " KiB");
    over("outputs", m.outputs.size(), lim.max_output_topics, "");
    over("sounds", sound_bytes, lim.max_sound_bytes, " bytes");
    over("settings", ConfigBytes(m), lim.max_config_bytes, " bytes");
}

}  // namespace

std::string SoundNameProblem(const std::string& name) {
    if (IsSoundName(name)) return {};
    return "sound " + Quote(name) + ": [a-z0-9_], at most 32 characters";
}

// A set that does not decode defines none.
std::vector<std::string> DescriptorTypes(const std::string& fds) {
    std::vector<std::string> types;
    if (!DecodeDescriptorTypes(fds, types)) types.clear();
    return types;
}

std::string SchemaFor(const std::string& schema_name, const std::string& descriptors) {
    const std::string_view own = visio_schema::wire::FileDescriptorSetFor(schema_name);
    if (!own.empty()) return std::string(own);
    if (Contains(DescriptorTypes(descriptors), schema_name)) return descriptors;
    return {};
}

std::vector<Problem> PackageProblems(const Package& pkg) {
    std::vector<Problem> p;
    for (std::string& s : ManifestProblems(pkg.manifest)) p.push_back({kInvalidPackage, std::move(s)});
    SoundProblems(pkg, p);
    SchemaProblems(pkg, p);
    return p;
}

std::vector<Problem> PackageProblems(const Package& pkg, const PluginLimits& limits) {
    std::vector<Problem> p = PackageProblems(pkg);
    AbiProblems(pkg.manifest, limits, p);
    LimitProblems(pkg, limits, p);
    return p;
}

}  // namespace plugin
}  // namespace visio_schema
