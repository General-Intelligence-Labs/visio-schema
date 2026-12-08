#include "visio_schema/wire/codec/frame.hpp"

#include <pb_decode.h>
#include <pb_encode.h>

#include "visio_schema/wire/codec/crc16.hpp"
#include "internal.hpp"

namespace visio_schema::wire {

namespace {

void PackU16LE(std::string* dst, std::uint16_t v) {
  dst->push_back(static_cast<char>(v & 0xFF));
  dst->push_back(static_cast<char>((v >> 8) & 0xFF));
}

std::uint16_t ReadU16LE(const char* p) {
  return static_cast<std::uint16_t>(
      (static_cast<std::uint8_t>(p[0])) |
      (static_cast<std::uint8_t>(p[1]) << 8));
}

visio_schema_v1_wire_Header ToHeader(const Message& msg) {
  visio_schema_v1_wire_Header h = visio_schema_v1_wire_Header_init_zero;
  h.stream_id = msg.stream_id;
  h.seq = msg.seq;
  h.has_timestamp = true;
  h.timestamp = msg.timestamp;
  h.keyframe = msg.keyframe;
  h.clock_authority_epoch = msg.clock_authority_epoch;
  h.clock_revision = msg.clock_revision;
  h.has_sync_point = msg.sync_point.valid();
  h.sync_point = {msg.sync_point.authority_epoch, msg.sync_point.grid_generation,
                  msg.sync_point.frame_index};
  return h;
}

}  // namespace

const char* FrameStatusName(FrameStatus s) noexcept {
  switch (s) {
    case FrameStatus::kOk: return "ok";
    case FrameStatus::kFrameTooShort: return "frame_too_short";
    case FrameStatus::kHeaderLenOverflow: return "header_len_overflow";
    case FrameStatus::kCrcMismatch: return "crc_mismatch";
    case FrameStatus::kHeaderParseError: return "header_parse_error";
  }
  return "unknown";
}

namespace detail {

std::size_t EncodeFrameHead(const Message& msg, std::uint8_t* out) noexcept {
  visio_schema_v1_wire_Header header = ToHeader(msg);
  // The Header is bounded by the generated max size, which is far under the u8
  // HEADER_LEN cap — so the buffer always fits and pb_encode can't fail.
  pb_ostream_t os = pb_ostream_from_buffer(out + 1, kFrameHeadMax - 1);
  pb_encode(&os, visio_schema_v1_wire_Header_fields, &header);
  out[0] = static_cast<std::uint8_t>(os.bytes_written);  // HEADER_LEN (u8)
  return 1 + os.bytes_written;
}

}  // namespace detail

std::string EncodeFrame(const Message& msg) {
  std::uint8_t head[detail::kFrameHeadMax];
  const std::size_t head_len = detail::EncodeFrameHead(msg, head);
  std::string out;
  out.reserve(head_len + msg.payload.size() + 2);
  out.append(reinterpret_cast<const char*>(head), head_len);
  out.append(msg.payload);
  const std::uint16_t crc = Crc16(out.data(), out.size());
  PackU16LE(&out, crc);
  return out;
}

FrameStatus DecodeFrame(std::string_view frame, Message* out) {
  if (frame.size() < 3) {
    return FrameStatus::kFrameTooShort;
  }
  const std::uint8_t header_len = static_cast<std::uint8_t>(frame[0]);
  const std::size_t payload_end = 1u + header_len;
  if (payload_end + 2 > frame.size()) {
    return FrameStatus::kHeaderLenOverflow;
  }
  const std::string_view covered = frame.substr(0, frame.size() - 2);
  const std::uint16_t got_crc = ReadU16LE(frame.data() + frame.size() - 2);
  if (got_crc != Crc16(covered.data(), covered.size())) {
    return FrameStatus::kCrcMismatch;
  }

  visio_schema_v1_wire_Header header = visio_schema_v1_wire_Header_init_zero;
  pb_istream_t is = pb_istream_from_buffer(
      reinterpret_cast<const pb_byte_t*>(frame.data() + 1), header_len);
  if (!pb_decode(&is, visio_schema_v1_wire_Header_fields, &header)) {
    return FrameStatus::kHeaderParseError;
  }

  out->stream_id = header.stream_id;
  out->seq = header.seq;
  out->timestamp = header.timestamp;
  out->keyframe = header.keyframe;
  out->clock_authority_epoch = header.clock_authority_epoch;
  out->clock_revision = header.clock_revision;
  out->sync_point = header.has_sync_point
      ? SyncPoint{header.sync_point.authority_epoch, header.sync_point.grid_generation,
                  header.sync_point.frame_index} : SyncPoint{};
  out->payload = std::string_view(frame.data() + payload_end,
                                  frame.size() - payload_end - 2);
  return FrameStatus::kOk;
}

}  // namespace visio_schema::wire
