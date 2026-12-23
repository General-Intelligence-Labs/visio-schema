// text.hpp - how the package rules quote a value in a sentence.
#ifndef VISIO_SCHEMA_PLUGIN_PACKAGE_TEXT_HPP
#define VISIO_SCHEMA_PLUGIN_PACKAGE_TEXT_HPP

#include <string>

namespace visio_schema {
namespace plugin {

// `s` in single quotes, control characters escaped: a value from a package can
// neither end a line of a report nor hide in one.
inline std::string Quote(const std::string& s) {
    static const char* hex = "0123456789abcdef";
    std::string out = "'";
    for (const char c : s) {
        const auto u = static_cast<unsigned char>(c);
        if (u >= 0x20 && u != 0x7f) {
            out += c;
            continue;
        }
        out += "\\x";
        out += hex[u >> 4];
        out += hex[u & 0xf];
    }
    return out + "'";
}

// For a check that fails with a reason: `return Fail(why, "...")`.
inline bool Fail(std::string& error, const char* why) {
    error = why;
    return false;
}

}  // namespace plugin
}  // namespace visio_schema

#endif  // VISIO_SCHEMA_PLUGIN_PACKAGE_TEXT_HPP
