// files.hpp - the plugin's file descriptors: stdio, the three preopens and what
// it opens below them (docs/plugin/environment.md).
//
//   /data        a host directory, read-write, with the manifest's quota
//   /config      a host directory, read-only
//   /recordings  the backend's: listings, a pull per open, rmdir = delete a
//                session; read-only otherwise
//
// Every method answers a WASI errno (0 = success). Paths are confined
// lexically ('..' never leaves the preopen) and walked one component at a time
// with O_NOFOLLOW, so a symlink cannot lead out either.
#ifndef VISIO_SCHEMA_PLUGIN_FILES_HPP
#define VISIO_SCHEMA_PLUGIN_FILES_HPP

#include <cstddef>
#include <cstdint>
#include <map>
#include <memory>
#include <string>
#include <vector>

#include "visio_schema/plugin/host.hpp"

namespace visio_schema {
namespace plugin {

// WASI preview1 constants (wasi_snapshot_preview1; WAMR's platform_wasi_types.h).
namespace wasi {
enum : std::uint16_t {
    kSuccess = 0, kAcces = 2, kAgain = 6, kBadf = 8, kBusy = 10, kExist = 20, kFault = 21, kFbig = 22,
    kInval = 28, kIo = 29, kIsdir = 31, kLoop = 32, kMfile = 33, kNametoolong = 37,
    kNodev = 43, kNoent = 44, kNomem = 48, kNospc = 51, kNosys = 52, kNotdir = 54,
    kNotempty = 55, kNotsup = 58, kOverflow = 61, kPerm = 63, kRofs = 69, kSpipe = 70,
    kXdev = 75, kNotcapable = 76,
};
enum : std::uint8_t {
    kFiletypeUnknown = 0, kFiletypeBlockDevice = 1, kFiletypeCharDevice = 2,
    kFiletypeDirectory = 3, kFiletypeRegular = 4, kFiletypeSocketStream = 6, kFiletypeSymlink = 7,
};
enum : std::uint16_t { kOCreat = 1, kODirectory = 2, kOExcl = 4, kOTrunc = 8 };
enum : std::uint16_t { kFdflagAppend = 1 };
constexpr std::uint64_t kRightFdRead = 1ull << 1;
constexpr std::uint64_t kRightFdSeek = 1ull << 2;
constexpr std::uint64_t kRightFdTell = 1ull << 5;
constexpr std::uint64_t kRightFdWrite = 1ull << 6;
constexpr std::uint64_t kAllRights = (1ull << 30) - 1;  // preview1 defines 30
enum : std::uint8_t { kWhenceSet = 0, kWhenceCur = 1, kWhenceEnd = 2 };

struct Filestat {
    std::uint64_t dev = 0, ino = 0;
    std::uint8_t filetype = kFiletypeUnknown;
    std::uint64_t nlink = 1, size = 0, atim = 0, mtim = 0, ctim = 0;
};
struct Dirent {
    std::string name;
    std::uint64_t ino = 0;
    std::uint8_t type = kFiletypeUnknown;
};

// errno -> WASI errno.
std::uint16_t FromErrno(int e);
}  // namespace wasi

struct IoVec {
    std::uint8_t* data;
    std::size_t len;
};

// A host file or directory the plugin opened. Shared by the fd table and by
// any request reading it, so a file stays open until both are done with it.
struct OpenFile {
    enum class Area { kData, kConfig, kRecordings };
    Area area;
    int fd = -1;           // -1 once revoked
    bool revoked = false;  // the storage lease behind a recording ended
};
using FilePin = std::shared_ptr<OpenFile>;

class Files {
 public:
    static constexpr std::uint32_t kStdout = 1;
    static constexpr std::uint32_t kStderr = 2;

    Files(Backend& backend, Directories dirs, std::uint64_t quota_bytes, std::uint32_t max_open);
    // Opens the preopens and measures /data. False with `error`.
    bool Init(std::string& error);

    std::uint16_t PrestatDirName(std::uint32_t fd, std::string& name) const;
    // `rights` is what the fd allows; what it hands on to files opened below
    // it is always wasi::kAllRights (wasi-libc grants a new file `requested &
    // inheriting`), and the open itself decides.
    std::uint16_t Fdstat(std::uint32_t fd, std::uint8_t& filetype, std::uint16_t& flags,
                         std::uint64_t& rights) const;
    std::uint16_t SetFdflags(std::uint32_t fd, std::uint16_t flags);
    std::uint16_t Filestat(std::uint32_t fd, wasi::Filestat& st) const;
    std::uint16_t PathFilestat(std::uint32_t dirfd, const std::string& path, bool follow,
                               wasi::Filestat& st);
    std::uint16_t PathOpen(std::uint32_t dirfd, const std::string& path, std::uint16_t oflags,
                           std::uint64_t rights, std::uint16_t fdflags, std::uint32_t& fd_out);
    std::uint16_t Close(std::uint32_t fd);
    // Position-based when `offset` is non-null.
    std::uint16_t Read(std::uint32_t fd, const std::vector<IoVec>& iov, const std::uint64_t* offset,
                       std::size_t& done);
    std::uint16_t Write(std::uint32_t fd, const std::vector<IoVec>& iov,
                        const std::uint64_t* offset, std::size_t& done);
    std::uint16_t Seek(std::uint32_t fd, std::int64_t offset, std::uint8_t whence,
                       std::uint64_t& out);
    std::uint16_t Sync(std::uint32_t fd);
    std::uint16_t SetSize(std::uint32_t fd, std::uint64_t size);
    std::uint16_t Allocate(std::uint32_t fd, std::uint64_t offset, std::uint64_t len);
    // The directory's entries: '.' and '..', then the rest by name. Listed
    // afresh at cookie 0 and kept for the following calls.
    std::uint16_t ReadDir(std::uint32_t fd, std::uint64_t cookie,
                          const std::vector<wasi::Dirent>*& out);
    std::uint16_t Mkdir(std::uint32_t dirfd, const std::string& path);
    std::uint16_t Rmdir(std::uint32_t dirfd, const std::string& path);
    std::uint16_t Unlink(std::uint32_t dirfd, const std::string& path);
    std::uint16_t Rename(std::uint32_t old_dirfd, const std::string& old_path,
                         std::uint32_t new_dirfd, const std::string& new_path);

    // A readable regular file for an HTTP body or a digest: a pin that keeps
    // it open, and its size.
    std::uint16_t Pin(std::uint32_t fd, FilePin& pin, std::uint64_t& size) const;
    // The lease behind a recording file ended: its reads fail with EBUSY.
    void Revoke(int host_fd);

    std::uint64_t storage_used() const { return used_; }

 private:
    enum class Kind { kStdio, kDir, kFile, kRecDir, kRecFile };
    struct Entry {
        Kind kind;
        FilePin file;          // host areas and recording files
        std::string rec_path;  // recordings: "", "<session>" or "<session>/<file>"
        std::string preopen;   // the preopen's name, for the three preopens
        bool readable = true;
        bool writable = false;
        std::vector<wasi::Dirent> listing;  // ReadDir's, from cookie 0
    };

    const Entry* Get(std::uint32_t fd) const;
    Entry* Get(std::uint32_t fd);
    std::uint16_t Insert(Entry e, std::uint32_t& fd_out);
    FilePin Adopt(OpenFile::Area area, int fd);
    // The directory entry `dirfd` and `path` below it, as a host directory fd
    // the caller closes (`parent`) and the last component (`leaf`, "." when
    // the path names the directory itself) — or, under /recordings,
    // `rec_path`. `area` says which.
    struct Target {
        OpenFile::Area area;
        int parent = -1;
        std::string leaf;
        std::string rec_path;
        ~Target();
    };
    std::uint16_t Resolve(std::uint32_t dirfd, const std::string& path, Target& t) const;
    // Bytes /data may still grow by.
    std::uint64_t Headroom() const { return used_ < quota_ ? quota_ - used_ : 0; }
    void Account(std::uint64_t before, std::uint64_t after);

    Backend& backend_;
    Directories dirs_;
    std::uint64_t quota_;
    std::uint32_t max_open_;
    std::uint64_t used_ = 0;
    std::map<std::uint32_t, Entry> fds_;
    // Every recording file still open, by the table or by a request's pin.
    std::vector<std::weak_ptr<OpenFile>> recordings_;
};

}  // namespace plugin
}  // namespace visio_schema

#endif  // VISIO_SCHEMA_PLUGIN_FILES_HPP
