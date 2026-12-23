// HttpRequest / DigestRequest off the wire, and output topic patterns.
#include <gtest/gtest.h>

#include "plugin/pb_wire.hpp"
#include "plugin/requests.hpp"
#include "visio_schema/plugin/digest.hpp"
#include "visio_schema/plugin/host.hpp"

namespace vp = visio_schema::plugin;
namespace pb = visio_schema::plugin::pb;

namespace {

std::string FileSegment(std::uint32_t fd, std::uint64_t offset, std::uint64_t length) {
    std::string range, seg;
    pb::PutInt(range, 1, fd);
    pb::PutInt(range, 2, static_cast<std::int64_t>(offset));
    pb::PutInt(range, 3, static_cast<std::int64_t>(length));
    pb::PutBytes(seg, 2, range);
    return seg;
}

std::string DataSegment(const std::string& data) {
    std::string seg;
    pb::PutBytes(seg, 1, data);
    return seg;
}

}  // namespace

TEST(PluginRequests, HttpRequestRoundTrip) {
    std::string raw, header;
    pb::PutBytes(raw, 1, "PUT");
    pb::PutBytes(raw, 2, "https://bucket.example.com/a.mcap");
    pb::PutBytes(header, 1, "Content-Type");
    pb::PutBytes(header, 2, "application/octet-stream");
    pb::PutBytes(raw, 3, header);
    pb::PutBytes(raw, 4, DataSegment("pre"));
    pb::PutBytes(raw, 4, FileSegment(7, 100, 2000));
    pb::PutInt(raw, 5, 30000);
    pb::PutInt(raw, 6, 1);
    pb::PutBytes(raw, 7, "http2");
    std::string packed;  // body_digests, packed as proto3 writes them
    pb::PutVarint(packed, vp::kDigestCrc64Ecma);
    pb::PutVarint(packed, vp::kDigestMd5);
    pb::PutBytes(raw, 8, packed);
    pb::PutInt(raw, 99, 5);  // an unknown field is skipped

    vp::HttpRequest req;
    ASSERT_TRUE(vp::ParseHttpRequest(raw, req));
    EXPECT_EQ(req.method, "PUT");
    ASSERT_EQ(req.headers.size(), 1u);
    EXPECT_EQ(req.headers[0].second, "application/octet-stream");
    ASSERT_EQ(req.body.size(), 2u);
    EXPECT_FALSE(req.body[0].is_file);
    EXPECT_EQ(req.body[0].data, "pre");
    EXPECT_TRUE(req.body[1].is_file);
    EXPECT_EQ(req.body[1].host_fd, 7);  // still the plugin's fd
    EXPECT_EQ(req.body[1].offset, 100u);
    EXPECT_EQ(req.body[1].length, 2000u);
    EXPECT_EQ(req.timeout_ms, 30000u);
    EXPECT_TRUE(req.follow_redirects);
    EXPECT_EQ(req.required_features, std::vector<std::string>{"http2"});
    EXPECT_EQ(req.body_digests, (std::vector<std::int32_t>{vp::kDigestCrc64Ecma, vp::kDigestMd5}));
}

TEST(PluginRequests, HttpRequestRefusals) {
    auto parse = [](const std::string& method, const std::string& url) {
        std::string raw;
        pb::PutBytes(raw, 1, method);
        pb::PutBytes(raw, 2, url);
        vp::HttpRequest req;
        return vp::ParseHttpRequest(raw, req);
    };
    EXPECT_TRUE(parse("GET", "HTTP://example.com/"));
    EXPECT_FALSE(parse("GET", "file:///etc/passwd"));
    EXPECT_FALSE(parse("GET", "https://"));
    EXPECT_FALSE(parse("", "https://example.com/"));
    vp::HttpRequest req;
    EXPECT_FALSE(vp::ParseHttpRequest(std::string("\x0a\x05GE", 4), req));  // truncated
    std::string raw;
    pb::PutBytes(raw, 1, "GET");
    pb::PutBytes(raw, 2, "https://example.com/");
    pb::PutInt(raw, 8, 42);  // an unknown digest, unpacked
    EXPECT_FALSE(vp::ParseHttpRequest(raw, req));
}

TEST(PluginRequests, DigestRequest) {
    std::string raw;
    pb::PutInt(raw, 1, vp::kDigestSha256);  // unpacked is accepted too
    pb::PutBytes(raw, 2, FileSegment(9, 0, 10));
    vp::DigestRequest req;
    ASSERT_TRUE(vp::ParseDigestRequest(raw, req));
    EXPECT_EQ(req.algorithms, std::vector<std::int32_t>{vp::kDigestSha256});
    ASSERT_EQ(req.input.size(), 1u);
    EXPECT_EQ(req.input[0].host_fd, 9);
    vp::DigestRequest none;
    EXPECT_FALSE(vp::ParseDigestRequest(DataSegment("x"), none));  // no algorithm
}

TEST(PluginOutputs, PatternMatching) {
    EXPECT_TRUE(vp::OutputMatches("motion", "motion"));
    EXPECT_TRUE(vp::OutputMatches("imu/*/rate", "imu/0/rate"));
    EXPECT_FALSE(vp::OutputMatches("imu/*/rate", "imu/0/1/rate"));  // one segment
    EXPECT_FALSE(vp::OutputMatches("imu/*/rate", "imu//rate"));
    EXPECT_FALSE(vp::OutputMatches("imu/*", "imu/Left"));  // [a-z0-9_] only
    EXPECT_FALSE(vp::OutputMatches("motion", "/motion"));
    EXPECT_EQ(vp::EncodeTopicInfo("/head/imu/0/quat", "foxglove.Quaternion"),
              std::string("\x0a\x10/head/imu/0/quat\x12\x13" "foxglove.Quaternion"));
}

// HttpResponseHead and HttpDone as plugin/abi.proto lays them out, read back
// field by field.
TEST(PluginRequests, HttpEventsEncode) {
    const std::string head = vp::EncodeHttpHead(200, {{"ETag", "\"x\""}});
    pb::Reader h(head);
    std::uint32_t field = 0;
    int type = 0;
    std::uint64_t v = 0;
    std::string bytes;
    ASSERT_TRUE(h.Next(field, type) && field == 1 && h.Varint(v));
    EXPECT_EQ(v, 200u);
    ASSERT_TRUE(h.Next(field, type) && field == 2 && h.Bytes(bytes));
    EXPECT_EQ(bytes, std::string("\x0a\x04" "ETag\x12\x03\"x\""));
    EXPECT_TRUE(h.done());

    vp::HttpDone done;
    done.error = vp::kErrorBusy;
    done.message = "revoked";
    done.status = 0;
    done.bytes_sent = 5;
    done.digests = {{vp::kDigestCrc32, std::string("\x01\x02\x03\x04", 4)}};
    const std::string raw = vp::EncodeHttpDone(done);
    pb::Reader d(raw);
    ASSERT_TRUE(d.Next(field, type) && field == 1 && d.Varint(v));
    EXPECT_EQ(static_cast<std::int32_t>(v), vp::kErrorBusy);  // two's complement
    ASSERT_TRUE(d.Next(field, type) && field == 2 && d.Bytes(bytes));
    EXPECT_EQ(bytes, "revoked");
    ASSERT_TRUE(d.Next(field, type) && field == 4 && d.Varint(v));  // status 0 omitted
    EXPECT_EQ(v, 5u);
    ASSERT_TRUE(d.Next(field, type) && field == 6 && d.Bytes(bytes));
    EXPECT_EQ(bytes, std::string("\x08\x03\x12\x04\x01\x02\x03\x04", 8));
    EXPECT_TRUE(d.done());
}
