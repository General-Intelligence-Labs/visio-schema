// files.cc - see files.hpp.
#include "plugin/files.hpp"

#include <dirent.h>
#include <fcntl.h>
#include <ftw.h>
#include <sys/stat.h>
#include <sys/uio.h>
#include <unistd.h>

#include <algorithm>
#include <cerrno>
#include <climits>
#include <cstring>
#include <utility>

namespace visio_schema {
namespace plugin {

namespace wasi {
std::uint16_t FromErrno(int e) {
    switch (e) {
        case 0: return kSuccess;
        case EACCES: return kAcces;
        case EAGAIN: return kAgain;
        case EBADF: return kBadf;
        case EBUSY: return kBusy;
        case EEXIST: return kExist;
        case EFAULT: return kFault;
        case EFBIG: return kFbig;
        case EINVAL: return kInval;
        case EISDIR: return kIsdir;
        case ELOOP: return kLoop;
        case EMFILE: case ENFILE: return kMfile;
        case ENAMETOOLONG: return kNametoolong;
        case ENODEV: case ENXIO: return kNodev;
        case ENOENT: return kNoent;
        case ENOMEM: return kNomem;
        case ENOSPC: case EDQUOT: return kNospc;
        case ENOSYS: return kNosys;
        case ENOTDIR: return kNotdir;
        case ENOTEMPTY: return kNotempty;
        case ENOTSUP: return kNotsup;
        case EOVERFLOW: return kOverflow;
        case EPERM: return kPerm;
        case EROFS: return kRofs;
        case ESPIPE: return kSpipe;
        case EXDEV: return kXdev;
        default: return kIo;
    }
}
}  // namespace wasi

namespace {

constexpr std::uint32_t kPreopens = 6;  // stdio + /data, /config, /recordings

std::uint8_t FiletypeOf(mode_t mode) {
    if (S_ISDIR(mode)) return wasi::kFiletypeDirectory;
    if (S_ISREG(mode)) return wasi::kFiletypeRegular;
    if (S_ISLNK(mode)) return wasi::kFiletypeSymlink;
    if (S_ISCHR(mode)) return wasi::kFiletypeCharDevice;
    if (S_ISBLK(mode)) return wasi::kFiletypeBlockDevice;
    if (S_ISSOCK(mode)) return wasi::kFiletypeSocketStream;
    return wasi::kFiletypeUnknown;
}

std::uint64_t Ns(const struct timespec& ts) {
    return static_cast<std::uint64_t>(ts.tv_sec) * 1000000000ull +
           static_cast<std::uint64_t>(ts.tv_nsec);
}

void FromStat(const struct stat& st, wasi::Filestat& out) {
    out.dev = st.st_dev;
    out.ino = st.st_ino;
    out.filetype = FiletypeOf(st.st_mode);
    out.nlink = st.st_nlink;
    out.size = static_cast<std::uint64_t>(st.st_size);
    out.atim = Ns(st.st_atim);
    out.mtim = Ns(st.st_mtim);
    out.ctim = Ns(st.st_ctim);
}

// A /recordings entry's inode: stable per path and never 0 (wasi-libc would
// then stat every entry it lists).
std::uint64_t RecIno(const std::string& path) {
    std::uint64_t h = 1469598103934665603ull;  // FNV-1a
    for (unsigned char c : path) h = (h ^ c) * 1099511628211ull;
    return h | 1;
}

void FromRecording(const std::string& path, const RecordingEntry& e, wasi::Filestat& out) {
    out = wasi::Filestat{};
    out.ino = RecIno(path);
    out.filetype = e.is_dir ? wasi::kFiletypeDirectory : wasi::kFiletypeRegular;
    out.size = e.is_dir ? 0 : e.size;
    out.atim = out.mtim = out.ctim = static_cast<std::uint64_t>(std::max<std::int64_t>(e.mtime_ns, 0));
}

std::string JoinRec(const std::string& dir, const std::string& name) {
    return dir.empty() ? name : dir + "/" + name;
}

// What one file or directory costs the quota beyond a file's bytes: the
// flash spends at least a block on each, so empty files and directories are
// not free to make.
constexpr std::uint64_t kEntryBytes = 4096;

// A syscall's 0 / -1 as a WASI errno.
std::uint16_t Check(int rc) { return rc == 0 ? std::uint16_t{wasi::kSuccess} : wasi::FromErrno(errno); }

std::uint16_t Fstat(int fd, struct stat& st) { return Check(::fstat(fd, &st)); }

// The quota that removing `leaf` would give back: its entry and, for a file
// with no other link, its bytes.
std::uint16_t Freed(int parent, const std::string& leaf, std::uint64_t& bytes) {
    struct stat s;
    if (::fstatat(parent, leaf.c_str(), &s, AT_SYMLINK_NOFOLLOW) != 0) return wasi::FromErrno(errno);
    bytes = kEntryBytes;
    if (S_ISREG(s.st_mode) && s.st_nlink == 1) bytes += static_cast<std::uint64_t>(s.st_size);
    return wasi::kSuccess;
}

// The quota /data holds now. nftw keeps a bounded number of directories open
// however deep the tree is, so a deep tree cannot make a subtree go uncounted;
// anything it cannot read fails the measurement rather than counting as empty.
thread_local std::uint64_t measured;
int MeasureEntry(const char*, const struct stat* st, int type, struct FTW* where) {
    if (type == FTW_DNR || type == FTW_NS) return errno ? errno : EACCES;
    if (where->level == 0) return 0;  // /data itself
    measured += kEntryBytes;
    if (type == FTW_F && S_ISREG(st->st_mode)) measured += static_cast<std::uint64_t>(st->st_size);
    return 0;
}
int Measure(const std::string& dir, std::uint64_t& total) {
    measured = 0;
    errno = 0;
    const int rc = ::nftw(dir.c_str(), MeasureEntry, 8, FTW_PHYS);
    if (rc != 0) return rc > 0 ? rc : (errno ? errno : EIO);
    total = measured;
    return 0;
}

std::size_t Total(const std::vector<IoVec>& iov) {
    std::size_t n = 0;
    for (const IoVec& v : iov) n += v.len;
    return n;
}

// The first `limit` bytes of `iov`, as struct iovec.
std::vector<struct iovec> Clip(const std::vector<IoVec>& iov, std::size_t limit) {
    std::vector<struct iovec> out;
    for (const IoVec& v : iov) {
        if (limit == 0) break;
        const std::size_t n = std::min(v.len, limit);
        out.push_back({v.data, n});
        limit -= n;
    }
    return out;
}

}  // namespace

Files::Target::~Target() {
    if (parent >= 0) ::close(parent);
}

Files::Files(Backend& backend, Directories dirs, std::uint64_t quota_bytes,
             std::uint32_t max_open)
    : backend_(backend), dirs_(std::move(dirs)), quota_(quota_bytes), max_open_(max_open) {}

bool Files::Init(std::string& error) {
    for (std::uint32_t fd = 0; fd < 3; ++fd) {
        Entry e{Kind::kStdio, nullptr, "", "", fd == 0, fd != 0, {}};
        fds_.emplace(fd, std::move(e));
    }
    const std::pair<const char*, const std::string*> host[] = {{"/data", &dirs_.data},
                                                               {"/config", &dirs_.config}};
    std::uint32_t next = 3;
    for (const auto& h : host) {
        const int fd = ::open(h.second->c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC);
        if (fd < 0) {
            error = std::string("cannot open ") + h.first + ": " + std::strerror(errno);
            return false;
        }
        const OpenFile::Area area =
            next == 3 ? OpenFile::Area::kData : OpenFile::Area::kConfig;
        fds_.emplace(next++, Entry{Kind::kDir, Adopt(area, fd), "", h.first, true, false, {}});
    }
    fds_.emplace(next, Entry{Kind::kRecDir, nullptr, "", "/recordings", true, false, {}});

    if (const int err = Measure(dirs_.data, used_)) {
        error = std::string("cannot measure /data: ") + std::strerror(err);
        return false;
    }
    return true;
}

FilePin Files::Adopt(OpenFile::Area area, int fd) {
    Backend* backend = &backend_;
    FilePin pin(new OpenFile{area, fd, false}, [backend](OpenFile* f) {
        if (f->fd >= 0) {
            if (f->area == OpenFile::Area::kRecordings) {
                backend->CloseRecording(f->fd);
            } else {
                ::close(f->fd);
            }
        }
        delete f;
    });
    if (area == OpenFile::Area::kRecordings) {
        recordings_.erase(std::remove_if(recordings_.begin(), recordings_.end(),
                                         [](const std::weak_ptr<OpenFile>& w) {
                                             return w.expired();
                                         }),
                          recordings_.end());
        recordings_.push_back(pin);
    }
    return pin;
}

const Files::Entry* Files::Get(std::uint32_t fd) const {
    auto it = fds_.find(fd);
    return it == fds_.end() ? nullptr : &it->second;
}

Files::Entry* Files::Get(std::uint32_t fd) {
    auto it = fds_.find(fd);
    return it == fds_.end() ? nullptr : &it->second;
}

std::uint16_t Files::Insert(Entry e, std::uint32_t& fd_out) {
    if (fds_.size() >= kPreopens + max_open_) return wasi::kMfile;
    std::uint32_t fd = kPreopens;
    for (const auto& kv : fds_) {  // the lowest free number, as POSIX does
        if (kv.first < fd) continue;
        if (kv.first != fd) break;
        ++fd;
    }
    fds_.emplace(fd, std::move(e));
    fd_out = fd;
    return wasi::kSuccess;
}

std::uint16_t Files::Resolve(std::uint32_t dirfd, const std::string& path, Target& t) const {
    const Entry* dir = Get(dirfd);
    if (dir == nullptr) return wasi::kBadf;
    if (dir->kind != Kind::kDir && dir->kind != Kind::kRecDir) return wasi::kNotdir;
    if (path.empty()) return wasi::kNoent;
    if (path[0] == '/') return wasi::kNotcapable;
    if (path.find('\0') != std::string::npos) return wasi::kInval;

    std::vector<std::string> parts;
    std::size_t start = 0;
    while (start <= path.size()) {
        std::size_t end = path.find('/', start);
        if (end == std::string::npos) end = path.size();
        const std::string part = path.substr(start, end - start);
        start = end + 1;
        if (part.empty() || part == ".") continue;
        if (part.size() > NAME_MAX) return wasi::kNametoolong;
        if (part == "..") {
            if (parts.empty()) return wasi::kNotcapable;  // above the preopen
            parts.pop_back();
            continue;
        }
        parts.push_back(part);
    }

    if (dir->kind == Kind::kRecDir) {
        t.area = OpenFile::Area::kRecordings;
        t.rec_path = dir->rec_path;
        for (const std::string& p : parts) t.rec_path = JoinRec(t.rec_path, p);
        return wasi::kSuccess;
    }
    t.area = dir->file->area;
    t.parent = ::fcntl(dir->file->fd, F_DUPFD_CLOEXEC, 0);
    if (t.parent < 0) return wasi::FromErrno(errno);
    t.leaf = parts.empty() ? "." : parts.back();
    for (std::size_t i = 0; i + 1 < parts.size(); ++i) {
        const int next = ::openat(t.parent, parts[i].c_str(),
                                  O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
        if (next < 0) return wasi::FromErrno(errno);
        ::close(t.parent);
        t.parent = next;
    }
    return wasi::kSuccess;
}

void Files::Account(std::uint64_t before, std::uint64_t after) {
    used_ = used_ + after >= before ? used_ + after - before : 0;
}

std::uint16_t Files::PrestatDirName(std::uint32_t fd, std::string& name) const {
    const Entry* e = Get(fd);
    if (e == nullptr || e->preopen.empty()) return wasi::kBadf;
    name = e->preopen;
    return wasi::kSuccess;
}

std::uint16_t Files::Fdstat(std::uint32_t fd, std::uint8_t& filetype, std::uint16_t& flags,
                            std::uint64_t& rights) const {
    const Entry* e = Get(fd);
    if (e == nullptr) return wasi::kBadf;
    switch (e->kind) {
        case Kind::kStdio: filetype = wasi::kFiletypeCharDevice; break;
        case Kind::kDir: case Kind::kRecDir: filetype = wasi::kFiletypeDirectory; break;
        case Kind::kFile: case Kind::kRecFile: filetype = wasi::kFiletypeRegular; break;
    }
    flags = 0;
    if (e->kind == Kind::kFile) {
        const int fl = ::fcntl(e->file->fd, F_GETFL);
        if (fl >= 0 && (fl & O_APPEND)) flags |= wasi::kFdflagAppend;
    }
    rights = wasi::kAllRights;
    if (!e->readable) rights &= ~wasi::kRightFdRead;
    if (!e->writable) rights &= ~wasi::kRightFdWrite;
    // A terminal to libc (no seek or tell), so stdout is line-buffered and each
    // line reaches the log when it is written.
    if (e->kind == Kind::kStdio) rights &= ~(wasi::kRightFdSeek | wasi::kRightFdTell);
    return wasi::kSuccess;
}

std::uint16_t Files::SetFdflags(std::uint32_t fd, std::uint16_t flags) {
    const Entry* e = Get(fd);
    if (e == nullptr) return wasi::kBadf;
    if (flags & ~wasi::kFdflagAppend) return wasi::kNotsup;
    if (e->kind != Kind::kFile) {
        return flags == 0 ? wasi::kSuccess : wasi::kNotsup;
    }
    const int fl = ::fcntl(e->file->fd, F_GETFL);
    if (fl < 0) return wasi::FromErrno(errno);
    const int next = (flags & wasi::kFdflagAppend) ? (fl | O_APPEND) : (fl & ~O_APPEND);
    return Check(::fcntl(e->file->fd, F_SETFL, next));
}

std::uint16_t Files::Filestat(std::uint32_t fd, wasi::Filestat& st) const {
    const Entry* e = Get(fd);
    if (e == nullptr) return wasi::kBadf;
    struct stat s;
    switch (e->kind) {
        case Kind::kStdio:
            st = wasi::Filestat{};
            st.filetype = wasi::kFiletypeCharDevice;
            return wasi::kSuccess;
        case Kind::kRecDir: {
            if (e->rec_path.empty()) {
                st = wasi::Filestat{};
                st.ino = RecIno("");
                st.filetype = wasi::kFiletypeDirectory;
                return wasi::kSuccess;
            }
            RecordingEntry r;
            const int err = backend_.StatRecording(e->rec_path, r);
            if (err != 0) return wasi::FromErrno(err);
            FromRecording(e->rec_path, r, st);
            return wasi::kSuccess;
        }
        case Kind::kRecFile:
            if (e->file->revoked) return wasi::kBusy;
            if (const std::uint16_t err = Fstat(e->file->fd, s)) return err;
            FromStat(s, st);
            st.dev = 0;
            st.ino = RecIno(e->rec_path);
            return wasi::kSuccess;
        case Kind::kDir: case Kind::kFile:
            if (const std::uint16_t err = Fstat(e->file->fd, s)) return err;
            FromStat(s, st);
            return wasi::kSuccess;
    }
    return wasi::kBadf;
}

std::uint16_t Files::PathFilestat(std::uint32_t dirfd, const std::string& path, bool follow,
                                  wasi::Filestat& st) {
    (void)follow;  // symlinks are never followed
    Target t;
    if (const std::uint16_t err = Resolve(dirfd, path, t)) return err;
    if (t.area == OpenFile::Area::kRecordings) {
        if (t.rec_path.empty()) {
            st = wasi::Filestat{};
            st.ino = RecIno("");
            st.filetype = wasi::kFiletypeDirectory;
            return wasi::kSuccess;
        }
        RecordingEntry r;
        const int err = backend_.StatRecording(t.rec_path, r);
        if (err != 0) return wasi::FromErrno(err);
        FromRecording(t.rec_path, r, st);
        return wasi::kSuccess;
    }
    struct stat s;
    if (::fstatat(t.parent, t.leaf.c_str(), &s, AT_SYMLINK_NOFOLLOW) != 0) {
        return wasi::FromErrno(errno);
    }
    FromStat(s, st);
    return wasi::kSuccess;
}

std::uint16_t Files::PathOpen(std::uint32_t dirfd, const std::string& path, std::uint16_t oflags,
                              std::uint64_t rights, std::uint16_t fdflags,
                              std::uint32_t& fd_out) {
    Target t;
    if (const std::uint16_t err = Resolve(dirfd, path, t)) return err;
    const bool want_write = (rights & wasi::kRightFdWrite) != 0;
    const bool want_read = (rights & wasi::kRightFdRead) != 0 || !want_write;
    const bool modifies = want_write || (oflags & (wasi::kOCreat | wasi::kOTrunc));
    if (modifies && t.area != OpenFile::Area::kData) return wasi::kRofs;

    if (t.area == OpenFile::Area::kRecordings) {
        RecordingEntry r;
        r.is_dir = true;
        if (!t.rec_path.empty()) {
            const int err = backend_.StatRecording(t.rec_path, r);
            if (err != 0) return wasi::FromErrno(err);
        }
        if (r.is_dir) {
            Entry e{Kind::kRecDir, nullptr, t.rec_path, "", true, false, {}};
            return Insert(std::move(e), fd_out);
        }
        if (oflags & wasi::kODirectory) return wasi::kNotdir;
        if (fds_.size() >= kPreopens + max_open_) return wasi::kMfile;
        int host_fd = -1;
        const int err = backend_.OpenRecording(t.rec_path, host_fd);
        if (err != 0) return wasi::FromErrno(err);
        Entry e{Kind::kRecFile, Adopt(OpenFile::Area::kRecordings, host_fd), t.rec_path, "",
                true, false, {}};
        return Insert(std::move(e), fd_out);
    }

    int flags = O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK;
    flags |= want_write ? (want_read ? O_RDWR : O_WRONLY) : O_RDONLY;
    if (oflags & wasi::kODirectory) flags |= O_DIRECTORY;
    if (oflags & wasi::kOCreat) flags |= O_CREAT;
    if (oflags & wasi::kOExcl) flags |= O_EXCL;
    if (oflags & wasi::kOTrunc) flags |= O_TRUNC;
    if (fdflags & wasi::kFdflagAppend) flags |= O_APPEND;

    std::uint64_t before = 0;
    struct stat s;
    const bool existed = ::fstatat(t.parent, t.leaf.c_str(), &s, AT_SYMLINK_NOFOLLOW) == 0;
    if ((oflags & wasi::kOTrunc) && existed && S_ISREG(s.st_mode)) {
        before = static_cast<std::uint64_t>(s.st_size);
    }
    const bool creates = !existed && (oflags & wasi::kOCreat);
    if (creates && Headroom() < kEntryBytes) return wasi::kNospc;
    if (fds_.size() >= kPreopens + max_open_) return wasi::kMfile;
    const int fd = ::openat(t.parent, t.leaf.c_str(), flags, 0644);
    if (fd < 0) return wasi::FromErrno(errno);
    if (creates) Account(0, kEntryBytes);
    FilePin file = Adopt(t.area, fd);
    if (const std::uint16_t err = Fstat(fd, s)) return err;
    Kind kind;
    if (S_ISDIR(s.st_mode)) {
        kind = Kind::kDir;
    } else if (S_ISREG(s.st_mode)) {
        kind = Kind::kFile;
    } else {
        return wasi::kAcces;  // no devices, FIFOs or sockets
    }
    if (oflags & wasi::kOTrunc) Account(before, static_cast<std::uint64_t>(s.st_size));
    Entry e{kind, std::move(file), "", "", want_read, want_write, {}};
    return Insert(std::move(e), fd_out);
}

std::uint16_t Files::Close(std::uint32_t fd) {
    return fds_.erase(fd) ? wasi::kSuccess : wasi::kBadf;
}

std::uint16_t Files::Read(std::uint32_t fd, const std::vector<IoVec>& iov,
                          const std::uint64_t* offset, std::size_t& done) {
    done = 0;
    const Entry* e = Get(fd);
    if (e == nullptr || !e->readable) return wasi::kBadf;
    switch (e->kind) {
        case Kind::kStdio: return wasi::kSuccess;  // stdin: end of file
        case Kind::kDir: case Kind::kRecDir: return wasi::kIsdir;
        case Kind::kFile: case Kind::kRecFile: break;
    }
    if (e->file->revoked) return wasi::kBusy;
    std::vector<struct iovec> v = Clip(iov, Total(iov));
    const ssize_t n = offset ? ::preadv(e->file->fd, v.data(), static_cast<int>(v.size()),
                                        static_cast<off_t>(*offset))
                             : ::readv(e->file->fd, v.data(), static_cast<int>(v.size()));
    if (n < 0) {
        const int err = errno;
        if (e->kind == Kind::kRecFile) backend_.RecordingReadError(e->file->fd, err);
        return wasi::FromErrno(err);
    }
    done = static_cast<std::size_t>(n);
    return wasi::kSuccess;
}

std::uint16_t Files::Write(std::uint32_t fd, const std::vector<IoVec>& iov,
                           const std::uint64_t* offset, std::size_t& done) {
    done = 0;
    const Entry* e = Get(fd);
    if (e == nullptr) return wasi::kBadf;
    if (e->kind == Kind::kDir || e->kind == Kind::kRecDir) return wasi::kIsdir;
    if (e->kind != Kind::kFile || !e->writable) return wasi::kBadf;  // stdio: the host's

    struct stat s;
    if (const std::uint16_t err = Fstat(e->file->fd, s)) return err;
    const std::uint64_t size = static_cast<std::uint64_t>(s.st_size);
    std::uint64_t start;
    const int fl = ::fcntl(e->file->fd, F_GETFL);
    if (fl >= 0 && (fl & O_APPEND)) {
        start = size;
    } else if (offset != nullptr) {
        start = *offset;
    } else {
        const off_t pos = ::lseek(e->file->fd, 0, SEEK_CUR);
        if (pos < 0) return wasi::FromErrno(errno);
        start = static_cast<std::uint64_t>(pos);
    }
    const std::size_t want = Total(iov);
    std::size_t allowed = want;
    const std::uint64_t limit = size + Headroom();  // how far the file may reach
    if (start + want > limit) {
        allowed = start < limit ? static_cast<std::size_t>(limit - start) : 0;
        if (allowed == 0 && want > 0) return wasi::kNospc;
    }
    std::vector<struct iovec> v = Clip(iov, allowed);
    const ssize_t n = offset ? ::pwritev(e->file->fd, v.data(), static_cast<int>(v.size()),
                                         static_cast<off_t>(*offset))
                             : ::writev(e->file->fd, v.data(), static_cast<int>(v.size()));
    const int err = errno;
    if (::fstat(e->file->fd, &s) == 0) Account(size, static_cast<std::uint64_t>(s.st_size));
    if (n < 0) return wasi::FromErrno(err);
    done = static_cast<std::size_t>(n);
    return wasi::kSuccess;
}

std::uint16_t Files::Seek(std::uint32_t fd, std::int64_t offset, std::uint8_t whence,
                          std::uint64_t& out) {
    const Entry* e = Get(fd);
    if (e == nullptr) return wasi::kBadf;
    if (e->kind == Kind::kStdio) return wasi::kSpipe;
    if (e->kind != Kind::kFile && e->kind != Kind::kRecFile) return wasi::kIsdir;
    if (e->file->revoked) return wasi::kBusy;
    int w;
    switch (whence) {
        case wasi::kWhenceSet: w = SEEK_SET; break;
        case wasi::kWhenceCur: w = SEEK_CUR; break;
        case wasi::kWhenceEnd: w = SEEK_END; break;
        default: return wasi::kInval;
    }
    const off_t pos = ::lseek(e->file->fd, static_cast<off_t>(offset), w);
    if (pos < 0) return wasi::FromErrno(errno);
    out = static_cast<std::uint64_t>(pos);
    return wasi::kSuccess;
}

std::uint16_t Files::Sync(std::uint32_t fd) {
    const Entry* e = Get(fd);
    if (e == nullptr) return wasi::kBadf;
    if (e->kind != Kind::kFile && e->kind != Kind::kDir) return wasi::kSuccess;
    return Check(::fsync(e->file->fd));
}

std::uint16_t Files::SetSize(std::uint32_t fd, std::uint64_t size) {
    const Entry* e = Get(fd);
    if (e == nullptr) return wasi::kBadf;
    if (e->kind == Kind::kDir || e->kind == Kind::kRecDir) return wasi::kIsdir;
    if (e->kind != Kind::kFile || !e->writable) return wasi::kBadf;
    struct stat s;
    if (const std::uint16_t err = Fstat(e->file->fd, s)) return err;
    const std::uint64_t old = static_cast<std::uint64_t>(s.st_size);
    if (size > old && size - old > Headroom()) return wasi::kNospc;
    if (size > static_cast<std::uint64_t>(INT64_MAX)) return wasi::kFbig;
    if (::ftruncate(e->file->fd, static_cast<off_t>(size)) != 0) return wasi::FromErrno(errno);
    Account(old, size);
    return wasi::kSuccess;
}

std::uint16_t Files::Allocate(std::uint32_t fd, std::uint64_t offset, std::uint64_t len) {
    const Entry* e = Get(fd);
    if (e == nullptr) return wasi::kBadf;
    if (e->kind == Kind::kDir || e->kind == Kind::kRecDir) return wasi::kIsdir;
    if (e->kind != Kind::kFile || !e->writable) return wasi::kBadf;
    struct stat s;
    if (const std::uint16_t err = Fstat(e->file->fd, s)) return err;
    const std::uint64_t old = static_cast<std::uint64_t>(s.st_size);
    if (len > UINT64_MAX - offset) return wasi::kFbig;
    const std::uint64_t end = offset + len;
    if (end > old && end - old > Headroom()) return wasi::kNospc;
    if (end > static_cast<std::uint64_t>(INT64_MAX)) return wasi::kFbig;
    const int err = ::posix_fallocate(e->file->fd, static_cast<off_t>(offset),
                                      static_cast<off_t>(len));
    if (err != 0) return wasi::FromErrno(err);
    Account(old, std::max(old, end));
    return wasi::kSuccess;
}

std::uint16_t Files::ReadDir(std::uint32_t fd, std::uint64_t cookie,
                             const std::vector<wasi::Dirent>*& out) {
    Entry* e = Get(fd);
    if (e == nullptr) return wasi::kBadf;
    if (e->kind != Kind::kDir && e->kind != Kind::kRecDir) return wasi::kNotdir;
    out = &e->listing;
    if (cookie != 0) return wasi::kSuccess;

    std::vector<wasi::Dirent> list;
    if (e->kind == Kind::kRecDir) {
        std::vector<RecordingEntry> entries;
        const int err = backend_.ListRecordings(e->rec_path, entries);
        if (err != 0) return wasi::FromErrno(err);
        list.push_back({".", RecIno(e->rec_path), wasi::kFiletypeDirectory});
        list.push_back({"..", 0, wasi::kFiletypeDirectory});
        for (const RecordingEntry& r : entries) {
            list.push_back({r.name, RecIno(JoinRec(e->rec_path, r.name)),
                            r.is_dir ? wasi::kFiletypeDirectory : wasi::kFiletypeRegular});
        }
    } else {
        const int dup = ::fcntl(e->file->fd, F_DUPFD_CLOEXEC, 0);
        if (dup < 0) return wasi::FromErrno(errno);
        DIR* d = ::fdopendir(dup);
        if (d == nullptr) {
            const int err = errno;
            ::close(dup);
            return wasi::FromErrno(err);
        }
        ::rewinddir(d);  // the dup shares the original's position
        while (struct dirent* de = ::readdir(d)) {
            std::uint8_t type = wasi::kFiletypeUnknown;
            switch (de->d_type) {
                case DT_DIR: type = wasi::kFiletypeDirectory; break;
                case DT_REG: type = wasi::kFiletypeRegular; break;
                case DT_LNK: type = wasi::kFiletypeSymlink; break;
                case DT_CHR: type = wasi::kFiletypeCharDevice; break;
                case DT_BLK: type = wasi::kFiletypeBlockDevice; break;
                case DT_SOCK: type = wasi::kFiletypeSocketStream; break;
                default: break;
            }
            list.push_back({de->d_name, de->d_ino, type});
        }
        ::closedir(d);
    }
    std::sort(list.begin(), list.end(), [](const wasi::Dirent& a, const wasi::Dirent& b) {
        const int ra = a.name == "." ? 0 : a.name == ".." ? 1 : 2;
        const int rb = b.name == "." ? 0 : b.name == ".." ? 1 : 2;
        return ra != rb ? ra < rb : a.name < b.name;
    });
    e->listing = std::move(list);
    return wasi::kSuccess;
}

std::uint16_t Files::Mkdir(std::uint32_t dirfd, const std::string& path) {
    Target t;
    if (const std::uint16_t err = Resolve(dirfd, path, t)) return err;
    if (t.area != OpenFile::Area::kData) return wasi::kRofs;
    if (t.leaf == ".") return wasi::kExist;
    if (Headroom() < kEntryBytes) return wasi::kNospc;
    if (::mkdirat(t.parent, t.leaf.c_str(), 0755) != 0) return wasi::FromErrno(errno);
    Account(0, kEntryBytes);
    return wasi::kSuccess;
}

std::uint16_t Files::Rmdir(std::uint32_t dirfd, const std::string& path) {
    Target t;
    if (const std::uint16_t err = Resolve(dirfd, path, t)) return err;
    if (t.area == OpenFile::Area::kRecordings) {
        // rmdir of a session deletes it, as the phone's DeleteRecording does.
        if (t.rec_path.empty()) return wasi::kBusy;
        if (t.rec_path.find('/') != std::string::npos) return wasi::kRofs;
        return wasi::FromErrno(backend_.RemoveSession(t.rec_path));
    }
    if (t.area != OpenFile::Area::kData) return wasi::kRofs;
    if (::unlinkat(t.parent, t.leaf.c_str(), AT_REMOVEDIR) != 0) return wasi::FromErrno(errno);
    Account(kEntryBytes, 0);
    return wasi::kSuccess;
}

std::uint16_t Files::Unlink(std::uint32_t dirfd, const std::string& path) {
    Target t;
    if (const std::uint16_t err = Resolve(dirfd, path, t)) return err;
    if (t.area != OpenFile::Area::kData) return wasi::kRofs;
    std::uint64_t size = 0;
    if (const std::uint16_t err = Freed(t.parent, t.leaf, size)) return err;
    if (::unlinkat(t.parent, t.leaf.c_str(), 0) != 0) return wasi::FromErrno(errno);
    Account(size, 0);
    return wasi::kSuccess;
}

std::uint16_t Files::Rename(std::uint32_t old_dirfd, const std::string& old_path,
                            std::uint32_t new_dirfd, const std::string& new_path) {
    Target from, to;
    if (const std::uint16_t err = Resolve(old_dirfd, old_path, from)) return err;
    if (const std::uint16_t err = Resolve(new_dirfd, new_path, to)) return err;
    if (from.area != OpenFile::Area::kData || to.area != OpenFile::Area::kData) {
        return wasi::kRofs;
    }
    // Whatever `to` named is gone after the rename, unless it is `from` itself.
    struct stat a, b;
    std::uint64_t replaced = 0;
    const bool same = ::fstatat(from.parent, from.leaf.c_str(), &a, AT_SYMLINK_NOFOLLOW) == 0 &&
                      ::fstatat(to.parent, to.leaf.c_str(), &b, AT_SYMLINK_NOFOLLOW) == 0 &&
                      a.st_dev == b.st_dev && a.st_ino == b.st_ino;
    if (!same) Freed(to.parent, to.leaf, replaced);  // nothing there: nothing replaced
    if (::renameat(from.parent, from.leaf.c_str(), to.parent, to.leaf.c_str()) != 0) {
        return wasi::FromErrno(errno);
    }
    Account(replaced, 0);
    return wasi::kSuccess;
}

std::uint16_t Files::Pin(std::uint32_t fd, FilePin& pin, std::uint64_t& size) const {
    const Entry* e = Get(fd);
    if (e == nullptr || !e->readable) return wasi::kBadf;
    if (e->kind != Kind::kFile && e->kind != Kind::kRecFile) return wasi::kIsdir;
    if (e->file->revoked) return wasi::kBusy;
    struct stat s;
    if (const std::uint16_t err = Fstat(e->file->fd, s)) return err;
    pin = e->file;
    size = static_cast<std::uint64_t>(s.st_size);
    return wasi::kSuccess;
}

void Files::Revoke(int host_fd) {
    for (const std::weak_ptr<OpenFile>& w : recordings_) {
        const FilePin f = w.lock();
        if (!f || f->fd != host_fd) continue;
        f->revoked = true;
        f->fd = -1;
        backend_.CloseRecording(host_fd);
        return;
    }
}

}  // namespace plugin
}  // namespace visio_schema
