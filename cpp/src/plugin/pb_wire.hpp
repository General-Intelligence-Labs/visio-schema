// pb_wire.hpp - just enough of the protobuf wire format for the plugin ABI's
// own messages (plugin/abi.proto): the core reads HttpRequest and
// DigestRequest, and writes TopicInfo and DigestDone. Everything else crosses
// the boundary as opaque bytes, so the core needs no generated bindings.
#ifndef VISIO_SCHEMA_PLUGIN_PB_WIRE_HPP
#define VISIO_SCHEMA_PLUGIN_PB_WIRE_HPP

#include <cstddef>
#include <cstdint>
#include <string>

namespace visio_schema {
namespace plugin {
namespace pb {

enum WireType { kVarint = 0, kFixed64 = 1, kBytes = 2, kFixed32 = 5 };

class Reader {
 public:
    Reader(const std::uint8_t* data, std::size_t len) : p_(data), end_(data + len) {}
    explicit Reader(const std::string& s)
        : Reader(reinterpret_cast<const std::uint8_t*>(s.data()), s.size()) {}

    // The next field's number and wire type; false at the end or on bad input
    // (then ok() is false).
    bool Next(std::uint32_t& field, int& type) {
        if (p_ == end_) return false;
        std::uint64_t key = 0;
        if (!Varint(key)) return false;
        field = static_cast<std::uint32_t>(key >> 3);
        type = static_cast<int>(key & 7);
        if (field == 0) return Fail();
        return true;
    }
    bool Varint(std::uint64_t& v) {
        v = 0;
        for (int shift = 0; shift < 64; shift += 7) {
            if (p_ == end_) return Fail();
            const std::uint8_t b = *p_++;
            v |= static_cast<std::uint64_t>(b & 0x7f) << shift;
            if (!(b & 0x80)) return true;
        }
        return Fail();
    }
    bool Bytes(std::string& out) {
        std::uint64_t n = 0;
        if (!Varint(n)) return false;
        if (n > static_cast<std::uint64_t>(end_ - p_)) return Fail();
        out.assign(reinterpret_cast<const char*>(p_), static_cast<std::size_t>(n));
        p_ += n;
        return true;
    }
    bool Skip(int type) {
        std::uint64_t v = 0;
        std::string ignored;
        switch (type) {
            case kVarint: return Varint(v);
            case kFixed64: return Advance(8);
            case kBytes: return Bytes(ignored);
            case kFixed32: return Advance(4);
            default: return Fail();
        }
    }
    bool ok() const { return ok_; }
    bool done() const { return p_ == end_; }

 private:
    bool Advance(std::size_t n) {
        if (n > static_cast<std::size_t>(end_ - p_)) return Fail();
        p_ += n;
        return true;
    }
    bool Fail() {
        ok_ = false;
        p_ = end_;
        return false;
    }
    const std::uint8_t* p_;
    const std::uint8_t* end_;
    bool ok_ = true;
};

inline void PutVarint(std::string& out, std::uint64_t v) {
    while (v >= 0x80) {
        out.push_back(static_cast<char>((v & 0x7f) | 0x80));
        v >>= 7;
    }
    out.push_back(static_cast<char>(v));
}
inline void PutTag(std::string& out, std::uint32_t field, WireType type) {
    PutVarint(out, (static_cast<std::uint64_t>(field) << 3) | type);
}
inline void PutBytes(std::string& out, std::uint32_t field, const std::string& value) {
    PutTag(out, field, kBytes);
    PutVarint(out, value.size());
    out += value;
}
// proto3: a zero scalar is not written.
inline void PutInt(std::string& out, std::uint32_t field, std::int64_t value) {
    if (value == 0) return;
    PutTag(out, field, kVarint);
    PutVarint(out, static_cast<std::uint64_t>(value));  // negative: 10-byte two's complement
}

}  // namespace pb
}  // namespace plugin
}  // namespace visio_schema

#endif  // VISIO_SCHEMA_PLUGIN_PB_WIRE_HPP
