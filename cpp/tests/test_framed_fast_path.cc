// EncodeFramed is a fused single pass (slice-by-4 CRC + memchr/memcpy COBS),
// and CobsEncode shares its COBS writer. The contract is that both are
// byte-identical to the textbook encoder they replaced — the reference below,
// kept here so the comparison does not lean on the code under test — for every
// payload shape the COBS block rules can hit.
#include <gtest/gtest.h>

#include <cstdint>
#include <random>
#include <string>
#include <string_view>
#include <vector>

#include "visio_schema/transport/framing.hpp"
#include "visio_schema/wire/codec/cobs.hpp"
#include "visio_schema/wire/codec/frame.hpp"
#include "visio_schema/wire/time.hpp"

using visio_schema::transport::EncodeFramed;
using visio_schema::wire::CobsEncode;
using visio_schema::wire::EncodeFrame;
using visio_schema::wire::Message;

namespace {

// One byte at a time, as CobsEncode was written before it shared the
// framer's writer. Canonical: a trailing full block emits no empty block.
std::vector<std::uint8_t> CobsReference(std::string_view data) {
  std::vector<std::uint8_t> out(1);
  std::size_t code_at = 0;
  std::uint8_t code = 1;
  bool block_open = true;
  for (char ch : data) {
    const auto b = static_cast<std::uint8_t>(ch);
    if (b != 0) {
      out.push_back(b);
      block_open = true;
      if (++code != 0xFF) continue;
    }
    out[code_at] = code;
    code_at = out.size();
    out.push_back(0);
    code = 1;
    block_open = b == 0;
  }
  if (block_open) {
    out[code_at] = code;
  } else {
    out.pop_back();
  }
  return out;
}

std::vector<std::uint8_t> Reference(const Message& msg) {
  const std::string frame = EncodeFrame(msg);
  auto out = CobsReference(frame);
  out.push_back(0);
  return out;
}

Message MakeMessage(std::string payload, std::uint32_t seq) {
  Message m;
  m.stream_id = 17;
  m.seq = seq;
  visio_schema::SetTimestampNs(&m.timestamp, 1'700'000'000'123'456'789LL + seq);
  m.keyframe = (seq % 3) == 0;
  m.payload = std::move(payload);
  return m;
}

// Payload shapes that walk every COBS branch: no zeros, all zeros, zeros at
// block edges, full 254-byte runs ending exactly at the input end, 0xFF data.
std::string Shaped(std::mt19937& rng, std::size_t n, int shape) {
  std::string s(n, '\0');
  std::uniform_int_distribution<int> any(0, 255), nz(1, 255), pct(0, 99);
  for (std::size_t i = 0; i < n; ++i) {
    switch (shape) {
      case 0: s[i] = static_cast<char>(nz(rng)); break;              // no zeros
      case 1: s[i] = 0; break;                                        // all zeros
      case 2: s[i] = static_cast<char>(any(rng)); break;              // uniform
      case 3: s[i] = static_cast<char>(pct(rng) < 30 ? 0 : nz(rng)); break;  // zero-dense
      case 4: s[i] = static_cast<char>(0xFF); break;                  // all 0xFF
      default: s[i] = static_cast<char>((i % 254 == 253) ? 0 : nz(rng)); break;  // edge zeros
    }
  }
  return s;
}

}  // namespace

TEST(FramedFastPath, CobsEncodeMatchesTheReference) {
  std::mt19937 rng(7);
  for (std::size_t n = 0; n <= 1100; ++n) {
    for (int shape = 0; shape < 6; ++shape) {
      const std::string s = Shaped(rng, n, shape);
      ASSERT_EQ(CobsEncode(s), CobsReference(s)) << "n=" << n << " shape=" << shape;
    }
  }
}

TEST(FramedFastPath, ByteIdenticalToReferenceAtBlockBoundaries) {
  std::mt19937 rng(11);
  // Sizes around the 254-byte COBS block and its multiples, once the frame
  // head and CRC are added in front/behind.
  for (std::size_t n = 0; n <= 1100; ++n) {
    for (int shape = 0; shape < 6; ++shape) {
      const Message m = MakeMessage(Shaped(rng, n, shape), static_cast<std::uint32_t>(n));
      ASSERT_EQ(EncodeFramed(m), Reference(m)) << "n=" << n << " shape=" << shape;
    }
  }
}

TEST(FramedFastPath, ByteIdenticalToReferenceForLargeRandomPayloads) {
  std::mt19937 rng(23);
  std::uniform_int_distribution<std::size_t> size(1, 70'000);
  for (int i = 0; i < 300; ++i) {
    const Message m = MakeMessage(Shaped(rng, size(rng), i % 6), static_cast<std::uint32_t>(i));
    ASSERT_EQ(EncodeFramed(m), Reference(m)) << "case " << i;
  }
}
