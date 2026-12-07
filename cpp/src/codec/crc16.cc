#include "visio_schema/wire/codec/crc16.hpp"

#include <array>

#include "crc16_update.hpp"

namespace visio_schema::wire {

namespace {

using Table = std::array<std::uint16_t, 256>;

constexpr std::array<Table, 8> MakeTables() {
  std::array<Table, 8> tables{};
  for (int i = 0; i < 256; ++i) {
    std::uint16_t crc = static_cast<std::uint16_t>(i) << 8;
    for (int j = 0; j < 8; ++j) {
      crc = (crc & 0x8000) ? static_cast<std::uint16_t>((crc << 1) ^ 0x1021)
                           : static_cast<std::uint16_t>(crc << 1);
    }
    tables[0][i] = crc;
  }
  // Each additional table advances the byte's contribution by one zero byte.
  for (std::size_t slice = 1; slice < tables.size(); ++slice) {
    for (std::size_t i = 0; i < tables[slice].size(); ++i) {
      const auto previous = tables[slice - 1][i];
      tables[slice][i] = static_cast<std::uint16_t>((previous << 8) ^
                                                    tables[0][previous >> 8]);
    }
  }
  return tables;
}

constexpr auto kTables = MakeTables();

}  // namespace

namespace detail {

std::uint16_t Crc16Update(std::uint16_t crc, const void* data,
                          std::size_t n) noexcept {
  const auto *bytes = static_cast<const std::uint8_t *>(data);
  // Fold eight bytes without the per-byte dependency chain. Separate byte
  // loads preserve unaligned input support and work on either byte order.
  while (n >= 8) {
    crc = static_cast<std::uint16_t>(
        kTables[7][(crc >> 8) ^ bytes[0]] ^
        kTables[6][(crc & 0xFF) ^ bytes[1]] ^ kTables[5][bytes[2]] ^
        kTables[4][bytes[3]] ^ kTables[3][bytes[4]] ^ kTables[2][bytes[5]] ^
        kTables[1][bytes[6]] ^ kTables[0][bytes[7]]);
    bytes += 8;
    n -= 8;
  }
  for (std::size_t i = 0; i < n; ++i) {
    crc = static_cast<std::uint16_t>((crc << 8) ^
                                     kTables[0][(crc >> 8) ^ bytes[i]]);
  }
  return crc;
}

}  // namespace detail

std::uint16_t Crc16(const void* data, std::size_t n) noexcept {
  return detail::Crc16Update(0xFFFF, data, n);
}

}  // namespace visio_schema::wire
