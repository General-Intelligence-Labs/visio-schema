// requests.cc - see requests.hpp.
#include "plugin/requests.hpp"

#include <algorithm>
#include <cctype>
#include <climits>

#include "plugin/pb_wire.hpp"
#include "visio_schema/plugin/digest.hpp"

namespace visio_schema {
namespace plugin {

namespace {

// A repeated enum, packed or not.
bool Enums(pb::Reader& r, int type, std::vector<std::int32_t>& out) {
    std::uint64_t v = 0;
    if (type == pb::kVarint) {
        if (!r.Varint(v)) return false;
        out.push_back(static_cast<std::int32_t>(v));
        return true;
    }
    std::string packed;
    if (type != pb::kBytes || !r.Bytes(packed)) return false;
    pb::Reader p(packed);
    while (!p.done()) {
        if (!p.Varint(v)) return false;
        out.push_back(static_cast<std::int32_t>(v));
    }
    return true;
}

bool Segment1(const std::string& bytes, Segment& seg) {
    pb::Reader r(bytes);
    std::uint32_t field;
    int type;
    bool have = false;
    while (r.Next(field, type)) {
        if (field == 1 && type == pb::kBytes) {
            seg = Segment{};
            if (!r.Bytes(seg.data)) return false;
            have = true;
        } else if (field == 2 && type == pb::kBytes) {
            std::string range;
            if (!r.Bytes(range)) return false;
            pb::Reader f(range);
            std::uint64_t vals[4] = {0, 0, 0, 0};
            std::uint32_t ff;
            int ft;
            while (f.Next(ff, ft)) {
                if (ff >= 1 && ff <= 3 && ft == pb::kVarint) {
                    if (!f.Varint(vals[ff])) return false;
                } else if (!f.Skip(ft)) {
                    return false;
                }
            }
            if (!f.ok() || vals[1] > INT32_MAX) return false;
            seg = Segment{};
            seg.is_file = true;
            seg.host_fd = static_cast<int>(vals[1]);
            seg.offset = vals[2];
            seg.length = vals[3];
            have = true;
        } else if (!r.Skip(type)) {
            return false;
        }
    }
    return r.ok() && have;
}

bool KnownDigests(const std::vector<std::int32_t>& algorithms) {
    return std::all_of(algorithms.begin(), algorithms.end(), [](std::int32_t a) {
        return a >= kDigestSha256 && a <= kDigestCrc64Ecma;
    });
}

bool HttpUrl(const std::string& url) {
    std::string head = url.substr(0, 8);
    std::transform(head.begin(), head.end(), head.begin(),
                   [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
    std::size_t host = 0;
    if (head.compare(0, 7, "http://") == 0) host = 7;
    if (head.compare(0, 8, "https://") == 0) host = 8;
    return host != 0 && url.size() > host;
}

}  // namespace

bool ParseHttpRequest(const std::string& raw, HttpRequest& out) {
    pb::Reader r(raw);
    std::uint32_t field;
    int type;
    while (r.Next(field, type)) {
        std::uint64_t v = 0;
        std::string bytes;
        if (field == 1 && type == pb::kBytes) {
            if (!r.Bytes(out.method)) return false;
        } else if (field == 2 && type == pb::kBytes) {
            if (!r.Bytes(out.url)) return false;
        } else if (field == 3 && type == pb::kBytes) {
            if (!r.Bytes(bytes)) return false;
            std::pair<std::string, std::string> header;
            pb::Reader hr(bytes);
            std::uint32_t hf;
            int ht;
            while (hr.Next(hf, ht)) {
                if (hf == 1 && ht == pb::kBytes) {
                    if (!hr.Bytes(header.first)) return false;
                } else if (hf == 2 && ht == pb::kBytes) {
                    if (!hr.Bytes(header.second)) return false;
                } else if (!hr.Skip(ht)) {
                    return false;
                }
            }
            if (!hr.ok() || header.first.empty()) return false;
            out.headers.push_back(std::move(header));
        } else if (field == 4 && type == pb::kBytes) {
            Segment seg;
            if (!r.Bytes(bytes) || !Segment1(bytes, seg)) return false;
            out.body.push_back(std::move(seg));
        } else if (field == 5 && type == pb::kVarint) {
            if (!r.Varint(v)) return false;
            out.timeout_ms = static_cast<std::uint32_t>(std::min<std::uint64_t>(v, UINT32_MAX));
        } else if (field == 6 && type == pb::kVarint) {
            if (!r.Varint(v)) return false;
            out.follow_redirects = v != 0;
        } else if (field == 7 && type == pb::kBytes) {
            if (!r.Bytes(bytes)) return false;
            out.required_features.push_back(std::move(bytes));
        } else if (field == 8) {
            if (!Enums(r, type, out.body_digests)) return false;
        } else if (!r.Skip(type)) {
            return false;
        }
    }
    return r.ok() && !out.method.empty() && HttpUrl(out.url) && KnownDigests(out.body_digests);
}

bool ParseDigestRequest(const std::string& raw, DigestRequest& out) {
    pb::Reader r(raw);
    std::uint32_t field;
    int type;
    while (r.Next(field, type)) {
        if (field == 1) {
            if (!Enums(r, type, out.algorithms)) return false;
        } else if (field == 2 && type == pb::kBytes) {
            std::string bytes;
            Segment seg;
            if (!r.Bytes(bytes) || !Segment1(bytes, seg)) return false;
            out.input.push_back(std::move(seg));
        } else if (!r.Skip(type)) {
            return false;
        }
    }
    return r.ok() && !out.algorithms.empty() && KnownDigests(out.algorithms);
}

std::string EncodeHttpHead(std::uint32_t status,
                           const std::vector<std::pair<std::string, std::string>>& headers) {
    std::string out;
    pb::PutInt(out, 1, status);
    for (const auto& [name, value] : headers) {
        std::string header;
        pb::PutBytes(header, 1, name);
        pb::PutBytes(header, 2, value);
        pb::PutBytes(out, 2, header);
    }
    return out;
}

std::string EncodeHttpDone(const HttpDone& done) {
    std::string out;
    pb::PutInt(out, 1, done.error);
    if (!done.message.empty()) pb::PutBytes(out, 2, done.message);
    pb::PutInt(out, 3, done.status);
    pb::PutInt(out, 4, static_cast<std::int64_t>(done.bytes_sent));
    pb::PutInt(out, 5, static_cast<std::int64_t>(done.bytes_received));
    for (const auto& [algorithm, value] : done.digests) {
        std::string digest;
        pb::PutInt(digest, 1, algorithm);
        pb::PutBytes(digest, 2, value);
        pb::PutBytes(out, 6, digest);
    }
    return out;
}

}  // namespace plugin
}  // namespace visio_schema
