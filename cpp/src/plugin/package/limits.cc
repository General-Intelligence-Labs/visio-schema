// limits.cc - PluginLimits on the wire, with the nanopb bindings. See
// visio_schema/plugin/package.hpp.
#include <pb_decode.h>
#include <pb_encode.h>

#include "visio_schema/plugin/package.hpp"
#include "visio_schema/v1/control/plugin.pb.h"

namespace visio_schema {
namespace plugin {

namespace {

using PbLimits = visio_schema_v1_control_PluginLimits;

void Copy(const PbLimits& pb, PluginLimits& out) {
    out.abi_versions.assign(pb.abi_versions, pb.abi_versions + pb.abi_versions_count);
    for (pb_size_t i = 0; i < pb.features_count; ++i)
        out.features.emplace_back(pb.features[i] ? pb.features[i] : "");
    out.max_package_bytes = pb.max_package_bytes;
    out.max_memory_kb = pb.max_memory_kb;
    out.max_storage_kb = pb.max_storage_kb;
    out.cpu_budget_percent = pb.cpu_budget_percent;
    out.cpu_window_ms = pb.cpu_window_ms;
    out.max_http_in_flight = pb.max_http_in_flight;
    out.max_config_bytes = pb.max_config_bytes;
    out.max_output_topics = pb.max_output_topics;
    out.max_sound_bytes = pb.max_sound_bytes;
}

}  // namespace

bool DecodeLimits(const void* data, std::size_t len, PluginLimits& out) {
    out = PluginLimits{};
    PbLimits pb = visio_schema_v1_control_PluginLimits_init_zero;
    pb_istream_t is = pb_istream_from_buffer(static_cast<const pb_byte_t*>(data), len);
    const bool ok = pb_decode(&is, visio_schema_v1_control_PluginLimits_fields, &pb);
    // Released either way: a failed decode may have allocated part of it.
    if (ok) Copy(pb, out);
    pb_release(visio_schema_v1_control_PluginLimits_fields, &pb);
    return ok;
}

void FillLimits(const PluginLimits& l, std::vector<const char*>& features, PbLimits& pb) {
    // An encode only reads what the FT_POINTER fields point at.
    features.clear();
    for (const std::string& f : l.features) features.push_back(f.c_str());
    pb = visio_schema_v1_control_PluginLimits_init_zero;
    pb.abi_versions_count = static_cast<pb_size_t>(l.abi_versions.size());
    pb.abi_versions =
        l.abi_versions.empty() ? nullptr : const_cast<std::uint32_t*>(l.abi_versions.data());
    pb.features_count = static_cast<pb_size_t>(features.size());
    pb.features = features.empty() ? nullptr : const_cast<char**>(features.data());
    pb.max_package_bytes = l.max_package_bytes;
    pb.max_memory_kb = l.max_memory_kb;
    pb.max_storage_kb = l.max_storage_kb;
    pb.cpu_budget_percent = l.cpu_budget_percent;
    pb.cpu_window_ms = l.cpu_window_ms;
    pb.max_http_in_flight = l.max_http_in_flight;
    pb.max_config_bytes = l.max_config_bytes;
    pb.max_output_topics = l.max_output_topics;
    pb.max_sound_bytes = l.max_sound_bytes;
}

std::string EncodeLimits(const PluginLimits& l) {
    std::vector<const char*> features;
    PbLimits pb;
    FillLimits(l, features, pb);
    std::size_t size = 0;
    if (!pb_get_encoded_size(&size, visio_schema_v1_control_PluginLimits_fields, &pb)) return {};
    std::string out(size, '\0');
    pb_ostream_t os = pb_ostream_from_buffer(reinterpret_cast<pb_byte_t*>(&out[0]), size);
    if (!pb_encode(&os, visio_schema_v1_control_PluginLimits_fields, &pb)) return {};
    return out;
}

}  // namespace plugin
}  // namespace visio_schema
