// CRC-64/XZ (ECMA-182 polynomial, reflected, init/xorout ~0).
// Check value: Crc64EcmaUpdate(0, "123456789", 9) == 0x995DC9BBDF1939FA.
//
// The checksum Aliyun OSS computes server-side for every stored object and
// returns as x-oss-hash-crc64ecma, and the plugin digest kDigestCrc64Ecma. The
// one implementation: the firmware folds it into an upload's read callback
// (end-to-end integrity without a second whole-file hash pass), and the plugin
// host digests recordings with it.
//
// Slicing-by-8: eight bytes per step, the low and high halves of the 64-bit
// state each folded with four lookups, so a 32-bit core never shifts a 64-bit
// value. The eight tables occupy 16 KiB of .rodata and are built at compile
// time. Unaligned word loads use memcpy on little-endian hosts; other byte
// orders keep byte loads. A four-byte step and then a scalar tail read only
// the remaining bytes.
//
// An earlier Cortex-A7 benchmark of 128 KiB byte-load calls measured
// 6.4 ms/MiB from DDR, versus 11.0 for the prior slicing-by-4.
//
// Header-only and C++17: the embeddable target's toolchain is gcc 8.3.
#pragma once

#include <array>
#include <cstddef>
#include <cstdint>
#include <cstring>

namespace visio_schema::wire {

namespace crc64_detail {
// memcpy accepts unaligned input without reading beyond these four bytes.
inline std::uint32_t Word(const unsigned char* bytes) {
#if defined(__BYTE_ORDER__) && __BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__
    std::uint32_t word;
    std::memcpy(&word, bytes, sizeof(word));
    return word;
#else
    return std::uint32_t{bytes[0]} | (std::uint32_t{bytes[1]} << 8) |
           (std::uint32_t{bytes[2]} << 16) | (std::uint32_t{bytes[3]} << 24);
#endif
}

// Reflected form of the ECMA-182 polynomial 0x42F0E1EBA9EA3693. constexpr:
// 2 KiB of .rodata, no init code, no thread-safe-static guard on each call.
inline constexpr std::array<std::uint64_t, 256> kTable = [] {
    constexpr std::uint64_t kPolyReflected = 0xC96C5795D7870F42ull;
    std::array<std::uint64_t, 256> t{};
    for (std::uint32_t i = 0; i < 256; ++i) {
        std::uint64_t c = i;
        for (int b = 0; b < 8; ++b) c = (c & 1) ? (c >> 1) ^ kPolyReflected : c >> 1;
        t[i] = c;
    }
    return t;
}();

// Each slice advances a byte's contribution by one more zero byte:
// kSlices[k] is a byte followed by k + 1 zero bytes.
inline constexpr std::array<std::array<std::uint64_t, 256>, 7> kSlices = [] {
    std::array<std::array<std::uint64_t, 256>, 7> slices{};
    auto previous = kTable;
    for (auto& table : slices) {
        for (std::size_t i = 0; i < table.size(); ++i) {
            const auto crc = previous[i];
            table[i] = kTable[crc & 0xff] ^ (crc >> 8);
        }
        previous = table;
    }
    return slices;
}();
}  // namespace crc64_detail

// Fold `len` bytes into a running CRC-64/XZ. Seed with 0; the pre/post
// complement lives here, so intermediate values chain correctly:
//   crc = Crc64EcmaUpdate(crc, a, na);
//   crc = Crc64EcmaUpdate(crc, b, nb);   // == one pass over a+b
inline std::uint64_t Crc64EcmaUpdate(std::uint64_t crc, const void* data, std::size_t len) {
    const auto& t = crc64_detail::kTable;
    const auto& s = crc64_detail::kSlices;
    const auto* p = static_cast<const unsigned char*>(data);
    crc = ~crc;
    while (len >= 8) {
        const std::uint32_t lo = static_cast<std::uint32_t>(crc) ^ crc64_detail::Word(p);
        const std::uint32_t hi = static_cast<std::uint32_t>(crc >> 32) ^ crc64_detail::Word(p + 4);
        crc = s[6][lo & 0xff] ^ s[5][(lo >> 8) & 0xff] ^ s[4][(lo >> 16) & 0xff] ^ s[3][lo >> 24] ^
              s[2][hi & 0xff] ^ s[1][(hi >> 8) & 0xff] ^ s[0][(hi >> 16) & 0xff] ^ t[hi >> 24];
        p += 8;
        len -= 8;
    }
    if (len >= 4) {
        const std::uint32_t word = static_cast<std::uint32_t>(crc) ^ std::uint32_t{p[0]} ^
                                   (std::uint32_t{p[1]} << 8) ^ (std::uint32_t{p[2]} << 16) ^
                                   (std::uint32_t{p[3]} << 24);
        crc = s[2][word & 0xff] ^ s[1][(word >> 8) & 0xff] ^ s[0][(word >> 16) & 0xff] ^
              t[word >> 24] ^ (crc >> 32);
        p += 4;
        len -= 4;
    }
    for (std::size_t i = 0; i < len; ++i) crc = t[(crc ^ p[i]) & 0xff] ^ (crc >> 8);
    return ~crc;
}

}  // namespace visio_schema::wire
