#include "../src/codec/crc16_update.hpp"
#include "visio_schema/wire/codec/crc16.hpp"

#include <gtest/gtest.h>

#include <algorithm>
#include <array>
#include <cstdint>
#include <random>
#include <string>
#include <string_view>
#include <vector>

namespace {

std::uint16_t Crc(std::string_view s) {
  return visio_schema::wire::Crc16(s.data(), s.size());
}

std::uint16_t Reference(const void *data, std::size_t size,
                        std::uint16_t crc = 0xFFFF) {
  const auto *bytes = static_cast<const std::uint8_t *>(data);
  for (std::size_t i = 0; i < size; ++i) {
    crc ^= static_cast<std::uint16_t>(bytes[i]) << 8;
    for (unsigned bit = 0; bit < 8; ++bit) {
      const bool high = (crc & 0x8000) != 0;
      crc = static_cast<std::uint16_t>(crc << 1);
      if (high)
        crc ^= 0x1021;
    }
  }
  return crc;
}

TEST(Crc16, CheckValue) {
  EXPECT_EQ(Crc("123456789"), 0x29B1);
}

TEST(Crc16, Empty) {
  EXPECT_EQ(Crc(""), 0xFFFF);
}

TEST(Crc16, IncrementalChunks) {
  std::array<std::uint8_t, 8199> bytes{};
  for (std::size_t i = 0; i < bytes.size(); ++i)
    bytes[i] = i * 37;
  const std::array<std::uint16_t, 4> seeds{0, 0xFFFF, 0x1357, 0x8000};
  const std::array<std::size_t, 7> chunks{1, 7, 8, 9, 4095, 4096, 4097};
  for (std::size_t scenario = 0; scenario < seeds.size() * chunks.size() * 8;
       ++scenario) {
    const auto seed = seeds[scenario / (chunks.size() * 8)];
    const auto chunk = chunks[(scenario / 8) % chunks.size()];
    const auto offset = scenario % 8;
    const auto *data = bytes.data() + offset;
    const auto size = bytes.size() - offset;
    EXPECT_EQ(visio_schema::wire::detail::Crc16Update(seed, nullptr, 0), seed);
    auto crc = seed;
    for (std::size_t at = 0; at < size; at += chunk) {
      const auto count = std::min(chunk, size - at);
      crc = visio_schema::wire::detail::Crc16Update(crc, data + at, count);
      EXPECT_EQ(visio_schema::wire::detail::Crc16Update(crc, nullptr, 0), crc);
    }
    EXPECT_EQ(crc, Reference(data, size, seed))
        << seed << ' ' << offset << ' ' << chunk;
  }
}

TEST(Crc16, KnownValues) {
  EXPECT_EQ(Crc("A"), 0xB915);
  EXPECT_EQ(Crc("AB"), 0x4B74);
  EXPECT_EQ(Crc(std::string(16, '\xff')), 0x6A4B);
}

TEST(Crc16, ReferencePrefixes) {
  std::array<std::uint8_t, 1064> bytes{};
  std::uint32_t state = 0x12345678;
  for (auto &byte : bytes) {
    state ^= state << 13;
    state ^= state >> 17;
    state ^= state << 5;
    byte = static_cast<std::uint8_t>(state);
  }
  for (std::size_t offset = 0; offset < 8; ++offset) {
    for (std::size_t size = 0; size <= 1056; ++size) {
      const auto *data = bytes.data() + offset;
      EXPECT_EQ(visio_schema::wire::Crc16(data, size), Reference(data, size))
          << "offset=" << offset << " size=" << size;
    }
  }
}

TEST(Crc16, LargePatterns) {
  std::vector<std::uint8_t> bytes(262144 + 8);
  for (unsigned pattern = 0; pattern < 3; ++pattern) {
    for (std::size_t i = 0; i < bytes.size(); ++i) {
      bytes[i] = pattern == 0 ? 0 : pattern == 1 ? 0xFF : i % 256;
    }
    for (std::size_t offset = 0; offset < 8; ++offset) {
      const auto *data = bytes.data() + offset;
      EXPECT_EQ(visio_schema::wire::Crc16(data, 262144),
                Reference(data, 262144))
          << "pattern=" << pattern << " offset=" << offset;
    }
  }
}

// Compare the batched table walk with the polynomial over short inputs and
// large random buffers.
TEST(Crc16, MatchesTheBitwiseDefinition) {
  std::mt19937 rng(7);
  std::uniform_int_distribution<int> any(0, 255);
  for (std::size_t n : {0u, 1u, 2u, 3u, 4u, 5u, 7u, 8u, 9u, 255u, 1024u, 33033u}) {
    std::string s(n, '\0');
    for (auto& c : s) c = static_cast<char>(any(rng));
    EXPECT_EQ(Crc(s), Reference(s.data(), s.size())) << n;
  }
}

}  // namespace
