// walk.cc - a package walked in place with nanopb, and the device's verdict.
// See visio_schema/plugin/package.hpp.
#include <pb_decode.h>
#include <sys/stat.h>
#include <unistd.h>

#include <cerrno>
#include <cstring>

#include "text.hpp"
#include "visio_schema/plugin/package.hpp"
#include "visio_schema/v1/plugin/manifest.pb.h"

namespace visio_schema {
namespace plugin {

namespace {

constexpr std::size_t kMaxManifestBytes = 64 * 1024;
constexpr std::size_t kMaxDescriptorBytes = 256 * 1024;

// Where the walk is: nanopb's stream state, read through the source.
struct Cursor {
    PackageSource* source;
    std::uint64_t pos;
};

bool ReadAtCursor(pb_istream_t* stream, pb_byte_t* buf, std::size_t n) {
    auto* c = static_cast<Cursor*>(stream->state);
    if (!c->source->Read(c->pos, buf, n)) return false;
    c->pos += n;
    return true;
}

// Past `n` bytes without reading them: how the module is located, not read.
void Skip(pb_istream_t& stream, std::uint64_t n) {
    static_cast<Cursor*>(stream.state)->pos += n;
    stream.bytes_left -= static_cast<std::size_t>(n);
}

bool ReadInto(pb_istream_t& stream, std::uint32_t n, std::string& out) {
    out.assign(n, '\0');
    return pb_read(&stream, reinterpret_cast<pb_byte_t*>(&out[0]), n);
}

// A callback string or bytes field, taken whole.
bool TakeString(pb_istream_t* stream, const pb_field_t*, void** arg) {
    auto* out = static_cast<std::string*>(*arg);
    out->assign(stream->bytes_left, '\0');
    return pb_read(stream, reinterpret_cast<pb_byte_t*>(&(*out)[0]), stream->bytes_left);
}

bool DecodeSound(const std::string& body, std::pair<std::string, std::string>& sound) {
    visio_schema_v1_plugin_PluginPackage_Sound pb = visio_schema_v1_plugin_PluginPackage_Sound_init_zero;
    pb.name.funcs.decode = &TakeString;
    pb.name.arg = &sound.first;
    pb.wav.funcs.decode = &TakeString;
    pb.wav.arg = &sound.second;
    pb_istream_t is =
        pb_istream_from_buffer(reinterpret_cast<const pb_byte_t*>(body.data()), body.size());
    return pb_decode(&is, visio_schema_v1_plugin_PluginPackage_Sound_fields, &pb);
}

// One length-delimited PluginPackage field, `n` bytes long. The package's size
// cap bounds what the manifest, descriptors and sounds hold in memory together.
bool BytesField(pb_istream_t& s, std::uint32_t tag, std::uint32_t n, Package& out,
                std::string& error) {
    std::string body;
    switch (tag) {
        case visio_schema_v1_plugin_PluginPackage_manifest_tag:
            if (n > kMaxManifestBytes) return Fail(error, "the manifest is over 64 KiB");
            if (!ReadInto(s, n, out.manifest_bytes) ||
                !DecodeManifest(out.manifest_bytes, out.manifest))
                return Fail(error, "the manifest cannot be decoded");
            return true;
        case visio_schema_v1_plugin_PluginPackage_module_tag:
            out.module_offset = static_cast<Cursor*>(s.state)->pos;
            out.module_size = n;
            Skip(s, n);
            return true;
        case visio_schema_v1_plugin_PluginPackage_descriptors_tag:
            if (n > kMaxDescriptorBytes) return Fail(error, "descriptors are over 256 KiB");
            return ReadInto(s, n, out.descriptors) || Fail(error, "truncated");
        case visio_schema_v1_plugin_PluginPackage_sounds_tag:
            out.sounds.emplace_back();
            if (!ReadInto(s, n, body) || !DecodeSound(body, out.sounds.back()))
                return Fail(error, "a sound cannot be decoded");
            return true;
        default:
            Skip(s, n);
            return true;
    }
}

bool WalkFields(pb_istream_t& s, Package& out, std::string& error) {
    while (s.bytes_left > 0) {
        pb_wire_type_t type;
        std::uint32_t tag = 0, n = 0;
        bool eof = false;
        if (!pb_decode_tag(&s, &type, &tag, &eof) || eof)
            return Fail(error, "not a plugin package");
        if (type != PB_WT_STRING && tag == visio_schema_v1_plugin_PluginPackage_format_tag) {
            if (type != PB_WT_VARINT || !pb_decode_varint32(&s, &out.format))
                return Fail(error, "not a plugin package");
            continue;
        }
        if (type != PB_WT_STRING) {
            if (!pb_skip_field(&s, type)) return Fail(error, "not a plugin package");
            continue;
        }
        if (!pb_decode_varint32(&s, &n)) return Fail(error, "not a plugin package");
        if (n > s.bytes_left) return Fail(error, "truncated");
        if (!BytesField(s, tag, n, out, error)) return false;
    }
    return true;
}

}  // namespace

bool MemorySource::Read(std::uint64_t offset, void* buf, std::size_t n) {
    if (offset > size_ || n > size_ - offset) return false;
    if (n) std::memcpy(buf, data_ + offset, n);
    return true;
}

FdSource::FdSource(int fd) : fd_(fd) {
    struct stat st {};
    if (::fstat(fd, &st) != 0) {
        error_ = errno;
        return;
    }
    size_ = static_cast<std::uint64_t>(st.st_size);
}

bool FdSource::Read(std::uint64_t offset, void* buf, std::size_t n) {
    auto* p = static_cast<char*>(buf);
    std::size_t got = 0;
    while (got < n) {
        const ssize_t r = ::pread(fd_, p + got, n - got, static_cast<off_t>(offset + got));
        if (r < 0 && errno == EINTR) continue;
        if (r <= 0) return false;
        got += static_cast<std::size_t>(r);
    }
    return true;
}

bool WalkPackage(PackageSource& source, Package& out, std::string& error) {
    out = Package{};
    out.file_size = source.Size();
    Cursor cursor{&source, 0};
    pb_istream_t s{};
    s.callback = &ReadAtCursor;
    s.state = &cursor;
    s.bytes_left = static_cast<std::size_t>(out.file_size);
    if (s.bytes_left != out.file_size) return Fail(error, "too large");
    if (!WalkFields(s, out, error)) return false;
    if (out.format != kPackageFormat) {
        error = "package format " + std::to_string(out.format) + "; this reads " +
                std::to_string(kPackageFormat);
        return false;
    }
    if (out.manifest_bytes.empty() || out.module_size == 0) {
        error = "no manifest or no module";
        return false;
    }
    return true;
}

Verdict ReadPackage(PackageSource& source, const PluginLimits& limits, Package& out) {
    out = Package{};
    const std::uint64_t size = source.Size();
    // Before anything is read: the size alone refuses a package too large.
    if (size > limits.max_package_bytes)
        return {false, kExceedsLimits,
                "package " + std::to_string(size) + " bytes is over its " +
                    std::to_string(limits.max_package_bytes) + " bytes"};
    std::string error;
    if (!WalkPackage(source, out, error)) return {false, kInvalidPackage, error};
    const std::vector<Problem> problems = PackageProblems(out, limits);
    if (problems.empty()) return {};
    Verdict v{false, problems.front().code, {}};
    for (const Problem& p : problems) {
        if (std::strcmp(p.code, v.code.c_str()) != 0) continue;
        v.message += (v.message.empty() ? "" : "; ") + p.text;
    }
    return v;
}

}  // namespace plugin
}  // namespace visio_schema
