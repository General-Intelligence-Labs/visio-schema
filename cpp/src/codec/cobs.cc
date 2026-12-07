#include "visio_schema/wire/codec/cobs.hpp"

#include "cobs_writer.hpp"

namespace visio_schema::wire {

std::vector<std::uint8_t> CobsEncode(std::string_view data) {
  std::vector<std::uint8_t> out;
  out.reserve(data.size() + data.size() / 254 + 1);
  detail::CobsWriter cobs(out);
  cobs.Put(reinterpret_cast<const std::uint8_t*>(data.data()), data.size());
  cobs.Finish();
  return out;
}

bool CobsDecode(std::string_view encoded, std::vector<std::uint8_t>* out) {
  std::size_t i = 0;
  while (i < encoded.size()) {
    auto code = static_cast<std::uint8_t>(encoded[i]);
    if (code == 0) return false;
    std::size_t end = i + code;
    if (end > encoded.size()) return false;
    for (std::size_t j = i + 1; j < end; ++j) {
      auto b = static_cast<std::uint8_t>(encoded[j]);
      if (b == 0) return false;
      out->push_back(b);
    }
    i = end;
    // Append an implicit zero unless this was the last block, or this
    // block was a full 254-byte non-zero run.
    if (i < encoded.size() && code != 0xFF) {
      out->push_back(0);
    }
  }
  return true;
}

}  // namespace visio_schema::wire
