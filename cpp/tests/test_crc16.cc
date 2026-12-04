#include "visio_schema/wire/codec/crc16.hpp"

#include <gtest/gtest.h>

#include <cstdint>
#include <random>
#include <string>
#include <string_view>

namespace {

std::uint16_t Crc(std::string_view s) {
  return visio_schema::wire::Crc16(s.data(), s.size());
}

TEST(Crc16, CheckValue) {
  EXPECT_EQ(Crc("123456789"), 0x29B1);
}

TEST(Crc16, Empty) {
  EXPECT_EQ(Crc(""), 0xFFFF);
}

TEST(Crc16, KnownValues) {
  EXPECT_EQ(Crc("A"), 0xB915);
  EXPECT_EQ(Crc("AB"), 0x4B74);
  EXPECT_EQ(Crc(std::string(16, '\xff')), 0x6A4B);
}

// The slice-by-4 table walk against the polynomial itself, over lengths that
// leave every remainder of the four-byte stride.
TEST(Crc16, MatchesTheBitwiseDefinition) {
  const auto bitwise = [](const std::string& s) {
    std::uint16_t crc = 0xFFFF;
    for (unsigned char c : s) {
      crc ^= static_cast<std::uint16_t>(c << 8);
      for (int i = 0; i < 8; ++i)
        crc = (crc & 0x8000) ? static_cast<std::uint16_t>((crc << 1) ^ 0x1021)
                             : static_cast<std::uint16_t>(crc << 1);
    }
    return crc;
  };
  std::mt19937 rng(7);
  std::uniform_int_distribution<int> any(0, 255);
  for (std::size_t n : {0u, 1u, 2u, 3u, 4u, 5u, 7u, 8u, 9u, 255u, 1024u, 33033u}) {
    std::string s(n, '\0');
    for (auto& c : s) c = static_cast<char>(any(rng));
    EXPECT_EQ(Crc(s), bitwise(s)) << n;
  }
}

}  // namespace
