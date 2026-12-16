// c_api_package.cc - the package rules and limit profiles of
// visio_plugin_host.h, over visio_schema/plugin/{package,profile}.hpp.
#include <cstring>
#include <string>
#include <vector>

#include "c_limits.hpp"
#include "package/checks.hpp"
#include "visio_schema/plugin/package.hpp"
#include "visio_schema/plugin/profile.hpp"
#include "visio_schema/plugin/visio_plugin_host.h"

namespace vp = visio_schema::plugin;

struct vph_profile {
    vp::Profile profile;
};

namespace {

// `text` into `buf`, truncated to `cap` and NUL-terminated; its length.
long Emit(const std::string& text, char* buf, size_t cap) {
    if (buf != nullptr && cap > 0) {
        const size_t n = text.size() < cap - 1 ? text.size() : cap - 1;
        std::memcpy(buf, text.data(), n);
        buf[n] = '\0';
    }
    return static_cast<long>(text.size());
}

long EmitError(const std::string& error, char* buf, size_t cap) {
    Emit(error, buf, cap);
    return -1;
}

std::string Lines(const std::vector<vp::Problem>& problems) {
    std::string out;
    for (const vp::Problem& p : problems) out += std::string(p.code) + "\t" + p.text + "\n";
    return out;
}

// The limits a caller passed: none (null), or decoded. False when they do not
// decode.
bool CallerLimits(const uint8_t* limits, size_t len, vp::PluginLimits& out, bool& given) {
    given = limits != nullptr;
    return !given || vp::DecodeLimits(limits, len, out);
}

}  // namespace

extern "C" {

long vph_manifest_problems(const uint8_t* manifest, size_t len, char* buf, size_t cap) {
    vp::PackageManifest m;
    if (!vp::DecodeManifest(manifest, len, m))
        return EmitError("the manifest cannot be decoded", buf, cap);
    std::vector<vp::Problem> problems;
    for (std::string& s : vp::ManifestProblems(m)) problems.push_back({vp::kInvalidPackage, s});
    return Emit(Lines(problems), buf, cap);
}

long vph_package_problems(const uint8_t* package, size_t len, const uint8_t* limits,
                          size_t limits_len, char* buf, size_t cap) {
    vp::PluginLimits lim;
    bool given = false;
    if (!CallerLimits(limits, limits_len, lim, given))
        return EmitError("the limits cannot be decoded", buf, cap);
    vp::MemorySource source(package, len);
    vp::Package pkg;
    std::string error;
    if (!vp::WalkPackage(source, pkg, error))
        return Emit(Lines({{vp::kInvalidPackage, error}}), buf, cap);
    return Emit(Lines(given ? vp::PackageProblems(pkg, lim) : vp::PackageProblems(pkg)), buf,
                cap);
}

long vph_package_verdict(const uint8_t* package, size_t len, const uint8_t* limits,
                         size_t limits_len, char* buf, size_t cap) {
    vp::PluginLimits lim;
    if (limits == nullptr || !vp::DecodeLimits(limits, limits_len, lim))
        return EmitError("the limits cannot be decoded", buf, cap);
    vp::MemorySource source(package, len);
    vp::Package pkg;
    const vp::Verdict v = vp::ReadPackage(source, lim, pkg);
    return Emit(v.ok ? std::string() : v.code + "\t" + v.message, buf, cap);
}

long vph_sound_name_problems(const char* name, char* buf, size_t cap) {
    if (name == nullptr) return EmitError("no name", buf, cap);
    const std::string problem = vp::SoundNameProblem(name);
    return Emit(problem.empty() ? std::string() : Lines({{vp::kInvalidPackage, problem}}), buf,
                cap);
}

vph_profile* vph_profile_parse(const char* text, char* error, size_t cap) {
    auto* p = new vph_profile;
    std::string why;
    if (text != nullptr && vp::ParseProfile(text, p->profile, why)) return p;
    delete p;
    Emit(text == nullptr ? "no text" : why, error, cap);
    return nullptr;
}

void vph_profile_free(vph_profile* profile) { delete profile; }

const char* vph_profile_name(const vph_profile* profile) { return profile->profile.name.c_str(); }

const char* vph_profile_description(const vph_profile* profile) {
    return profile->profile.description.c_str();
}

long vph_profile_limits(const vph_profile* profile, uint8_t* buf, size_t cap) {
    const std::string encoded = vp::EncodeLimits(profile->profile.limits);
    if (buf != nullptr && cap >= encoded.size()) std::memcpy(buf, encoded.data(), encoded.size());
    return static_cast<long>(encoded.size());
}

void vph_profile_runtime(const vph_profile* profile, vph_limits* out) {
    *out = vp::LimitsToC(profile->profile.runtime);
}

uint32_t vph_profile_instructions_per_ms(const vph_profile* profile) {
    return profile->profile.instructions_per_ms;
}

}  // extern "C"
