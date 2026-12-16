// Incremental CRC-64/XZ and CRC-64/NVME. Both are reflected with init/xorout
// ~0; only their polynomials differ.
//   Crc64EcmaUpdate(0, "123456789", 9) == 0x995DC9BBDF1939FA   (CRC-64/XZ)
//   Crc64NvmeUpdate(0, "123456789", 9) == 0xAE8B14860A799888   (CRC-64/NVME)
//
// Seed with 0. The pre/post complement lives inside, so updates chain:
//   crc = Crc64EcmaUpdate(crc, a, na);
//   crc = Crc64EcmaUpdate(crc, b, nb);   // == one pass over a+b
//
// CRC-64/XZ is the checksum Aliyun OSS computes server-side for every stored
// object and returns as x-oss-hash-crc64ecma, and the plugin digest
// kDigestCrc64Ecma. CRC-64/NVME is the full-object checksum R2 multipart
// uploads carry, which upload receipts bind. The one implementation: the
// firmware folds them into an upload's read callback (end-to-end integrity
// without a second whole-file hash pass), and the plugin host digests
// recordings with CRC-64/XZ.
//
// Slicing-by-8: eight bytes per step, the low and high halves of the 64-bit
// state each folded with four lookups, so a 32-bit core never shifts a 64-bit
// value. Each polynomial's eight tables occupy 16 KiB of .rodata, built at
// compile time and only for a polynomial something calls. Unaligned word
// loads use memcpy on little-endian hosts; other byte orders keep byte loads.
// A four-byte step and then a scalar tail read only the remaining bytes.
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

// Each instantiated polynomial owns constexpr tables: no init code, no
// thread-safe-static guard on each call. `Reflected` is the bit-reversed
// polynomial.
template <std::uint64_t Reflected>
struct Tables {
    static constexpr std::array<std::uint64_t, 256> kTable = [] {
        std::array<std::uint64_t, 256> t{};
        for (std::uint32_t i = 0; i < 256; ++i) {
            std::uint64_t c = i;
            for (int b = 0; b < 8; ++b) c = (c & 1) ? (c >> 1) ^ Reflected : c >> 1;
            t[i] = c;
        }
        return t;
    }();

    // Each slice advances a byte's contribution by one more zero byte:
    // kSlices[k] is a byte followed by k + 1 zero bytes.
    static constexpr std::array<std::array<std::uint64_t, 256>, 7> kSlices = [] {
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
};

template <std::uint64_t Reflected>
inline std::uint64_t Update(std::uint64_t crc, const void* data, std::size_t len) {
    const auto& t = Tables<Reflected>::kTable;
    const auto& s = Tables<Reflected>::kSlices;
    const auto* p = static_cast<const unsigned char*>(data);
    crc = ~crc;
    while (len >= 8) {
        const std::uint32_t lo = static_cast<std::uint32_t>(crc) ^ Word(p);
        const std::uint32_t hi = static_cast<std::uint32_t>(crc >> 32) ^ Word(p + 4);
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
}  // namespace crc64_detail

// Fold `len` bytes into a running CRC-64/XZ (ECMA-182 polynomial
// 0x42F0E1EBA9EA3693). OSS names it crc64ecma.
inline std::uint64_t Crc64EcmaUpdate(std::uint64_t crc, const void* data, std::size_t len) {
    return crc64_detail::Update<0xC96C5795D7870F42ull>(crc, data, len);
}

// Fold `len` bytes into a running CRC-64/NVME (polynomial 0xAD93D23594C93659).
inline std::uint64_t Crc64NvmeUpdate(std::uint64_t crc, const void* data, std::size_t len) {
    return crc64_detail::Update<0x9A6C9329AC4BC9B5ull>(crc, data, len);
}

}  // namespace visio_schema::wire
