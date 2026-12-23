// visio_schema/plugin/package.hpp - a plugin package (.vplugin) and the rules
// it is held to: the one implementation of them.
//
// docs/plugin/manifest.md and docs/plugin/package.md state the rules; this is
// where they are checked. A device checks a package here at COMMIT, and the
// SDK checks it here at build (through visio_plugin_host.h), so a package that
// built is not refused for any of them. A client that checks before sending
// (the companion app) is held to the same verdicts by the golden corpus in
// tests/golden/plugin_package_vectors.txt.
//
// Lengths the proto states in characters are Unicode code points of the UTF-8
// text, and a string that is not UTF-8 is refused: "at most 64 characters"
// holds 64 Chinese characters as it holds 64 Latin ones.
//
// The package is walked in place through a PackageSource: the module (the bulk
// of it) is located, never read, so a check costs the manifest, descriptors
// and sounds in memory and nothing more. The module's own check (imports,
// exports, memory) needs the interpreter and is not here.
//
// The manifest, package and limits are decoded with the nanopb bindings: a
// consumer links nanopb's runtime and the generated
// visio_schema/v1/plugin/manifest.pb.c and visio_schema/v1/control/plugin.pb.c,
// compiled with PB_ENABLE_MALLOC.
#ifndef VISIO_SCHEMA_PLUGIN_PACKAGE_HPP
#define VISIO_SCHEMA_PLUGIN_PACKAGE_HPP

#include <cstddef>
#include <cstdint>
#include <string>
#include <utility>
#include <vector>

#include "visio_schema/plugin/profile.hpp"  // PluginLimits

// nanopb's PluginLimits (visio_schema/v1/control/plugin.pb.h).
struct _visio_schema_v1_control_PluginLimits;

namespace visio_schema {
namespace plugin {

// The error codes a refusal carries (docs/protocol/plugins.md section 3).
inline constexpr const char* kInvalidPackage = "invalid_package";
inline constexpr const char* kAbiUnsupported = "abi_unsupported";
inline constexpr const char* kExceedsLimits = "exceeds_limits";

// The package format this code reads (PluginPackage.format).
inline constexpr std::uint32_t kPackageFormat = 1;

// visio_schema.v1.plugin.PluginManifest, decoded.
struct PackageManifest {
    struct Subscription {
        std::string topic;
        std::uint32_t max_rate_hz = 0;
    };
    struct Output {
        std::string topic;
        std::string schema_name;
    };
    struct Setting {
        std::string key, label;
        std::uint32_t type = 0;  // Setting.Type
        bool secret = false;
        std::string default_value, description;
    };
    std::string id, name, version, author, description;
    std::uint32_t abi_version = 0;
    std::vector<Subscription> subscribe;
    std::vector<Output> outputs;
    bool network = false;
    std::uint32_t memory_kb = 0, storage_kb = 0;
    std::vector<Setting> settings;
    std::vector<std::string> required_features;
    bool record_switch = false;

    const Setting* setting(const std::string& key) const;
};

// A package, walked.
struct Package {
    std::uint32_t format = 0;
    std::string manifest_bytes;  // as encoded, kept for the runtime
    PackageManifest manifest;
    std::uint64_t file_size = 0;
    std::uint64_t module_offset = 0, module_size = 0;
    std::string descriptors;  // a FileDescriptorSet, --include_imports
    std::vector<std::pair<std::string, std::string>> sounds;  // name, WAV
};

// Where a package's bytes are read from.
class PackageSource {
 public:
    virtual ~PackageSource() = default;
    virtual std::uint64_t Size() const = 0;
    // Exactly `n` bytes at `offset`, or false.
    virtual bool Read(std::uint64_t offset, void* buf, std::size_t n) = 0;
};

// A package in memory. Keeps a pointer: `data` must outlive it.
class MemorySource : public PackageSource {
 public:
    MemorySource(const void* data, std::size_t size)
        : data_(static_cast<const std::uint8_t*>(data)), size_(size) {}
    std::uint64_t Size() const override { return size_; }
    bool Read(std::uint64_t offset, void* buf, std::size_t n) override;

 private:
    const std::uint8_t* data_;
    std::size_t size_;
};

// A package in an open file, read with pread. Size() is its size at
// construction; error() is the errno of a failed fstat, else 0.
class FdSource : public PackageSource {
 public:
    explicit FdSource(int fd);
    std::uint64_t Size() const override { return size_; }
    bool Read(std::uint64_t offset, void* buf, std::size_t n) override;
    int error() const { return error_; }

 private:
    int fd_;
    std::uint64_t size_ = 0;
    int error_ = 0;
};

// One rule a package breaks: the error code a device refuses it with, and the
// rule as a sentence.
struct Problem {
    const char* code;
    std::string text;
};

// A device's answer at install: ok, or refused with a code and the sentences
// of every problem with that code, joined by "; ".
struct Verdict {
    bool ok = true;
    std::string code;
    std::string message;
};

// An encoded PluginManifest. False when malformed.
bool DecodeManifest(const void* data, std::size_t len, PackageManifest& out);
inline bool DecodeManifest(const std::string& bytes, PackageManifest& out) {
    return DecodeManifest(bytes.data(), bytes.size(), out);
}

// An encoded PluginLimits. False when malformed.
bool DecodeLimits(const void* data, std::size_t len, PluginLimits& out);
// PluginLimits, encoded; empty when it cannot be.
std::string EncodeLimits(const PluginLimits& limits);
// nanopb's PluginLimits for `limits`, for a message that carries one
// (PluginState.limits). Its FT_POINTER fields borrow `limits` and `features`,
// which this fills: both must outlive the encode, unchanged.
void FillLimits(const PluginLimits& limits, std::vector<const char*>& features,
                _visio_schema_v1_control_PluginLimits& out);

// Walk the package: the format, the manifest, the module's place, the
// descriptors and the sounds. False with `error` when it is not a package
// this code reads (an invalid_package of its own).
bool WalkPackage(PackageSource& source, Package& out, std::string& error);

// The rules a manifest breaks (invalid_package), as sentences.
std::vector<std::string> ManifestProblems(const PackageManifest& m);
// Every rule a walked package breaks, in the order a device weighs them: its
// manifest, sounds and output schemas (invalid_package), then its ABI and
// required features (abi_unsupported), then `limits` (exceeds_limits).
std::vector<Problem> PackageProblems(const Package& pkg,
                                     const PluginLimits& limits);
// The same without a device: the invalid_package rules only.
std::vector<Problem> PackageProblems(const Package& pkg);

// What a device answers at install: the size gate, the walk, then the first
// code among PackageProblems.
Verdict ReadPackage(PackageSource& source, const PluginLimits& limits,
                    Package& out);

// A sound's name: [a-z0-9_], at most 32 characters. The package is checked
// against it and play_sound asks by it, so it never names a path.
bool IsSoundName(const std::string& name);
// All settings' keys and default values together, in bytes, as PluginLimits
// counts them.
std::size_t ConfigBytes(const PackageManifest& m);
// Unicode code points in UTF-8 `s`; false when `s` is not UTF-8.
bool Utf8Length(const std::string& s, std::size_t& out);
// The message types a FileDescriptorSet defines at top level,
// package-qualified.
std::vector<std::string> DescriptorTypes(const std::string& fds);
// The FileDescriptorSet a channel of `schema_name` announces: visio-schema's
// or foxglove's own, else `descriptors` when it defines the type, else empty.
std::string SchemaFor(const std::string& schema_name,
                      const std::string& descriptors);

}  // namespace plugin
}  // namespace visio_schema

#endif  // VISIO_SCHEMA_PLUGIN_PACKAGE_HPP
