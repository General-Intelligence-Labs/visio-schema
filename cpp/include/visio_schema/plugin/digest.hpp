// visio_schema/plugin/digest.hpp - the digests a plugin can ask for.
//
// visio_schema.v1.plugin.DigestAlgorithm, computed natively: by a backend for
// digest() and for HttpRequest.body_digests while a body is sent. Values are
// big-endian bytes, as the stores print them.
#ifndef VISIO_SCHEMA_PLUGIN_DIGEST_HPP
#define VISIO_SCHEMA_PLUGIN_DIGEST_HPP

#include <cstddef>
#include <cstdint>
#include <memory>
#include <string>
#include <vector>

#include "visio_schema/plugin/host.hpp"

namespace visio_schema {
namespace plugin {

enum DigestAlgorithm : std::int32_t {
    kDigestSha256 = 1,
    kDigestMd5 = 2,
    kDigestCrc32 = 3,      // S3 x-amz-checksum-crc32
    kDigestCrc32c = 4,     // S3 x-amz-checksum-crc32c, GCS crc32c
    kDigestCrc64Ecma = 5,  // Aliyun OSS x-oss-hash-crc64ecma (CRC-64/XZ)
};

class Digester {
 public:
    // nullptr for an unknown algorithm.
    static std::unique_ptr<Digester> Create(std::int32_t algorithm);
    virtual ~Digester() = default;
    virtual void Update(const void* data, std::size_t len) = 0;
    // Big-endian: 32 bytes for SHA-256, 16 for MD5, 4 for a CRC32, 8 for CRC64.
    virtual std::string Final() = 0;
};

// Digests over segments, reading files with pread. False with `error` (an
// errno in `error_number`) when a read fails or an algorithm is unknown.
bool DigestSegments(const std::vector<std::int32_t>& algorithms,
                    const std::vector<Segment>& segments, std::vector<std::string>& out,
                    std::string& error, int& error_number);

// DigestDone (plugin/abi.proto), encoded: EVENT_DIGEST_DONE's payload.
std::string EncodeDigestDone(std::int32_t error, const std::string& message,
                             const std::vector<std::int32_t>& algorithms,
                             const std::vector<std::string>& values);

}  // namespace plugin
}  // namespace visio_schema

#endif  // VISIO_SCHEMA_PLUGIN_DIGEST_HPP
