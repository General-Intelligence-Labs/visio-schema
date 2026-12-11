// digest.cc - SHA-256, MD5 and the three CRCs stores check uploads with.
#include "visio_schema/plugin/digest.hpp"

#include <errno.h>
#include <unistd.h>

#include <cstring>

#include "pb_wire.hpp"
#include "visio_schema/wire/codec/crc64.hpp"

namespace visio_schema {
namespace plugin {
namespace {

inline std::uint32_t Rotr(std::uint32_t x, int n) { return (x >> n) | (x << (32 - n)); }
inline std::uint32_t Rotl(std::uint32_t x, int n) { return (x << n) | (x >> (32 - n)); }
inline std::uint32_t Le32(const std::uint8_t* p) {
    return p[0] | (std::uint32_t(p[1]) << 8) | (std::uint32_t(p[2]) << 16) | (std::uint32_t(p[3]) << 24);
}

// Feeds 64-byte blocks to Derived::Block, straight from the caller's buffer
// where whole blocks are available; only a partial block is copied. These
// digests run over every byte a plugin uploads, natively, so their speed is
// the upload's CPU cost (an MD5 that copied each block ran 3.6x slower on an
// RV1126B than the unrolled one below).
template <typename Derived>
class BlockHash : public Digester {
 public:
    void Update(const void* data, std::size_t len) override {
        const auto* p = static_cast<const std::uint8_t*>(data);
        total_ += len;
        if (fill_) {
            const std::size_t take = std::min(len, sizeof block_ - fill_);
            std::memcpy(block_ + fill_, p, take);
            fill_ += take;
            p += take;
            len -= take;
            if (fill_ < sizeof block_) return;
            static_cast<Derived*>(this)->Block(block_);
            fill_ = 0;
        }
        for (; len >= sizeof block_; p += sizeof block_, len -= sizeof block_)
            static_cast<Derived*>(this)->Block(p);
        std::memcpy(block_, p, len);
        fill_ = len;
    }

 protected:
    std::uint8_t block_[64];
    std::size_t fill_ = 0;
    std::uint64_t total_ = 0;
};

class Sha256 : public BlockHash<Sha256> {
 public:
    Sha256() {
        static const std::uint32_t kInit[8] = {0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
                                               0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19};
        std::memcpy(h_, kInit, sizeof h_);
    }
    std::string Final() override {
        const std::uint64_t bits = total_ * 8;
        const std::uint8_t pad = 0x80;
        Update(&pad, 1);
        const std::uint8_t zero = 0;
        while (fill_ != 56) Update(&zero, 1);
        std::uint8_t len_be[8];
        for (int i = 0; i < 8; ++i) len_be[i] = static_cast<std::uint8_t>(bits >> (56 - 8 * i));
        Update(len_be, 8);
        std::string out(32, '\0');
        for (int i = 0; i < 8; ++i)
            for (int j = 0; j < 4; ++j) out[4 * i + j] = static_cast<char>(h_[i] >> (24 - 8 * j));
        return out;
    }

    void Block(const std::uint8_t* b) {
        static const std::uint32_t k[64] = {
            0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4,
            0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe,
            0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f,
            0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
            0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc,
            0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
            0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116,
            0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
            0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
            0xc67178f2};
        std::uint32_t w[64];
        for (int i = 0; i < 16; ++i)
            w[i] = (std::uint32_t(b[4 * i]) << 24) | (std::uint32_t(b[4 * i + 1]) << 16) |
                   (std::uint32_t(b[4 * i + 2]) << 8) | b[4 * i + 3];
        for (int i = 16; i < 64; ++i) {
            const std::uint32_t s0 = Rotr(w[i - 15], 7) ^ Rotr(w[i - 15], 18) ^ (w[i - 15] >> 3);
            const std::uint32_t s1 = Rotr(w[i - 2], 17) ^ Rotr(w[i - 2], 19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16] + s0 + w[i - 7] + s1;
        }
        std::uint32_t a = h_[0], bb = h_[1], c = h_[2], d = h_[3], e = h_[4], f = h_[5], g = h_[6],
                      h = h_[7];
        for (int i = 0; i < 64; ++i) {
            const std::uint32_t t1 =
                h + (Rotr(e, 6) ^ Rotr(e, 11) ^ Rotr(e, 25)) + ((e & f) ^ (~e & g)) + k[i] + w[i];
            const std::uint32_t t2 =
                (Rotr(a, 2) ^ Rotr(a, 13) ^ Rotr(a, 22)) + ((a & bb) ^ (a & c) ^ (bb & c));
            h = g;
            g = f;
            f = e;
            e = d + t1;
            d = c;
            c = bb;
            bb = a;
            a = t1 + t2;
        }
        h_[0] += a; h_[1] += bb; h_[2] += c; h_[3] += d;
        h_[4] += e; h_[5] += f; h_[6] += g; h_[7] += h;
    }

 private:
    std::uint32_t h_[8];
};

class Md5 : public BlockHash<Md5> {
 public:
    std::string Final() override {
        const std::uint64_t bits = total_ * 8;
        const std::uint8_t pad = 0x80;
        Update(&pad, 1);
        const std::uint8_t zero = 0;
        while (fill_ != 56) Update(&zero, 1);
        std::uint8_t len_le[8];
        for (int i = 0; i < 8; ++i) len_le[i] = static_cast<std::uint8_t>(bits >> (8 * i));
        Update(len_le, 8);
        std::string out(16, '\0');
        for (int i = 0; i < 4; ++i)
            for (int j = 0; j < 4; ++j) out[4 * i + j] = static_cast<char>(s_[i] >> (8 * j));
        return out;
    }

    // RFC 1321's four rounds written out, so every rotation is a constant.
    void Block(const std::uint8_t* b) {
        std::uint32_t x[16];
        for (int i = 0; i < 16; ++i) x[i] = Le32(b + 4 * i);
        std::uint32_t a = s_[0], bb = s_[1], c = s_[2], d = s_[3];
#define VS_MD5_F(x, y, z) ((z) ^ ((x) & ((y) ^ (z))))
#define VS_MD5_G(x, y, z) ((y) ^ ((z) & ((x) ^ (y))))
#define VS_MD5_H(x, y, z) ((x) ^ (y) ^ (z))
#define VS_MD5_I(x, y, z) ((y) ^ ((x) | ~(z)))
#define VS_MD5_STEP(f, a, b, c, d, m, t, s) (a) = Rotl((a) + f((b), (c), (d)) + (m) + (t), (s)) + (b)
        VS_MD5_STEP(VS_MD5_F, a, bb, c, d, x[0], 0xd76aa478, 7);
        VS_MD5_STEP(VS_MD5_F, d, a, bb, c, x[1], 0xe8c7b756, 12);
        VS_MD5_STEP(VS_MD5_F, c, d, a, bb, x[2], 0x242070db, 17);
        VS_MD5_STEP(VS_MD5_F, bb, c, d, a, x[3], 0xc1bdceee, 22);
        VS_MD5_STEP(VS_MD5_F, a, bb, c, d, x[4], 0xf57c0faf, 7);
        VS_MD5_STEP(VS_MD5_F, d, a, bb, c, x[5], 0x4787c62a, 12);
        VS_MD5_STEP(VS_MD5_F, c, d, a, bb, x[6], 0xa8304613, 17);
        VS_MD5_STEP(VS_MD5_F, bb, c, d, a, x[7], 0xfd469501, 22);
        VS_MD5_STEP(VS_MD5_F, a, bb, c, d, x[8], 0x698098d8, 7);
        VS_MD5_STEP(VS_MD5_F, d, a, bb, c, x[9], 0x8b44f7af, 12);
        VS_MD5_STEP(VS_MD5_F, c, d, a, bb, x[10], 0xffff5bb1, 17);
        VS_MD5_STEP(VS_MD5_F, bb, c, d, a, x[11], 0x895cd7be, 22);
        VS_MD5_STEP(VS_MD5_F, a, bb, c, d, x[12], 0x6b901122, 7);
        VS_MD5_STEP(VS_MD5_F, d, a, bb, c, x[13], 0xfd987193, 12);
        VS_MD5_STEP(VS_MD5_F, c, d, a, bb, x[14], 0xa679438e, 17);
        VS_MD5_STEP(VS_MD5_F, bb, c, d, a, x[15], 0x49b40821, 22);
        VS_MD5_STEP(VS_MD5_G, a, bb, c, d, x[1], 0xf61e2562, 5);
        VS_MD5_STEP(VS_MD5_G, d, a, bb, c, x[6], 0xc040b340, 9);
        VS_MD5_STEP(VS_MD5_G, c, d, a, bb, x[11], 0x265e5a51, 14);
        VS_MD5_STEP(VS_MD5_G, bb, c, d, a, x[0], 0xe9b6c7aa, 20);
        VS_MD5_STEP(VS_MD5_G, a, bb, c, d, x[5], 0xd62f105d, 5);
        VS_MD5_STEP(VS_MD5_G, d, a, bb, c, x[10], 0x02441453, 9);
        VS_MD5_STEP(VS_MD5_G, c, d, a, bb, x[15], 0xd8a1e681, 14);
        VS_MD5_STEP(VS_MD5_G, bb, c, d, a, x[4], 0xe7d3fbc8, 20);
        VS_MD5_STEP(VS_MD5_G, a, bb, c, d, x[9], 0x21e1cde6, 5);
        VS_MD5_STEP(VS_MD5_G, d, a, bb, c, x[14], 0xc33707d6, 9);
        VS_MD5_STEP(VS_MD5_G, c, d, a, bb, x[3], 0xf4d50d87, 14);
        VS_MD5_STEP(VS_MD5_G, bb, c, d, a, x[8], 0x455a14ed, 20);
        VS_MD5_STEP(VS_MD5_G, a, bb, c, d, x[13], 0xa9e3e905, 5);
        VS_MD5_STEP(VS_MD5_G, d, a, bb, c, x[2], 0xfcefa3f8, 9);
        VS_MD5_STEP(VS_MD5_G, c, d, a, bb, x[7], 0x676f02d9, 14);
        VS_MD5_STEP(VS_MD5_G, bb, c, d, a, x[12], 0x8d2a4c8a, 20);
        VS_MD5_STEP(VS_MD5_H, a, bb, c, d, x[5], 0xfffa3942, 4);
        VS_MD5_STEP(VS_MD5_H, d, a, bb, c, x[8], 0x8771f681, 11);
        VS_MD5_STEP(VS_MD5_H, c, d, a, bb, x[11], 0x6d9d6122, 16);
        VS_MD5_STEP(VS_MD5_H, bb, c, d, a, x[14], 0xfde5380c, 23);
        VS_MD5_STEP(VS_MD5_H, a, bb, c, d, x[1], 0xa4beea44, 4);
        VS_MD5_STEP(VS_MD5_H, d, a, bb, c, x[4], 0x4bdecfa9, 11);
        VS_MD5_STEP(VS_MD5_H, c, d, a, bb, x[7], 0xf6bb4b60, 16);
        VS_MD5_STEP(VS_MD5_H, bb, c, d, a, x[10], 0xbebfbc70, 23);
        VS_MD5_STEP(VS_MD5_H, a, bb, c, d, x[13], 0x289b7ec6, 4);
        VS_MD5_STEP(VS_MD5_H, d, a, bb, c, x[0], 0xeaa127fa, 11);
        VS_MD5_STEP(VS_MD5_H, c, d, a, bb, x[3], 0xd4ef3085, 16);
        VS_MD5_STEP(VS_MD5_H, bb, c, d, a, x[6], 0x04881d05, 23);
        VS_MD5_STEP(VS_MD5_H, a, bb, c, d, x[9], 0xd9d4d039, 4);
        VS_MD5_STEP(VS_MD5_H, d, a, bb, c, x[12], 0xe6db99e5, 11);
        VS_MD5_STEP(VS_MD5_H, c, d, a, bb, x[15], 0x1fa27cf8, 16);
        VS_MD5_STEP(VS_MD5_H, bb, c, d, a, x[2], 0xc4ac5665, 23);
        VS_MD5_STEP(VS_MD5_I, a, bb, c, d, x[0], 0xf4292244, 6);
        VS_MD5_STEP(VS_MD5_I, d, a, bb, c, x[7], 0x432aff97, 10);
        VS_MD5_STEP(VS_MD5_I, c, d, a, bb, x[14], 0xab9423a7, 15);
        VS_MD5_STEP(VS_MD5_I, bb, c, d, a, x[5], 0xfc93a039, 21);
        VS_MD5_STEP(VS_MD5_I, a, bb, c, d, x[12], 0x655b59c3, 6);
        VS_MD5_STEP(VS_MD5_I, d, a, bb, c, x[3], 0x8f0ccc92, 10);
        VS_MD5_STEP(VS_MD5_I, c, d, a, bb, x[10], 0xffeff47d, 15);
        VS_MD5_STEP(VS_MD5_I, bb, c, d, a, x[1], 0x85845dd1, 21);
        VS_MD5_STEP(VS_MD5_I, a, bb, c, d, x[8], 0x6fa87e4f, 6);
        VS_MD5_STEP(VS_MD5_I, d, a, bb, c, x[15], 0xfe2ce6e0, 10);
        VS_MD5_STEP(VS_MD5_I, c, d, a, bb, x[6], 0xa3014314, 15);
        VS_MD5_STEP(VS_MD5_I, bb, c, d, a, x[13], 0x4e0811a1, 21);
        VS_MD5_STEP(VS_MD5_I, a, bb, c, d, x[4], 0xf7537e82, 6);
        VS_MD5_STEP(VS_MD5_I, d, a, bb, c, x[11], 0xbd3af235, 10);
        VS_MD5_STEP(VS_MD5_I, c, d, a, bb, x[2], 0x2ad7d2bb, 15);
        VS_MD5_STEP(VS_MD5_I, bb, c, d, a, x[9], 0xeb86d391, 21);
#undef VS_MD5_STEP
#undef VS_MD5_I
#undef VS_MD5_H
#undef VS_MD5_G
#undef VS_MD5_F
        s_[0] += a; s_[1] += bb; s_[2] += c; s_[3] += d;
    }

 private:
    std::uint32_t s_[4] = {0x67452301, 0xefcdab89, 0x98badcfe, 0x10325476};
};

// A CRC's value as the stores send it: big-endian, most significant byte first.
template <typename T>
std::string BigEndian(T v) {
    std::string out(sizeof(T), '\0');
    for (std::size_t i = 0; i < sizeof(T); ++i)
        out[i] = static_cast<char>(v >> (8 * (sizeof(T) - 1 - i)));
    return out;
}

// Reflected CRC-32s (init all ones, final xor all ones), eight bytes a step:
// slicing-by-8, over tables built once per polynomial. T is the CRC's width.
template <typename T, T kPoly>
class Crc : public Digester {
 public:
    void Update(const void* data, std::size_t len) override {
        const auto* p = static_cast<const std::uint8_t*>(data);
        const auto& t = Tables().t;
        T c = crc_;
        for (; len >= 8; p += 8, len -= 8) {
            // The CRC so far folds into the first sizeof(T) of the 8 bytes.
            const std::uint64_t v = (Le32(p) | (std::uint64_t(Le32(p + 4)) << 32)) ^ c;
            c = t[7][v & 0xff] ^ t[6][(v >> 8) & 0xff] ^ t[5][(v >> 16) & 0xff] ^
                t[4][(v >> 24) & 0xff] ^ t[3][(v >> 32) & 0xff] ^ t[2][(v >> 40) & 0xff] ^
                t[1][(v >> 48) & 0xff] ^ t[0][v >> 56];
        }
        for (; len; ++p, --len) c = t[0][(c ^ *p) & 0xff] ^ (c >> 8);
        crc_ = c;
    }
    std::string Final() override { return BigEndian(static_cast<T>(~crc_)); }

 private:
    // t[0] is the byte-at-a-time table; t[k] advances a byte's CRC k more
    // zero bytes, so eight table lookups consume eight input bytes.
    struct Table {
        T t[8][256];
    };
    static Table Build() {
        Table x;
        for (unsigned i = 0; i < 256; ++i) {
            T c = i;
            for (int k = 0; k < 8; ++k) c = (c & 1) ? (c >> 1) ^ kPoly : (c >> 1);
            x.t[0][i] = c;
        }
        for (int k = 1; k < 8; ++k)
            for (unsigned i = 0; i < 256; ++i)
                x.t[k][i] = (x.t[k - 1][i] >> 8) ^ x.t[0][x.t[k - 1][i] & 0xff];
        return x;
    }
    static const Table& Tables() {
        static const Table table = Build();
        return table;
    }
    T crc_ = static_cast<T>(~T(0));
};

// CRC-64/XZ is the firmware's upload checksum too; both run the one
// implementation, so a digest a plugin asks for is the sum the device checks.
class Crc64Ecma : public Digester {
 public:
    void Update(const void* data, std::size_t len) override {
        crc_ = wire::Crc64EcmaUpdate(crc_, data, len);
    }
    std::string Final() override { return BigEndian(crc_); }

 private:
    std::uint64_t crc_ = 0;
};

}  // namespace

std::unique_ptr<Digester> Digester::Create(std::int32_t algorithm) {
    switch (algorithm) {
        case kDigestSha256: return std::unique_ptr<Digester>(new Sha256());
        case kDigestMd5: return std::unique_ptr<Digester>(new Md5());
        case kDigestCrc32: return std::unique_ptr<Digester>(new Crc<std::uint32_t, 0xEDB88320u>());
        case kDigestCrc32c: return std::unique_ptr<Digester>(new Crc<std::uint32_t, 0x82F63B78u>());
        case kDigestCrc64Ecma: return std::unique_ptr<Digester>(new Crc64Ecma());
        default: return nullptr;
    }
}

bool DigestSegments(const std::vector<std::int32_t>& algorithms,
                    const std::vector<Segment>& segments, std::vector<std::string>& out,
                    std::string& error, int& error_number) {
    std::vector<std::unique_ptr<Digester>> ds;
    for (std::int32_t a : algorithms) {
        ds.push_back(Digester::Create(a));
        if (!ds.back()) {
            error = "unknown digest algorithm " + std::to_string(a);
            error_number = EINVAL;
            return false;
        }
    }
    std::vector<std::uint8_t> buf(256 * 1024);
    for (const Segment& s : segments) {
        if (!s.is_file) {
            for (auto& d : ds) d->Update(s.data.data(), s.data.size());
            continue;
        }
        std::uint64_t off = s.offset, left = s.length;
        while (left) {
            const std::size_t want = static_cast<std::size_t>(std::min<std::uint64_t>(left, buf.size()));
            const ssize_t n = pread(s.host_fd, buf.data(), want, static_cast<off_t>(off));
            if (n < 0 && errno == EINTR) continue;
            if (n <= 0) {
                error_number = n < 0 ? errno : EIO;
                error = n < 0 ? std::string("read: ") + std::strerror(errno) : "file shorter than its range";
                return false;
            }
            for (auto& d : ds) d->Update(buf.data(), static_cast<std::size_t>(n));
            off += static_cast<std::uint64_t>(n);
            left -= static_cast<std::uint64_t>(n);
        }
    }
    out.clear();
    for (auto& d : ds) out.push_back(d->Final());
    return true;
}

std::string EncodeDigestDone(std::int32_t error, const std::string& message,
                             const std::vector<std::int32_t>& algorithms,
                             const std::vector<std::string>& values) {
    std::string out;
    pb::PutInt(out, 1, error);
    if (!message.empty()) pb::PutBytes(out, 2, message);
    for (std::size_t i = 0; i < values.size() && i < algorithms.size(); ++i) {
        std::string digest;
        pb::PutInt(digest, 1, algorithms[i]);
        pb::PutBytes(digest, 2, values[i]);
        pb::PutBytes(out, 3, digest);
    }
    return out;
}

}  // namespace plugin
}  // namespace visio_schema
