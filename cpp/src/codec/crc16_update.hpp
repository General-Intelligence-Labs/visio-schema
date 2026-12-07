// CRC16 internals shared by the codec and the stream framer. Not part of the
// installed API. Kept apart from internal.hpp so consumers that compile only
// crc16.cc need no generated nanopb headers.
#pragma once

#include <cstddef>
#include <cstdint>

namespace visio_schema::wire::detail {

// CRC16-CCITT (poly 0x1021, MSB-first) folded over `n` more bytes. Crc16(d, n)
// is Crc16Update(0xFFFF, d, n), so a frame's CRC can be built over pieces that
// are never concatenated.
std::uint16_t Crc16Update(std::uint16_t crc, const void* data,
                          std::size_t n) noexcept;

}  // namespace visio_schema::wire::detail
