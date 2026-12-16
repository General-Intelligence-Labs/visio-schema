#include "visio_schema/wire/codec/crc64.hpp"

#include <gtest/gtest.h>
#include <sys/mman.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <cstdint>
#include <string>
#include <vector>

namespace {

// Every case runs for both algorithms: they share the slicing code, and only
// the polynomial (the oracle's input) and the check value differ.
struct Algorithm {
    const char* name;
    std::uint64_t (*update)(std::uint64_t, const void*, std::size_t);
    std::uint64_t reflected;
    std::uint64_t check;  // of "123456789"
};

constexpr Algorithm kAlgorithms[] = {
    {"Ecma", visio_schema::wire::Crc64EcmaUpdate, 0xC96C5795D7870F42ull,
     0x995dc9bbdf1939faull},
    {"Nvme", visio_schema::wire::Crc64NvmeUpdate, 0x9A6C9329AC4BC9B5ull,
     0xae8b14860a799888ull},
};

void fill(unsigned char* data, std::size_t size) {
    std::uint32_t state = 0x9e3779b9;
    for (std::size_t i = 0; i < size; ++i) {
        state ^= state << 13;
        state ^= state >> 17;
        state ^= state << 5;
        data[i] = static_cast<unsigned char>(state);
    }
}

class Crc64 : public ::testing::TestWithParam<Algorithm> {
protected:
    std::uint64_t update(std::uint64_t crc, const void* data,
                         std::size_t size) const {
        return GetParam().update(crc, data, size);
    }

    // Independent bit-at-a-time oracle: no production lookup tables or helper.
    std::uint64_t reference(std::uint64_t crc, const unsigned char* data,
                            std::size_t size) const {
        const auto polynomial = GetParam().reflected;
        crc = ~crc;
        for (std::size_t i = 0; i < size; ++i) {
            crc ^= data[i];
            for (int bit = 0; bit < 8; ++bit)
                crc = (crc >> 1) ^ ((crc & 1) ? polynomial : 0);
        }
        return ~crc;
    }

    void check_offsets(const unsigned char* data, std::size_t offset) const {
        constexpr std::uint64_t seeds[] = {0, UINT64_MAX, 0x0123456789abcdefull};
        for (const auto seed : seeds)
            for (std::size_t size = 0; size <= 129; ++size) {
                SCOPED_TRACE(::testing::Message() << "offset=" << offset
                                                  << " size=" << size
                                                  << " seed=" << seed);
                EXPECT_EQ(update(seed, data, size), reference(seed, data, size));
            }
    }
};

TEST_P(Crc64, KnownVector) {
    EXPECT_EQ(update(0, "123456789", 9), GetParam().check);
}

TEST_P(Crc64, EmptyInput) {
    constexpr std::uint64_t seeds[] = {0, UINT64_MAX, 0x123456789abcdef0ull};
    for (const auto seed : seeds) EXPECT_EQ(update(seed, nullptr, 0), seed);
}

TEST_P(Crc64, ShortUnalignedInput) {
    std::array<unsigned char, 145> data{};
    fill(data.data(), data.size());
    for (std::size_t offset = 0; offset < 16; ++offset)
        check_offsets(data.data() + offset, offset);
}

TEST_P(Crc64, EveryByteValue) {
    std::array<unsigned char, 17> data{};
    for (unsigned value = 0; value < 256; ++value) {
        data.fill(static_cast<unsigned char>(value));
        for (const auto size : {1u, 4u, 7u, 8u, 9u, 15u, 16u, 17u})
            EXPECT_EQ(update(0, data.data(), size),
                      reference(0, data.data(), size));
    }
}

TEST_P(Crc64, ChunkedUpdates) {
    std::vector<unsigned char> data(131073);
    fill(data.data(), data.size());
    constexpr std::uint64_t seeds[] = {0, UINT64_MAX, 0x0123456789abcdefull};
    for (const auto seed : seeds) {
        const auto expected = reference(seed, data.data(), data.size());
        for (const auto chunk : {1u, 3u, 4u, 7u, 8u, 9u, 1237u, 65536u}) {
            auto crc = seed;
            for (std::size_t offset = 0; offset < data.size(); offset += chunk) {
                const auto size =
                    std::min<std::size_t>(chunk, data.size() - offset);
                crc = update(crc, data.data() + offset, size);
                EXPECT_EQ(update(crc, nullptr, 0), crc);
            }
            EXPECT_EQ(crc, expected) << "seed=" << seed << " chunk=" << chunk;
        }
    }
}

TEST_P(Crc64, LargeReads) {
    std::vector<unsigned char> data(131073);
    fill(data.data(), data.size());
    for (const auto size : {16383u, 16384u, 65535u, 65536u, 131072u, 131073u})
        EXPECT_EQ(update(0, data.data(), size), reference(0, data.data(), size));
}

TEST_P(Crc64, MixedReadSizes) {
    std::vector<unsigned char> data(196657);
    fill(data.data(), data.size());
    const auto* input = data.data() + 3;
    const auto length = data.size() - 6;
    constexpr std::array<std::size_t, 12> sizes = {
        0, 1, 3, 4, 5, 7, 8, 9, 31, 4093, 65535, 65536};
    constexpr std::uint64_t seeds[] = {0, UINT64_MAX, 0x0123456789abcdefull};
    for (const auto seed : seeds) {
        auto crc = seed;
        std::size_t offset = 0, turn = 0;
        while (offset < length) {
            const auto size =
                std::min(sizes[turn % sizes.size()], length - offset);
            crc = update(crc, input + offset, size);
            offset += size;
            ++turn;
        }
        EXPECT_EQ(crc, reference(seed, input, length));
    }
}

class GuardedInput : public Crc64 {
protected:
    void SetUp() override {
        const long page = ::sysconf(_SC_PAGESIZE);
        ASSERT_GT(page, 129);
        page_ = static_cast<std::size_t>(page);
        mapping_ = ::mmap(nullptr, page_ * 3, PROT_NONE,
                          MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        ASSERT_NE(mapping_, MAP_FAILED);
        data_ = static_cast<unsigned char*>(mapping_) + page_;
        ASSERT_EQ(::mprotect(data_, page_, PROT_READ | PROT_WRITE), 0);
        fill(data_, page_);
    }

    void TearDown() override {
        if (mapping_ != MAP_FAILED) {
            EXPECT_EQ(::munmap(mapping_, page_ * 3), 0);
        }
    }

    void* mapping_ = MAP_FAILED;
    unsigned char* data_ = nullptr;
    std::size_t page_ = 0;
};

TEST_P(GuardedInput, ExactReadBounds) {
    for (std::size_t size = 0; size <= 129; ++size) {
        EXPECT_EQ(update(0, data_, size), reference(0, data_, size));
        const auto* end = data_ + page_ - size;
        EXPECT_EQ(update(0, end, size), reference(0, end, size));
    }
}

std::string AlgorithmName(const ::testing::TestParamInfo<Algorithm>& info) {
    return info.param.name;
}

INSTANTIATE_TEST_SUITE_P(Algorithms, Crc64, ::testing::ValuesIn(kAlgorithms),
                         AlgorithmName);
INSTANTIATE_TEST_SUITE_P(Algorithms, GuardedInput,
                         ::testing::ValuesIn(kAlgorithms), AlgorithmName);

}  // namespace
