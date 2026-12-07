// The plugin's file descriptors: confinement, the /data quota, read-only
// /config, and /recordings through the backend.
#include <fcntl.h>
#include <gtest/gtest.h>
#include <sys/stat.h>
#include <unistd.h>

#include <cstdlib>
#include <fstream>
#include <map>
#include <set>
#include <string>

#include "plugin/files.hpp"

namespace vp = visio_schema::plugin;
namespace wasi = visio_schema::plugin::wasi;

namespace {

constexpr std::uint32_t kData = 3, kConfig = 4, kRecordings = 5;
constexpr std::uint64_t kRead = wasi::kRightFdRead;
constexpr std::uint64_t kWrite = wasi::kRightFdWrite;

// /recordings from a host directory, as the SDK's runner serves it.
class FakeBackend : public vp::Backend {
 public:
    std::string root;
    std::set<int> open_fds;
    std::vector<int> closed;
    std::vector<std::string> removed;

    std::string DeviceRoot() override { return "/head"; }
    std::int32_t Announce(const std::string&, const std::string&) override { return 0; }
    std::int32_t Publish(std::int32_t, const std::uint8_t*, std::size_t, std::int64_t) override {
        return 0;
    }
    std::int32_t Command(std::uint32_t, const std::uint8_t*, std::size_t) override { return 0; }
    std::int32_t Http(std::uint32_t, const vp::HttpRequest&, const std::string&) override {
        return 0;
    }
    void HttpCancel(std::uint32_t) override {}
    std::int32_t Digest(std::uint32_t, const vp::DigestRequest&) override { return 0; }
    std::int32_t PlaySound(const std::string&) override { return 0; }
    void Log(std::int32_t, const std::string&) override {}
    std::int64_t MonotonicNs() override { return 0; }
    std::int64_t RealtimeNs() override { return 0; }
    int ListRecordings(const std::string& dir, std::vector<vp::RecordingEntry>& out) override {
        const std::string p = root + "/" + dir;
        for (const char* name : {"s1", "s2", "s1/a.mcap", "s1/session.json"}) {
            const std::string full = root + "/" + name;
            const std::string parent = full.substr(0, full.rfind('/'));
            if (parent != (dir.empty() ? root : p)) continue;
            struct stat st;
            if (::stat(full.c_str(), &st) != 0) continue;
            out.push_back({full.substr(full.rfind('/') + 1), S_ISDIR(st.st_mode),
                           static_cast<std::uint64_t>(st.st_size), 0});
        }
        return 0;
    }
    int StatRecording(const std::string& path, vp::RecordingEntry& out) override {
        struct stat st;
        if (::stat((root + "/" + path).c_str(), &st) != 0) return errno;
        out.is_dir = S_ISDIR(st.st_mode);
        out.size = static_cast<std::uint64_t>(st.st_size);
        return 0;
    }
    int OpenRecording(const std::string& path, int& host_fd) override {
        host_fd = ::open((root + "/" + path).c_str(), O_RDONLY | O_CLOEXEC);
        if (host_fd < 0) return errno;
        open_fds.insert(host_fd);
        return 0;
    }
    void CloseRecording(int host_fd) override {
        closed.push_back(host_fd);
        open_fds.erase(host_fd);
        ::close(host_fd);
    }
    int RemoveSession(const std::string& session) override {
        removed.push_back(session);
        return 0;
    }
};

std::string TempDir() {
    char tmpl[] = "/tmp/vph_files_XXXXXX";
    return ::mkdtemp(tmpl);
}

void WriteFile(const std::string& path, const std::string& content) {
    std::ofstream(path, std::ios::binary) << content;
}

class PluginFiles : public ::testing::Test {
 protected:
    void SetUp() override {
        base = TempDir();
        data = base + "/data";
        config = base + "/config";
        backend.root = base + "/recordings";
        ::mkdir(data.c_str(), 0755);
        ::mkdir(config.c_str(), 0755);
        ::mkdir(backend.root.c_str(), 0755);
        ::mkdir((backend.root + "/s1").c_str(), 0755);
        ::mkdir((backend.root + "/s2").c_str(), 0755);
        WriteFile(backend.root + "/s1/a.mcap", "MCAP-bytes");
        WriteFile(backend.root + "/s1/session.json", "{}");
        WriteFile(config + "/threshold", "0.5");
        WriteFile(data + "/existing", std::string(100, 'x'));
    }
    void TearDown() override { std::system(("rm -rf " + base).c_str()); }

    std::unique_ptr<vp::Files> Make(std::uint64_t quota, std::uint32_t max_open = 32) {
        auto f = std::make_unique<vp::Files>(backend, vp::Directories{data, config}, quota,
                                             max_open);
        std::string error;
        EXPECT_TRUE(f->Init(error)) << error;
        return f;
    }

    std::uint16_t Write(vp::Files& f, std::uint32_t fd, const std::string& s, std::size_t& done) {
        std::string copy = s;
        std::vector<vp::IoVec> iov{{reinterpret_cast<std::uint8_t*>(&copy[0]), copy.size()}};
        return f.Write(fd, iov, nullptr, done);
    }
    std::string Read(vp::Files& f, std::uint32_t fd, std::uint16_t* err = nullptr) {
        std::string buf(64, '\0');
        std::vector<vp::IoVec> iov{{reinterpret_cast<std::uint8_t*>(&buf[0]), buf.size()}};
        std::size_t done = 0;
        const std::uint16_t e = f.Read(fd, iov, nullptr, done);
        if (err != nullptr) *err = e;
        return buf.substr(0, done);
    }

    std::string base, data, config;
    FakeBackend backend;
};

}  // namespace

TEST_F(PluginFiles, PreopensAreNamed) {
    auto f = Make(1 << 20);
    std::string name;
    EXPECT_EQ(f->PrestatDirName(kData, name), wasi::kSuccess);
    EXPECT_EQ(name, "/data");
    EXPECT_EQ(f->PrestatDirName(kConfig, name), wasi::kSuccess);
    EXPECT_EQ(name, "/config");
    EXPECT_EQ(f->PrestatDirName(kRecordings, name), wasi::kSuccess);
    EXPECT_EQ(name, "/recordings");
    // libc scans upward until EBADF.
    EXPECT_EQ(f->PrestatDirName(6, name), wasi::kBadf);
}

TEST_F(PluginFiles, PathsStayInsideTheirPreopen) {
    auto f = Make(1 << 20);
    std::uint32_t fd = 0;
    EXPECT_EQ(f->PathOpen(kData, "../config/threshold", 0, kRead, 0, fd), wasi::kNotcapable);
    EXPECT_EQ(f->PathOpen(kData, "/etc/passwd", 0, kRead, 0, fd), wasi::kNotcapable);
    EXPECT_EQ(f->PathOpen(kData, "a/../../x", 0, kRead, 0, fd), wasi::kNotcapable);
    // '..' inside the tree is fine.
    ASSERT_EQ(f->Mkdir(kData, "sub"), wasi::kSuccess);
    EXPECT_EQ(f->PathOpen(kData, "sub/../existing", 0, kRead, 0, fd), wasi::kSuccess);

    // A symlink is never followed, as a leaf or on the way.
    ASSERT_EQ(::symlink("/etc", (data + "/out").c_str()), 0);
    ASSERT_EQ(::symlink("/etc/hostname", (data + "/leaf").c_str()), 0);
    EXPECT_NE(f->PathOpen(kData, "out/hostname", 0, kRead, 0, fd), wasi::kSuccess);
    EXPECT_EQ(f->PathOpen(kData, "leaf", 0, kRead, 0, fd), wasi::kLoop);
}

// Each file and directory costs kEntry on top of a file's bytes.
constexpr std::uint64_t kEntry = 4096;

TEST_F(PluginFiles, DataQuotaCapsGrowthAndCountsWhatIsThere) {
    auto f = Make(10000);
    EXPECT_EQ(f->storage_used(), kEntry + 100);  // measured at start: "existing"
    std::uint32_t fd = 0;
    ASSERT_EQ(f->PathOpen(kData, "log", wasi::kOCreat, kRead | kWrite, 0, fd), wasi::kSuccess);
    EXPECT_EQ(f->storage_used(), 2 * kEntry + 100);
    std::size_t done = 0;
    EXPECT_EQ(Write(*f, fd, std::string(2000, 'a'), done), wasi::kSuccess);
    EXPECT_EQ(done, 10000 - 2 * kEntry - 100);  // a short write up to the quota ...
    EXPECT_EQ(Write(*f, fd, "more", done), wasi::kNospc);  // ... then ENOSPC
    EXPECT_EQ(f->storage_used(), 10000u);
    EXPECT_EQ(f->SetSize(fd, 2000), wasi::kNospc);

    // Rewriting in place costs nothing; shrinking and unlinking give it back.
    std::uint64_t pos = 0;
    ASSERT_EQ(f->Seek(fd, 0, wasi::kWhenceSet, pos), wasi::kSuccess);
    EXPECT_EQ(Write(*f, fd, "rewrite", done), wasi::kSuccess);
    EXPECT_EQ(done, 7u);
    EXPECT_EQ(f->SetSize(fd, 24), wasi::kSuccess);
    EXPECT_EQ(f->storage_used(), 2 * kEntry + 124);
    EXPECT_EQ(f->Close(fd), wasi::kSuccess);
    EXPECT_EQ(f->Unlink(kData, "existing"), wasi::kSuccess);
    EXPECT_EQ(f->storage_used(), kEntry + 24);

    // O_TRUNC counts too.
    ASSERT_EQ(f->PathOpen(kData, "log", wasi::kOTrunc, kWrite, 0, fd), wasi::kSuccess);
    EXPECT_EQ(f->storage_used(), kEntry);
}

TEST_F(PluginFiles, EmptyFilesAndDirectoriesAreNotFree) {
    auto f = Make(3 * kEntry + 100);  // "existing", then room for two entries
    std::uint32_t fd = 0;
    ASSERT_EQ(f->Mkdir(kData, "d1"), wasi::kSuccess);
    ASSERT_EQ(f->PathOpen(kData, "d1/empty", wasi::kOCreat, kWrite, 0, fd), wasi::kSuccess);
    EXPECT_EQ(f->storage_used(), 3 * kEntry + 100);
    EXPECT_EQ(f->Mkdir(kData, "d2"), wasi::kNospc);
    EXPECT_EQ(f->PathOpen(kData, "more", wasi::kOCreat, kWrite, 0, fd), wasi::kNospc);
    // Opening what is already there needs no room.
    EXPECT_EQ(f->PathOpen(kData, "d1/empty", wasi::kOCreat, kWrite, 0, fd), wasi::kSuccess);

    // Removing gives the entry back; a rename over a file frees the replaced one.
    EXPECT_EQ(f->Unlink(kData, "d1/empty"), wasi::kSuccess);
    EXPECT_EQ(f->Rmdir(kData, "d1"), wasi::kSuccess);
    EXPECT_EQ(f->storage_used(), kEntry + 100);
    ASSERT_EQ(f->PathOpen(kData, "new", wasi::kOCreat, kWrite, 0, fd), wasi::kSuccess);
    EXPECT_EQ(f->Rename(kData, "new", kData, "existing"), wasi::kSuccess);
    EXPECT_EQ(f->storage_used(), kEntry);
    EXPECT_EQ(f->Rename(kData, "existing", kData, "existing"), wasi::kSuccess);
    EXPECT_EQ(f->storage_used(), kEntry);
}

// A deep tree is counted in full: the measurement holds only a few
// directories open at once, so depth cannot run the runtime out of open files
// and leave a subtree uncounted at the next start.
TEST_F(PluginFiles, ADeepTreeIsMeasuredInFull) {
    std::string dir = data;
    for (int i = 0; i < 64; ++i) {
        dir += "/d";
        ASSERT_EQ(::mkdir(dir.c_str(), 0755), 0);
    }
    WriteFile(dir + "/deep", std::string(10, 'z'));
    auto f = Make(1 << 20);
    EXPECT_EQ(f->storage_used(), kEntry + 100 + 64 * kEntry + kEntry + 10);
}

TEST_F(PluginFiles, AnUnreadableDataTreeRefusesToStart) {
    if (::geteuid() == 0) GTEST_SKIP() << "root reads a 0000 directory";
    const std::string locked = data + "/locked";
    ASSERT_EQ(::mkdir(locked.c_str(), 0755), 0);
    WriteFile(locked + "/hidden", std::string(5000, 'h'));
    ASSERT_EQ(::chmod(locked.c_str(), 0), 0);
    vp::Files f(backend, vp::Directories{data, config}, 1 << 20, 32);
    std::string error;
    EXPECT_FALSE(f.Init(error));
    EXPECT_NE(error.find("cannot measure /data"), std::string::npos) << error;
    ::chmod(locked.c_str(), 0755);
}

TEST_F(PluginFiles, ConfigIsReadOnly) {
    auto f = Make(1 << 20);
    std::uint32_t fd = 0;
    EXPECT_EQ(f->PathOpen(kConfig, "threshold", 0, kRead | kWrite, 0, fd), wasi::kRofs);
    EXPECT_EQ(f->PathOpen(kConfig, "new", wasi::kOCreat, kRead, 0, fd), wasi::kRofs);
    EXPECT_EQ(f->Mkdir(kConfig, "d"), wasi::kRofs);
    EXPECT_EQ(f->Unlink(kConfig, "threshold"), wasi::kRofs);
    EXPECT_EQ(f->Rename(kData, "existing", kConfig, "x"), wasi::kRofs);
    ASSERT_EQ(f->PathOpen(kConfig, "threshold", 0, kRead, 0, fd), wasi::kSuccess);
    EXPECT_EQ(Read(*f, fd), "0.5");
    std::size_t done = 0;
    EXPECT_EQ(Write(*f, fd, "1", done), wasi::kBadf);
}

TEST_F(PluginFiles, RecordingsListOpenAndDelete) {
    auto f = Make(1 << 20);
    const std::vector<wasi::Dirent>* list = nullptr;
    ASSERT_EQ(f->ReadDir(kRecordings, 0, list), wasi::kSuccess);
    ASSERT_EQ(list->size(), 4u);
    EXPECT_EQ((*list)[0].name, ".");
    EXPECT_EQ((*list)[2].name, "s1");
    EXPECT_EQ((*list)[2].type, wasi::kFiletypeDirectory);
    EXPECT_NE((*list)[2].ino, 0u);  // or wasi-libc stats every entry

    std::uint32_t dir = 0, fd = 0;
    ASSERT_EQ(f->PathOpen(kRecordings, "s1", wasi::kODirectory, kRead, 0, dir), wasi::kSuccess);
    ASSERT_EQ(f->ReadDir(dir, 0, list), wasi::kSuccess);
    EXPECT_EQ(list->size(), 4u);  // ., .., a.mcap, session.json
    ASSERT_EQ(f->PathOpen(dir, "a.mcap", 0, kRead, 0, fd), wasi::kSuccess);
    EXPECT_EQ(Read(*f, fd), "MCAP-bytes");
    wasi::Filestat st;
    ASSERT_EQ(f->PathFilestat(kRecordings, "s1/a.mcap", false, st), wasi::kSuccess);
    EXPECT_EQ(st.size, 10u);

    // Nothing writes the card, but rmdir of a session deletes it.
    std::uint32_t ignored = 0;
    EXPECT_EQ(f->PathOpen(kRecordings, "s1/a.mcap", 0, kWrite, 0, ignored), wasi::kRofs);
    EXPECT_EQ(f->PathOpen(kRecordings, "s1/new", wasi::kOCreat, kRead, 0, ignored), wasi::kRofs);
    EXPECT_EQ(f->Unlink(kRecordings, "s1/a.mcap"), wasi::kRofs);
    EXPECT_EQ(f->Mkdir(kRecordings, "s3"), wasi::kRofs);
    EXPECT_EQ(f->Rmdir(kRecordings, "s1/a.mcap"), wasi::kRofs);
    EXPECT_EQ(f->Rmdir(kRecordings, "."), wasi::kBusy);
    EXPECT_EQ(f->Rmdir(kRecordings, "s2"), wasi::kSuccess);
    EXPECT_EQ(backend.removed, std::vector<std::string>{"s2"});
    EXPECT_EQ(f->PathOpen(kRecordings, "nope", 0, kRead, 0, ignored), wasi::kNoent);

    // Close ends the pull.
    EXPECT_EQ(f->Close(fd), wasi::kSuccess);
    EXPECT_TRUE(backend.open_fds.empty());
}

TEST_F(PluginFiles, RevokedRecordingReadsBusyAndClosesOnce) {
    auto f = Make(1 << 20);
    std::uint32_t fd = 0;
    ASSERT_EQ(f->PathOpen(kRecordings, "s1/a.mcap", 0, kRead, 0, fd), wasi::kSuccess);
    ASSERT_EQ(backend.open_fds.size(), 1u);
    const int host_fd = *backend.open_fds.begin();
    f->Revoke(host_fd);
    EXPECT_EQ(backend.closed, std::vector<int>{host_fd});  // the lease ends now
    std::uint16_t err = 0;
    Read(*f, fd, &err);
    EXPECT_EQ(err, wasi::kBusy);
    vp::FilePin pin;
    std::uint64_t size = 0;
    EXPECT_EQ(f->Pin(fd, pin, size), wasi::kBusy);
    EXPECT_EQ(f->Close(fd), wasi::kSuccess);
    EXPECT_EQ(backend.closed.size(), 1u);  // not twice
}

TEST_F(PluginFiles, APinKeepsAFileOpenPastClose) {
    auto f = Make(1 << 20);
    std::uint32_t fd = 0;
    ASSERT_EQ(f->PathOpen(kRecordings, "s1/a.mcap", 0, kRead, 0, fd), wasi::kSuccess);
    vp::FilePin pin;
    std::uint64_t size = 0;
    ASSERT_EQ(f->Pin(fd, pin, size), wasi::kSuccess);
    EXPECT_EQ(size, 10u);
    EXPECT_EQ(f->Close(fd), wasi::kSuccess);
    EXPECT_TRUE(backend.closed.empty());  // a request still streams it
    pin.reset();
    EXPECT_EQ(backend.closed.size(), 1u);
}

TEST_F(PluginFiles, OpenFilesAreBounded) {
    auto f = Make(1 << 20, 2);
    std::uint32_t a = 0, b = 0, c = 0;
    EXPECT_EQ(f->PathOpen(kConfig, "threshold", 0, kRead, 0, a), wasi::kSuccess);
    EXPECT_EQ(f->PathOpen(kConfig, "threshold", 0, kRead, 0, b), wasi::kSuccess);
    EXPECT_EQ(f->PathOpen(kConfig, "threshold", 0, kRead, 0, c), wasi::kMfile);
    EXPECT_EQ(f->PathOpen(kRecordings, "s1/a.mcap", 0, kRead, 0, c), wasi::kMfile);
    EXPECT_TRUE(backend.open_fds.empty());  // refused before the backend opened it
    EXPECT_EQ(f->Close(a), wasi::kSuccess);
    EXPECT_EQ(f->PathOpen(kConfig, "threshold", 0, kRead, 0, c), wasi::kSuccess);
    EXPECT_EQ(c, a);  // the lowest free number
}
