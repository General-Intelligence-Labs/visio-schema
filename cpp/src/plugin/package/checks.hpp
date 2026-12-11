// checks.hpp - the package rules the C API (visio_plugin_host.h) asks one at a
// time, beyond what package.hpp declares: the SDK names a bad sound in
// plugin.toml before any WAV is read, with the sentence a device refuses it by.
#ifndef VISIO_SCHEMA_PLUGIN_PACKAGE_CHECKS_HPP
#define VISIO_SCHEMA_PLUGIN_PACKAGE_CHECKS_HPP

#include <string>

namespace visio_schema {
namespace plugin {

// The invalid_package sentence for a sound `name` that is not IsSoundName;
// empty for one that is.
std::string SoundNameProblem(const std::string& name);

}  // namespace plugin
}  // namespace visio_schema

#endif  // VISIO_SCHEMA_PLUGIN_PACKAGE_CHECKS_HPP
