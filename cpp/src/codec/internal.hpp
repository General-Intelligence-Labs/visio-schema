// Codec internals shared by the frame codec and the stream framer. Not part of
// the installed API: the public surface stays EncodeFrame / DecodeFrame /
// CobsEncode / Crc16 / EncodeFramed.
#pragma once

#include <cstddef>
#include <cstdint>

#include "crc16_update.hpp"
#include "visio_schema/v1/wire/header.pb.h"
#include "visio_schema/wire/message.hpp"

namespace visio_schema::wire::detail {

// [HEADER_LEN u8][Header protobuf] — the frame bytes before the payload.
constexpr std::size_t kFrameHeadMax = 1 + visio_schema_v1_wire_Header_size;
// Writes the frame head for `msg` into `out` (kFrameHeadMax bytes) and returns
// its length.
std::size_t EncodeFrameHead(const Message& msg, std::uint8_t* out) noexcept;

}  // namespace visio_schema::wire::detail
