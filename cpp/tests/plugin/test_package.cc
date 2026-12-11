// The package rules (visio_schema/plugin/package.hpp): the golden corpus every
// implementation and client replays, and what the corpus cannot show.
#include "visio_schema/plugin/package.hpp"

#include <gtest/gtest.h>

#include <string>
#include <utility>
#include <vector>

#include "golden_vectors_test_util.hpp"

namespace vp = visio_schema::plugin;

namespace {

const char* kCorpus = "plugin_package_vectors.txt";

vp::PackageManifest ValidManifest() {
    vp::PackageManifest m;
    m.id = "com.example.motion";
    m.name = "Motion";
    m.version = "1.0.0";
    m.memory_kb = 256;
    return m;
}

// The kind the corpus names an abi/limit problem by: the subject its
// sentence opens with.
std::string KindOf(const vp::Problem& p) {
    static const std::pair<const char*, const char*> kKinds[] = {
        {"ABI ", "abi"},
        {"required features ", "features"},
        {"package ", "package"},
        {"resources.memory_kb ", "memory"},
        {"resources.storage_kb ", "storage"},
        {"outputs ", "outputs"},
        {"sounds ", "sounds"},
        {"settings ", "settings"},
    };
    for (const auto& [prefix, kind] : kKinds) {
        if (p.text.rfind(prefix, 0) == 0) return kind;
    }
    return "<" + p.text + ">";
}

std::string Repeat(const std::string& s, int n) {
    std::string out;
    for (int i = 0; i < n; ++i) out += s;
    return out;
}

}  // namespace

TEST(PluginPackageVectors, EveryCaseGetsItsVerdict) {
    const auto v = visio_golden::Load(kCorpus);
    ASSERT_TRUE(v.count("limits")) << "no corpus at " << VISIO_GOLDEN_DIR << "/" << kCorpus;
    vp::PluginLimits limits;
    ASSERT_TRUE(vp::DecodeLimits(v.at("limits").data(), v.at("limits").size(), limits));
    int cases = 0;
    for (const auto& [key, package] : v) {
        const auto dot = key.rfind(".package");
        if (dot == std::string::npos || dot + 8 != key.size()) continue;
        const std::string name = key.substr(0, dot);
        SCOPED_TRACE(name);
        vp::MemorySource source(package.data(), package.size());
        vp::Package pkg;
        const vp::Verdict verdict = vp::ReadPackage(source, limits, pkg);
        EXPECT_EQ(verdict.ok ? std::string("ok") : verdict.code, v.at(name + ".verdict"));
        EXPECT_EQ(verdict.message, v.at(name + ".message"));
        ++cases;
    }
    EXPECT_GE(cases, 40);
}

// The kinds a client finds are every abi/limit problem, not only the verdict's,
// in the order a device weighs them.
TEST(PluginPackageVectors, TheLimitProblemsAreTheCasesKinds) {
    const auto v = visio_golden::Load(kCorpus);
    vp::PluginLimits limits;
    ASSERT_TRUE(vp::DecodeLimits(v.at("limits").data(), v.at("limits").size(), limits));
    for (const auto& [key, package] : v) {
        const auto dot = key.rfind(".package");
        if (dot == std::string::npos || dot + 8 != key.size()) continue;
        const std::string name = key.substr(0, dot);
        vp::MemorySource source(package.data(), package.size());
        vp::Package pkg;
        std::string error;
        std::string kinds;
        if (vp::WalkPackage(source, pkg, error)) {
            for (const vp::Problem& p : vp::PackageProblems(pkg, limits)) {
                if (std::string(p.code) == vp::kInvalidPackage) continue;
                kinds += (kinds.empty() ? "" : ",") + KindOf(p);
            }
        }
        EXPECT_EQ(kinds, v.at(name + ".kinds")) << name;
    }
}

TEST(PluginLimitsWire, RoundTrips) {
    vp::PluginLimits l;
    l.abi_versions = {0, 3};
    l.features = {"http", "sounds"};
    l.max_package_bytes = 2097152;
    l.max_sound_bytes = 7;
    vp::PluginLimits back;
    const std::string bytes = vp::EncodeLimits(l);
    ASSERT_TRUE(vp::DecodeLimits(bytes.data(), bytes.size(), back));
    EXPECT_EQ(back.abi_versions, l.abi_versions);
    EXPECT_EQ(back.features, l.features);
    EXPECT_EQ(back.max_package_bytes, 2097152u);
    EXPECT_EQ(back.max_sound_bytes, 7u);
}

// The proto counts characters: 22 Chinese characters are a 66-byte name that
// a byte count refused at COMMIT after the SDK had built it.
TEST(PluginManifestRules, LengthsAreCharactersNotBytes) {
    vp::PackageManifest m = ValidManifest();
    m.name = Repeat("插", 64);
    m.author = Repeat("\xF0\x9F\x98\x80", 64);  // 64 emoji, 256 bytes
    EXPECT_TRUE(vp::ManifestProblems(m).empty());
    m.name = Repeat("插", 65);
    ASSERT_EQ(vp::ManifestProblems(m).size(), 1u);
    EXPECT_EQ(vp::ManifestProblems(m)[0], "name: 1 to 64 characters");
}

TEST(PluginManifestRules, TextThatIsNotUtf8IsRefused) {
    for (const char* bad : {"\xff", "\xC0\xAF", "\xE0\x80\xAF", "\xED\xA0\x80", "\xF4\x90\x80\x80",
                            "abc\xE6\x8F"}) {
        vp::PackageManifest m = ValidManifest();
        m.name = bad;
        EXPECT_EQ(vp::ManifestProblems(m).size(), 1u) << "name " << bad;
    }
}

TEST(PluginManifestRules, Utf8LengthCountsCodePoints) {
    std::size_t n = 0;
    ASSERT_TRUE(vp::Utf8Length("a\xC3\xA9\xE6\x8F\x92\xF0\x9F\x98\x80", n));
    EXPECT_EQ(n, 4u);
    ASSERT_TRUE(vp::Utf8Length("", n));
    EXPECT_EQ(n, 0u);
    EXPECT_FALSE(vp::Utf8Length("\xF0\x9F\x98", n));
}

// A value in a sentence cannot break the report it lands in.
TEST(PluginManifestRules, ControlCharactersInAValueAreEscaped) {
    vp::PackageManifest m = ValidManifest();
    m.id = "com.example\n.x";
    const auto p = vp::ManifestProblems(m);
    ASSERT_EQ(p.size(), 1u);
    EXPECT_EQ(p[0].find('\n'), std::string::npos) << p[0];
    EXPECT_NE(p[0].find("\\x0a"), std::string::npos) << p[0];
}

TEST(PluginSchemas, VisioAndFoxgloveTypesResolveAndOthersNeedTheirDescriptors) {
    EXPECT_FALSE(vp::SchemaFor("foxglove.Log", "").empty());
    EXPECT_FALSE(vp::SchemaFor("visio_schema.v1.sensor.ButtonEvent", "").empty());
    EXPECT_TRUE(vp::SchemaFor("com.example.Motion", "").empty());
}

// What a channel announces: a set that does not decode defines nothing, not
// the types before the first bad byte.
TEST(PluginSchemas, DescriptorsThatDoNotDecodeDefineNoType) {
    const auto v = visio_golden::Load(kCorpus);
    const std::string& bytes = v.at("own_schema.package");
    vp::MemorySource source(bytes.data(), bytes.size());
    vp::Package pkg;
    std::string error;
    ASSERT_TRUE(vp::WalkPackage(source, pkg, error)) << error;
    const std::string tick = "com.example.golden.Tick";
    EXPECT_EQ(vp::DescriptorTypes(pkg.descriptors), std::vector<std::string>{tick});
    EXPECT_EQ(vp::SchemaFor(tick, pkg.descriptors), pkg.descriptors);
    // A cut varint, a field longer than the set, tag 0, and a file that is
    // itself malformed.
    for (const std::string garbage : {std::string("\xff"), std::string("\x0a\x05" "ab"),
                                      std::string("\x00", 1), std::string("\x0a\x01\xff")}) {
        const std::string garbled = pkg.descriptors + garbage;
        EXPECT_TRUE(vp::DescriptorTypes(garbled).empty());
        EXPECT_TRUE(vp::SchemaFor(tick, garbled).empty());
    }
}

TEST(PluginSounds, NamesAreSegmentsOfAtMost32) {
    EXPECT_TRUE(vp::IsSoundName("ready_2"));
    EXPECT_TRUE(vp::IsSoundName(std::string(32, 'a')));
    EXPECT_FALSE(vp::IsSoundName(std::string(33, 'a')));
    EXPECT_FALSE(vp::IsSoundName("../x"));
    EXPECT_FALSE(vp::IsSoundName(""));
}

TEST(PluginPackageWalk, TheModuleIsLocatedNotRead) {
    const auto v = visio_golden::Load(kCorpus);
    const std::string& bytes = v.at("minimal.package");
    // A source that refuses to read the module's bytes.
    class NoModule : public vp::PackageSource {
     public:
        explicit NoModule(const std::string& b) : b_(b) {}
        std::uint64_t Size() const override { return b_.size(); }
        bool Read(std::uint64_t offset, void* buf, std::size_t n) override {
            reads_module |= offset + n > b_.size() - 8;
            return vp::MemorySource(b_.data(), b_.size()).Read(offset, buf, n);
        }
        bool reads_module = false;

     private:
        const std::string& b_;
    } source(bytes);
    vp::Package pkg;
    std::string error;
    ASSERT_TRUE(vp::WalkPackage(source, pkg, error)) << error;
    EXPECT_FALSE(source.reads_module);
    EXPECT_EQ(bytes.substr(pkg.module_offset, pkg.module_size), std::string("\0asm\x01\0\0\0", 8));
}
