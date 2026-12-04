#include "visio_schema/wire/codec/crc16.hpp"

#include <array>

#include "crc16_update.hpp"

namespace visio_schema::wire {

namespace {

// Slice-by-4 tables for the MSB-first CRC16-CCITT. kT[0] is the classic
// one-byte table; kT[k][i] is kT[k-1][i] advanced through one more zero byte,
// so four input bytes fold in with four independent lookups instead of four
// dependent table steps. Every framed byte pays this.
using Table = std::array<std::array<std::uint16_t, 256>, 4>;

constexpr Table MakeTables() {
  Table t{};
  for (int i = 0; i < 256; ++i) {
    std::uint16_t crc = static_cast<std::uint16_t>(i) << 8;
    for (int j = 0; j < 8; ++j) {
      crc = (crc & 0x8000) ? static_cast<std::uint16_t>((crc << 1) ^ 0x1021)
                           : static_cast<std::uint16_t>(crc << 1);
    }
    t[0][i] = crc;
  }
  for (int k = 1; k < 4; ++k) {
    for (int i = 0; i < 256; ++i) {
      const std::uint16_t prev = t[k - 1][i];
      t[k][i] = static_cast<std::uint16_t>((prev << 8) ^ t[0][prev >> 8]);
    }
  }
  return t;
}

constexpr Table kT = MakeTables();

}  // namespace

namespace detail {

std::uint16_t Crc16Update(std::uint16_t crc, const void* data,
                          std::size_t n) noexcept {
  const auto* p = static_cast<const std::uint8_t*>(data);
  for (; n >= 4; n -= 4, p += 4) {
    crc = static_cast<std::uint16_t>(
        kT[3][((crc >> 8) ^ p[0]) & 0xFF] ^ kT[2][(crc ^ p[1]) & 0xFF] ^
        kT[1][p[2]] ^ kT[0][p[3]]);
  }
  for (; n > 0; --n, ++p) {
    crc = static_cast<std::uint16_t>((crc << 8) ^ kT[0][((crc >> 8) ^ *p) & 0xFF]);
  }
  return crc;
}

}  // namespace detail

std::uint16_t Crc16(const void* data, std::size_t n) noexcept {
  return detail::Crc16Update(0xFFFF, data, n);
}

}  // namespace visio_schema::wire
