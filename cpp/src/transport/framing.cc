#include "visio_schema/transport/framing.hpp"

#include <algorithm>
#include <cstring>
#include <string>
#include <string_view>

#include "visio_schema/log.hpp"
#include "visio_schema/wire/codec/cobs.hpp"
#include "visio_schema/wire/codec/frame.hpp"
#include "../codec/cobs_writer.hpp"
#include "../codec/internal.hpp"

namespace visio_schema::transport {

std::vector<Message> ExtractFrames(std::vector<std::uint8_t>& rx_buf) {
  std::vector<Message> out;
  std::vector<std::uint8_t> decoded;  // reused scratch across frames
  // Advance a cursor and decode each COBS run straight from rx_buf (no per-frame
  // copy), then erase all consumed bytes ONCE — O(n) instead of an O(remaining)
  // shift per frame.
  std::size_t pos = 0;
  while (pos < rx_buf.size()) {
    auto begin = rx_buf.begin() + pos;
    auto it = std::find(begin, rx_buf.end(), std::uint8_t{0});
    if (it == rx_buf.end()) break;  // partial trailing frame: keep it for next read
    const std::size_t delim = static_cast<std::size_t>(it - rx_buf.begin());
    const std::size_t len = delim - pos;
    if (len == 0) {  // bare 0x00; skip empty frame
      pos = delim + 1;
      continue;
    }
    std::string_view enc_view{
        reinterpret_cast<const char*>(rx_buf.data() + pos), len};
    pos = delim + 1;
    decoded.clear();
    if (!visio_schema::wire::CobsDecode(enc_view, &decoded)) {
      log::Write(log::Severity::kWarning,
                 "visio-schema: COBS decode failed (%zu bytes)",
                 static_cast<std::size_t>(len));
      continue;
    }
    Message msg;
    std::string_view frame_view{reinterpret_cast<const char*>(decoded.data()),
                                decoded.size()};
    const auto status = visio_schema::wire::DecodeFrame(frame_view, &msg);
    if (status != visio_schema::wire::FrameStatus::kOk) {
      log::Write(log::Severity::kWarning,
                 "visio-schema: frame decode dropped: %s",
                 visio_schema::wire::FrameStatusName(status));
      continue;
    }
    out.push_back(std::move(msg));
  }
  rx_buf.erase(rx_buf.begin(), rx_buf.begin() + pos);
  return out;
}

// One pass over the payload instead of five: the old path copied header and
// payload into a frame string, CRC'd it a byte at a time, value-initialised a
// vector, COBS'd it a byte at a time, then reallocated it to append the
// delimiter. The payload is CRC'd and COBS'd a chunk at a time, so the second
// read of each chunk comes from L1.
std::vector<std::uint8_t> EncodeFramed(const Message& msg) {
  namespace wd = visio_schema::wire::detail;
  std::uint8_t head[wd::kFrameHeadMax];
  const std::size_t head_len = wd::EncodeFrameHead(msg, head);
  const std::string& payload = msg.payload.str();
  const auto* body = reinterpret_cast<const std::uint8_t*>(payload.data());
  const std::size_t raw = head_len + payload.size() + 2;
  std::vector<std::uint8_t> out;
  out.reserve(raw + raw / 254 + 2);  // code bytes + delimiter
  wd::CobsWriter cobs(out);
  std::uint16_t crc = wd::Crc16Update(0xFFFF, head, head_len);
  cobs.Put(head, head_len);
  constexpr std::size_t kChunk = 4096;
  for (std::size_t off = 0; off < payload.size(); off += kChunk) {
    const std::size_t n = std::min(kChunk, payload.size() - off);
    crc = wd::Crc16Update(crc, body + off, n);
    cobs.Put(body + off, n);
  }
  const std::uint8_t tail[2] = {static_cast<std::uint8_t>(crc & 0xFF),
                                static_cast<std::uint8_t>(crc >> 8)};
  cobs.Put(tail, sizeof(tail));
  cobs.Finish();
  out.push_back(0);
  return out;
}

}  // namespace visio_schema::transport
