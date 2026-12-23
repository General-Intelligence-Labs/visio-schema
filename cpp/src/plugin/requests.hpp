// requests.hpp - HttpRequest and DigestRequest (plugin/abi.proto) off the wire.
//
// A file segment comes back with is_file set and host_fd holding the plugin's
// WASI fd; whoever runs the request swaps in the host fd behind it.
#ifndef VISIO_SCHEMA_PLUGIN_REQUESTS_HPP
#define VISIO_SCHEMA_PLUGIN_REQUESTS_HPP

#include <string>

#include "visio_schema/plugin/host.hpp"

namespace visio_schema {
namespace plugin {

// False when malformed: bad wire format, no method, a URL that is not http(s),
// an unknown digest algorithm.
bool ParseHttpRequest(const std::string& raw, HttpRequest& out);
// False when malformed, without algorithms or with an unknown one.
bool ParseDigestRequest(const std::string& raw, DigestRequest& out);

}  // namespace plugin
}  // namespace visio_schema

#endif  // VISIO_SCHEMA_PLUGIN_REQUESTS_HPP
