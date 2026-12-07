// The digests a plugin can ask for: check values, segments and read errors.
#include <fcntl.h>
#include <gtest/gtest.h>
#include <unistd.h>

#include <algorithm>
#include <cstdlib>
#include <string>

#include "visio_schema/plugin/digest.hpp"

namespace vp = visio_schema::plugin;

namespace {

std::string Hex(const std::string& bytes) {
    static const char* d = "0123456789abcdef";
    std::string out;
    for (unsigned char c : bytes) {
        out.push_back(d[c >> 4]);
        out.push_back(d[c & 15]);
    }
    return out;
}

std::string Of(std::int32_t algorithm, const std::string& data) {
    auto d = vp::Digester::Create(algorithm);
    EXPECT_NE(d, nullptr);
    d->Update(data.data(), data.size());
    return Hex(d->Final());
}

vp::Segment Bytes(const std::string& s) {
    vp::Segment seg;
    seg.data = s;
    return seg;
}

}  // namespace

// The catalogue check values ("123456789") each store's checksum is defined by.
TEST(PluginDigest, CheckValues) {
    const std::string in = "123456789";
    EXPECT_EQ(Of(vp::kDigestSha256, in),
              "15e2b0d3c33891ebb0f1ef609ec419420c20e320ce94c65fbc8c3312448eb225");
    EXPECT_EQ(Of(vp::kDigestMd5, in), "25f9e794323b453885f5181f1b624d0b");
    EXPECT_EQ(Of(vp::kDigestCrc32, in), "cbf43926");
    EXPECT_EQ(Of(vp::kDigestCrc32c, in), "e3069283");
    EXPECT_EQ(Of(vp::kDigestCrc64Ecma, in), "995dc9bbdf1939fa");
    EXPECT_EQ(vp::Digester::Create(0), nullptr);
    EXPECT_EQ(vp::Digester::Create(6), nullptr);
}

// A long input, whole and in awkward pieces: the block feeds and the
// eight-byte CRC steps must give the same answer for every split, matching
// Python's hashlib and zlib (and bitwise reference CRCs) on the same bytes.
TEST(PluginDigest, LongInputInAnySplit) {
    std::string data(1000003, '\0');
    std::uint32_t x = 12345;
    for (char& c : data) {
        x = x * 1103515245u + 12345u;
        c = static_cast<char>(x >> 24);
    }
    const struct {
        std::int32_t algorithm;
        const char* want;
    } cases[] = {
        {vp::kDigestMd5, "bfdac028935b621e047dc9d911082764"},
        {vp::kDigestSha256, "30b31b63750522997d187d66fe9d5db1a7ca581c8653a62dbc291e487a7e9576"},
        {vp::kDigestCrc32, "8e5c2243"},
        {vp::kDigestCrc32c, "f1b1a0b4"},
        {vp::kDigestCrc64Ecma, "9377dc665eca142c"},
    };
    const std::size_t pieces[] = {1, 7, 8, 63, 64, 65, 4095, 4096, 4097, 100000};
    for (const auto& c : cases) {
        EXPECT_EQ(Of(c.algorithm, data), c.want) << c.algorithm;
        auto d = vp::Digester::Create(c.algorithm);
        std::size_t at = 0;
        for (std::size_t i = 0; at < data.size(); ++i) {
            const std::size_t n = std::min(pieces[i % 10], data.size() - at);
            d->Update(data.data() + at, n);
            at += n;
        }
        EXPECT_EQ(Hex(d->Final()), c.want) << c.algorithm << " split";
    }
}

TEST(PluginDigest, EmptyInput) {
    EXPECT_EQ(Of(vp::kDigestSha256, ""),
              "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855");
    EXPECT_EQ(Of(vp::kDigestCrc64Ecma, ""), "0000000000000000");
}

// Bytes and file ranges digest as their concatenation, read with pread.
TEST(PluginDigest, SegmentsSpanBytesAndFileRanges) {
    char path[] = "/tmp/vph_digest_XXXXXX";
    const int fd = ::mkstemp(path);
    ASSERT_GE(fd, 0);
    std::string file(600 * 1024, '\0');  // crosses the 256 KiB read buffer
    for (std::size_t i = 0; i < file.size(); ++i) file[i] = static_cast<char>(i * 7);
    ASSERT_EQ(::write(fd, file.data(), file.size()), static_cast<ssize_t>(file.size()));

    vp::Segment range;
    range.is_file = true;
    range.host_fd = fd;
    range.offset = 1000;
    range.length = 500 * 1024;
    std::vector<std::string> out;
    std::string error;
    int err = 0;
    ASSERT_TRUE(vp::DigestSegments({vp::kDigestSha256, vp::kDigestCrc64Ecma},
                                   {Bytes("head"), range, Bytes("tail")}, out, error, err))
        << error;
    const std::string whole = "head" + file.substr(1000, 500 * 1024) + "tail";
    EXPECT_EQ(Hex(out[0]), Of(vp::kDigestSha256, whole));
    EXPECT_EQ(Hex(out[1]), Of(vp::kDigestCrc64Ecma, whole));

    // A range past the end is a read error, with its errno.
    range.offset = file.size() - 10;
    range.length = 100;
    out.clear();
    EXPECT_FALSE(vp::DigestSegments({vp::kDigestMd5}, {range}, out, error, err));
    ::close(fd);
    ::unlink(path);
    range.offset = 0;
    EXPECT_FALSE(vp::DigestSegments({vp::kDigestMd5}, {range}, out, error, err));
    EXPECT_EQ(err, EBADF);
}
