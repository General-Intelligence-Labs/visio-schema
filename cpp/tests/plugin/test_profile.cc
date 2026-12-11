// The limit profiles (visio_schema/plugin/profile.hpp): the shipped files
// themselves (the one source of the numbers) must parse, and drift must not.
#include "visio_schema/plugin/profile.hpp"

#include <gtest/gtest.h>
#include <unistd.h>

#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <regex>
#include <sstream>

#ifndef PLUGIN_PROFILE_DIR
#error "PLUGIN_PROFILE_DIR must be defined by the build (python/visio_schema/plugin/sdk/limits)"
#endif

namespace vp = visio_schema::plugin;

namespace {

std::string HeadProfileText() {
    std::ifstream in(std::string(PLUGIN_PROFILE_DIR) + "/rv1126b-head.toml");
    std::stringstream ss;
    ss << in.rdbuf();
    return ss.str();
}

}  // namespace

TEST(PluginProfiles, EveryShippedProfileParses) {
    int seen = 0;
    for (const auto& e : std::filesystem::directory_iterator(PLUGIN_PROFILE_DIR)) {
        if (e.path().extension() != ".toml") continue;
        vp::Profile p;
        std::string error;
        EXPECT_TRUE(vp::LoadProfile(PLUGIN_PROFILE_DIR, e.path().stem().string(), p, error))
            << e.path() << ": " << error;
        EXPECT_GT(p.limits.max_memory_kb, 0u) << e.path();
        EXPECT_GT(p.limits.cpu_window_ms, 0u) << e.path();
        EXPECT_FALSE(p.limits.abi_versions.empty()) << e.path();
        EXPECT_GT(p.instructions_per_ms, 0u) << e.path();
        ++seen;
    }
    EXPECT_GE(seen, 2);
}

TEST(PluginProfiles, TheHeadProfileCarriesItsNumbers) {
    vp::Profile p;
    std::string error;
    ASSERT_TRUE(vp::LoadProfile(PLUGIN_PROFILE_DIR, "rv1126b-head", p, error)) << error;
    EXPECT_EQ(p.name, "rv1126b-head");
    EXPECT_EQ(p.description, "RV1126B head");
    EXPECT_EQ(p.limits.max_memory_kb, 16384u);
    EXPECT_EQ(p.limits.cpu_budget_percent, 75u);
    EXPECT_EQ(p.runtime.stack_kb, 128u);
    EXPECT_EQ(p.runtime.queue_bytes, 1048576u);
    EXPECT_EQ(p.runtime.publish_messages_per_second, 1000u);
    EXPECT_EQ(p.runtime.publish_bytes_per_second, 1048576u);
    EXPECT_EQ(p.runtime.commands_per_second, 50u);
    EXPECT_EQ(p.instructions_per_ms, 250000u);
}

// What a plugin's traffic may cost the one core: a take lost its part to
// 80 MB/s of plugin messages and a frame to 190 commands a second. The core's
// Limits come straight from the profile, so none of it runs at the core's
// defaults (the head's ten times larger allowance).
TEST(PluginProfiles, TheEgoBoundsWhatAPluginSends) {
    vp::Profile p;
    std::string error;
    ASSERT_TRUE(vp::LoadProfile(PLUGIN_PROFILE_DIR, "rv1106-ego", p, error)) << error;
    EXPECT_EQ(p.runtime.publish_messages_per_second, 100u);
    EXPECT_EQ(p.runtime.publish_bytes_per_second, 65536u);
    EXPECT_EQ(p.runtime.commands_per_second, 10u);
    EXPECT_EQ(p.runtime.log_lines_per_second, 20u);
}

// Two [limits] the core applies itself reach its Limits too.
TEST(PluginProfiles, TheCoreGetsTheLimitsItApplies) {
    vp::Profile p;
    std::string error;
    ASSERT_TRUE(vp::LoadProfile(PLUGIN_PROFILE_DIR, "rv1106-ego", p, error)) << error;
    EXPECT_EQ(p.runtime.max_http_in_flight, p.limits.max_http_in_flight);
    EXPECT_EQ(p.runtime.max_output_topics, p.limits.max_output_topics);
}

TEST(PluginProfiles, AnUnknownKeyIsDrift) {
    vp::Profile p;
    std::string error;
    EXPECT_FALSE(vp::ParseProfile("name = \"x\"\n[limits]\nmax_memory_kb = 1\nmax_gpu = 2\n", p,
                                  error));
    EXPECT_NE(error.find("max_gpu"), std::string::npos) << error;
}

// The SDK holds a plugin to every limit, so a profile that leaves one out is
// refused by name rather than run on a default.
TEST(PluginProfiles, AMissingKeyIsNamed) {
    const std::string full = HeadProfileText();
    ASSERT_NE(full.find("max_timers"), std::string::npos);
    vp::Profile p;
    std::string error;
    ASSERT_TRUE(vp::ParseProfile(full, p, error)) << error;
    const std::string less = std::regex_replace(full, std::regex("max_timers = [0-9]+\n"), "");
    EXPECT_FALSE(vp::ParseProfile(less, p, error));
    EXPECT_NE(error.find("runtime.max_timers"), std::string::npos) << error;
}

TEST(PluginProfiles, AKeyTwiceIsRefused) {
    const std::string full = HeadProfileText();
    vp::Profile p;
    std::string error;
    const std::string twice =
        std::regex_replace(full, std::regex("max_timers = ([0-9]+)\n"), "max_timers = $1\nmax_timers = 1\n");
    EXPECT_FALSE(vp::ParseProfile(twice, p, error));
    EXPECT_NE(error.find("max_timers"), std::string::npos) << error;
}

TEST(PluginProfiles, AMalformedValueIsRefused) {
    vp::Profile p;
    std::string error;
    EXPECT_FALSE(vp::ParseProfile("name = \"x\"\n[limits]\nmax_memory_kb = lots\n", p, error));
    EXPECT_FALSE(vp::ParseProfile("name = \"x\"\n[limits]\nmax_memory_kb = 4294967296\n", p, error));
    vp::Profile ok;
    const std::string full = HeadProfileText();
    ASSERT_TRUE(vp::ParseProfile(
        std::regex_replace(full, std::regex("max_timers = [0-9]+"), "max_timers = 1_000"), ok,
        error))
        << error;
    EXPECT_EQ(ok.runtime.max_timers, 1000u);
}

TEST(PluginProfiles, ANameThatIsNotTheFilesIsRefused) {
    char dir[] = "/tmp/visio_profile_XXXXXX";
    ASSERT_NE(::mkdtemp(dir), nullptr);
    std::ofstream(std::string(dir) + "/a.toml")
        << std::regex_replace(HeadProfileText(), std::regex("name = \"rv1126b-head\""),
                              "name = \"b\"");
    vp::Profile p;
    std::string error;
    EXPECT_FALSE(vp::LoadProfile(dir, "a", p, error));
    EXPECT_NE(error.find("names profile b"), std::string::npos) << error;
    EXPECT_FALSE(vp::LoadProfile(dir, "missing", p, error));
    std::filesystem::remove_all(dir);
}
