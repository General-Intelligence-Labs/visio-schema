// wasi.cc - the wasi_snapshot_preview1 subset (docs/plugin/environment.md).
//
// Files go to Files; stdout and stderr to the log; the clocks to the backend.
// Sockets are refused and polling is unsupported: a plugin waits with timer().
// Every function a wasi-libc build may import is here, so a module links
// whatever parts of libc it pulls in; the unsupported ones answer an errno.
#include <fcntl.h>
#include <unistd.h>

#include <algorithm>
#include <cstring>

#include "plugin/host_impl.hpp"

namespace visio_schema {
namespace plugin {

namespace {

using Impl = Host::Impl;
using Errno = std::int32_t;

constexpr std::uint32_t kMaxIovs = 1024;

template <class T>
bool Put(Impl& h, std::uint32_t offset, T value) {
    std::uint8_t* p = h.Mem(offset, sizeof value);
    if (p == nullptr) return false;
    std::memcpy(p, &value, sizeof value);  // wasm is little-endian, as are our targets
    return true;
}

template <class T>
T Get(const std::uint8_t* p) {
    T v;
    std::memcpy(&v, p, sizeof v);
    return v;
}

bool Iovs(Impl& h, std::uint32_t iovs, std::uint32_t count, std::vector<IoVec>& out) {
    if (count > kMaxIovs) return false;
    const std::uint8_t* p = h.Mem(iovs, count * 8);
    if (p == nullptr) return false;
    for (std::uint32_t i = 0; i < count; ++i) {
        const std::uint32_t buf = Get<std::uint32_t>(p + i * 8);
        const std::uint32_t len = Get<std::uint32_t>(p + i * 8 + 4);
        std::uint8_t* data = h.Mem(buf, len);
        if (data == nullptr) return false;
        out.push_back({data, len});
    }
    return true;
}

bool Path(Impl& h, std::uint32_t ptr, std::uint32_t len, std::string& out) {
    return h.ReadString(ptr, len, out);
}

// ---- args, environment, clocks, random, process --------------------------------

Errno SizesGet(wasm_exec_env_t env, std::uint32_t count, std::uint32_t size) {
    Impl& h = *Impl::From(env);
    return Put<std::uint32_t>(h, count, 0) && Put<std::uint32_t>(h, size, 0) ? wasi::kSuccess
                                                                             : wasi::kFault;
}

Errno EmptyGet(wasm_exec_env_t, std::uint32_t, std::uint32_t) { return wasi::kSuccess; }

Errno ClockResGet(wasm_exec_env_t env, std::uint32_t id, std::uint32_t out) {
    if (id > 1) return wasi::kNotsup;
    return Put<std::uint64_t>(*Impl::From(env), out, 1) ? wasi::kSuccess : wasi::kFault;
}

// REALTIME = wall time; MONOTONIC = the device's capture clock. No CPU clocks.
Errno ClockTimeGet(wasm_exec_env_t env, std::uint32_t id, std::uint64_t, std::uint32_t out) {
    Impl& h = *Impl::From(env);
    std::int64_t now;
    switch (id) {
        case 0: now = h.backend.RealtimeNs(); break;
        case 1: now = h.backend.MonotonicNs(); break;
        default: return wasi::kNotsup;
    }
    return Put<std::uint64_t>(h, out, static_cast<std::uint64_t>(now)) ? wasi::kSuccess
                                                                       : wasi::kFault;
}

Errno RandomGet(wasm_exec_env_t env, std::uint32_t buf, std::uint32_t len) {
    Impl& h = *Impl::From(env);
    std::uint8_t* p = h.Mem(buf, len);
    if (p == nullptr) return wasi::kFault;
    if (h.urandom < 0) h.urandom = ::open("/dev/urandom", O_RDONLY | O_CLOEXEC);
    if (h.urandom < 0) return wasi::kIo;
    for (std::uint32_t done = 0; done < len;) {
        const ssize_t n = ::read(h.urandom, p + done, len - done);
        if (n <= 0) return wasi::kIo;
        done += static_cast<std::uint32_t>(n);
    }
    return wasi::kSuccess;
}

void ProcExit(wasm_exec_env_t env, std::uint32_t code) {
    Impl& h = *Impl::From(env);
    h.exited = true;
    h.exit_code = static_cast<int>(code);
    wasm_runtime_set_exception(h.inst, "wasi proc exit");  // unwinds the call
}

Errno ProcRaise(wasm_exec_env_t, std::uint32_t) { return wasi::kNotsup; }
Errno SchedYield(wasm_exec_env_t) { return wasi::kSuccess; }
Errno PollOneoff(wasm_exec_env_t, std::uint32_t, std::uint32_t, std::uint32_t, std::uint32_t) {
    return wasi::kNotsup;
}

// ---- file descriptors -----------------------------------------------------------

Errno FdAdvise(wasm_exec_env_t env, std::uint32_t fd, std::uint64_t, std::uint64_t,
               std::uint32_t) {
    std::uint8_t type;
    std::uint16_t flags;
    std::uint64_t rights;
    return Impl::From(env)->files.Fdstat(fd, type, flags, rights);
}

Errno FdAllocate(wasm_exec_env_t env, std::uint32_t fd, std::uint64_t offset,
                 std::uint64_t len) {
    return Impl::From(env)->files.Allocate(fd, offset, len);
}

Errno FdClose(wasm_exec_env_t env, std::uint32_t fd) { return Impl::From(env)->files.Close(fd); }

Errno FdSync(wasm_exec_env_t env, std::uint32_t fd) { return Impl::From(env)->files.Sync(fd); }

Errno FdFdstatGet(wasm_exec_env_t env, std::uint32_t fd, std::uint32_t out) {
    Impl& h = *Impl::From(env);
    std::uint8_t type = 0;
    std::uint16_t flags = 0;
    std::uint64_t rights = 0;
    if (const std::uint16_t err = h.files.Fdstat(fd, type, flags, rights)) return err;
    std::uint8_t* p = h.Mem(out, 24);
    if (p == nullptr) return wasi::kFault;
    std::memset(p, 0, 24);
    p[0] = type;
    std::memcpy(p + 2, &flags, 2);
    std::memcpy(p + 8, &rights, 8);
    std::memcpy(p + 16, &wasi::kAllRights, 8);  // inheriting
    return wasi::kSuccess;
}

Errno FdFdstatSetFlags(wasm_exec_env_t env, std::uint32_t fd, std::uint32_t flags) {
    return Impl::From(env)->files.SetFdflags(fd, static_cast<std::uint16_t>(flags));
}

Errno FdFdstatSetRights(wasm_exec_env_t, std::uint32_t, std::uint64_t, std::uint64_t) {
    return wasi::kNotsup;
}

bool PutFilestat(Impl& h, std::uint32_t out, const wasi::Filestat& st) {
    std::uint8_t* p = h.Mem(out, 64);
    if (p == nullptr) return false;
    std::memset(p, 0, 64);
    std::memcpy(p + 0, &st.dev, 8);
    std::memcpy(p + 8, &st.ino, 8);
    p[16] = st.filetype;
    std::memcpy(p + 24, &st.nlink, 8);
    std::memcpy(p + 32, &st.size, 8);
    std::memcpy(p + 40, &st.atim, 8);
    std::memcpy(p + 48, &st.mtim, 8);
    std::memcpy(p + 56, &st.ctim, 8);
    return true;
}

Errno FdFilestatGet(wasm_exec_env_t env, std::uint32_t fd, std::uint32_t out) {
    Impl& h = *Impl::From(env);
    wasi::Filestat st;
    if (const std::uint16_t err = h.files.Filestat(fd, st)) return err;
    return PutFilestat(h, out, st) ? wasi::kSuccess : wasi::kFault;
}

Errno FdFilestatSetSize(wasm_exec_env_t env, std::uint32_t fd, std::uint64_t size) {
    return Impl::From(env)->files.SetSize(fd, size);
}

Errno FdFilestatSetTimes(wasm_exec_env_t, std::uint32_t, std::uint64_t, std::uint64_t,
                         std::uint32_t) {
    return wasi::kNotsup;
}

Errno ReadOrWrite(wasm_exec_env_t env, std::uint32_t fd, std::uint32_t iovs, std::uint32_t count,
                  const std::uint64_t* offset, std::uint32_t out, bool write) {
    Impl& h = *Impl::From(env);
    std::vector<IoVec> v;
    if (!Iovs(h, iovs, count, v)) return wasi::kFault;
    std::size_t done = 0;
    if (write && (fd == Files::kStdout || fd == Files::kStderr)) {
        for (const IoVec& io : v) {
            h.Stdio(fd, io.data, io.len);
            done += io.len;
        }
    } else {
        const std::uint16_t err =
            write ? h.files.Write(fd, v, offset, done) : h.files.Read(fd, v, offset, done);
        if (err != wasi::kSuccess) return err;
    }
    return Put<std::uint32_t>(h, out, static_cast<std::uint32_t>(done)) ? wasi::kSuccess
                                                                        : wasi::kFault;
}

Errno FdRead(wasm_exec_env_t env, std::uint32_t fd, std::uint32_t iovs, std::uint32_t count,
             std::uint32_t out) {
    return ReadOrWrite(env, fd, iovs, count, nullptr, out, false);
}

Errno FdWrite(wasm_exec_env_t env, std::uint32_t fd, std::uint32_t iovs, std::uint32_t count,
              std::uint32_t out) {
    return ReadOrWrite(env, fd, iovs, count, nullptr, out, true);
}

Errno FdPread(wasm_exec_env_t env, std::uint32_t fd, std::uint32_t iovs, std::uint32_t count,
              std::uint64_t offset, std::uint32_t out) {
    return ReadOrWrite(env, fd, iovs, count, &offset, out, false);
}

Errno FdPwrite(wasm_exec_env_t env, std::uint32_t fd, std::uint32_t iovs, std::uint32_t count,
               std::uint64_t offset, std::uint32_t out) {
    return ReadOrWrite(env, fd, iovs, count, &offset, out, true);
}

Errno FdPrestatGet(wasm_exec_env_t env, std::uint32_t fd, std::uint32_t out) {
    Impl& h = *Impl::From(env);
    std::string name;
    if (const std::uint16_t err = h.files.PrestatDirName(fd, name)) return err;
    std::uint8_t* p = h.Mem(out, 8);
    if (p == nullptr) return wasi::kFault;
    std::memset(p, 0, 8);  // tag 0: a directory
    const std::uint32_t len = static_cast<std::uint32_t>(name.size());
    std::memcpy(p + 4, &len, 4);
    return wasi::kSuccess;
}

Errno FdPrestatDirName(wasm_exec_env_t env, std::uint32_t fd, std::uint32_t buf,
                       std::uint32_t len) {
    Impl& h = *Impl::From(env);
    std::string name;
    if (const std::uint16_t err = h.files.PrestatDirName(fd, name)) return err;
    if (len < name.size()) return wasi::kNametoolong;
    std::uint8_t* p = h.Mem(buf, static_cast<std::uint32_t>(name.size()));
    if (p == nullptr) return wasi::kFault;
    std::memcpy(p, name.data(), name.size());
    return wasi::kSuccess;
}

Errno FdReaddir(wasm_exec_env_t env, std::uint32_t fd, std::uint32_t buf, std::uint32_t len,
                std::uint64_t cookie, std::uint32_t out) {
    Impl& h = *Impl::From(env);
    std::uint8_t* p = h.Mem(buf, len);
    if (p == nullptr) return wasi::kFault;
    const std::vector<wasi::Dirent>* list = nullptr;
    if (const std::uint16_t err = h.files.ReadDir(fd, cookie, list)) return err;
    // Whole entries while they fit, then as much of the next as fits: a full
    // buffer tells libc there is more.
    std::string bytes;
    for (std::uint64_t i = cookie; i < list->size() && bytes.size() < len; ++i) {
        const wasi::Dirent& d = (*list)[i];
        std::uint8_t head[24] = {0};
        const std::uint64_t next = i + 1;
        const std::uint32_t namelen = static_cast<std::uint32_t>(d.name.size());
        std::memcpy(head + 0, &next, 8);
        std::memcpy(head + 8, &d.ino, 8);
        std::memcpy(head + 16, &namelen, 4);
        head[20] = d.type;
        bytes.append(reinterpret_cast<const char*>(head), sizeof head);
        bytes += d.name;
    }
    const std::uint32_t used = static_cast<std::uint32_t>(std::min<std::size_t>(bytes.size(), len));
    std::memcpy(p, bytes.data(), used);
    return Put<std::uint32_t>(h, out, used) ? wasi::kSuccess : wasi::kFault;
}

Errno FdRenumber(wasm_exec_env_t, std::uint32_t, std::uint32_t) { return wasi::kNotsup; }

Errno FdSeek(wasm_exec_env_t env, std::uint32_t fd, std::int64_t offset, std::uint32_t whence,
             std::uint32_t out) {
    Impl& h = *Impl::From(env);
    std::uint64_t pos = 0;
    if (const std::uint16_t err =
            h.files.Seek(fd, offset, static_cast<std::uint8_t>(whence), pos)) {
        return err;
    }
    return Put<std::uint64_t>(h, out, pos) ? wasi::kSuccess : wasi::kFault;
}

Errno FdTell(wasm_exec_env_t env, std::uint32_t fd, std::uint32_t out) {
    return FdSeek(env, fd, 0, wasi::kWhenceCur, out);
}

// ---- paths ------------------------------------------------------------------------

Errno PathCreateDirectory(wasm_exec_env_t env, std::uint32_t fd, std::uint32_t path,
                          std::uint32_t len) {
    Impl& h = *Impl::From(env);
    std::string p;
    if (!Path(h, path, len, p)) return wasi::kFault;
    return h.files.Mkdir(fd, p);
}

Errno PathFilestatGet(wasm_exec_env_t env, std::uint32_t fd, std::uint32_t flags,
                      std::uint32_t path, std::uint32_t len, std::uint32_t out) {
    Impl& h = *Impl::From(env);
    std::string p;
    if (!Path(h, path, len, p)) return wasi::kFault;
    wasi::Filestat st;
    if (const std::uint16_t err = h.files.PathFilestat(fd, p, (flags & 1) != 0, st)) return err;
    return PutFilestat(h, out, st) ? wasi::kSuccess : wasi::kFault;
}

Errno PathFilestatSetTimes(wasm_exec_env_t, std::uint32_t, std::uint32_t, std::uint32_t,
                           std::uint32_t, std::uint64_t, std::uint64_t, std::uint32_t) {
    return wasi::kNotsup;
}

Errno PathLink(wasm_exec_env_t, std::uint32_t, std::uint32_t, std::uint32_t, std::uint32_t,
               std::uint32_t, std::uint32_t, std::uint32_t) {
    return wasi::kNotsup;
}

Errno PathOpen(wasm_exec_env_t env, std::uint32_t fd, std::uint32_t, std::uint32_t path,
               std::uint32_t len, std::uint32_t oflags, std::uint64_t rights, std::uint64_t,
               std::uint32_t fdflags, std::uint32_t out) {
    Impl& h = *Impl::From(env);
    std::string p;
    if (!Path(h, path, len, p) || h.Mem(out, 4) == nullptr) return wasi::kFault;
    std::uint32_t opened = 0;
    if (const std::uint16_t err =
            h.files.PathOpen(fd, p, static_cast<std::uint16_t>(oflags), rights,
                             static_cast<std::uint16_t>(fdflags), opened)) {
        return err;
    }
    Put<std::uint32_t>(h, out, opened);
    return wasi::kSuccess;
}

Errno PathReadlink(wasm_exec_env_t, std::uint32_t, std::uint32_t, std::uint32_t, std::uint32_t,
                   std::uint32_t, std::uint32_t) {
    return wasi::kInval;  // symlinks are never followed, so none is ever reported
}

Errno PathRemoveDirectory(wasm_exec_env_t env, std::uint32_t fd, std::uint32_t path,
                          std::uint32_t len) {
    Impl& h = *Impl::From(env);
    std::string p;
    if (!Path(h, path, len, p)) return wasi::kFault;
    return h.files.Rmdir(fd, p);
}

Errno PathRename(wasm_exec_env_t env, std::uint32_t fd, std::uint32_t old_path,
                 std::uint32_t old_len, std::uint32_t new_fd, std::uint32_t new_path,
                 std::uint32_t new_len) {
    Impl& h = *Impl::From(env);
    std::string from, to;
    if (!Path(h, old_path, old_len, from) || !Path(h, new_path, new_len, to)) return wasi::kFault;
    return h.files.Rename(fd, from, new_fd, to);
}

Errno PathSymlink(wasm_exec_env_t, std::uint32_t, std::uint32_t, std::uint32_t, std::uint32_t,
                  std::uint32_t) {
    return wasi::kNotsup;
}

Errno PathUnlinkFile(wasm_exec_env_t env, std::uint32_t fd, std::uint32_t path,
                     std::uint32_t len) {
    Impl& h = *Impl::From(env);
    std::string p;
    if (!Path(h, path, len, p)) return wasi::kFault;
    return h.files.Unlink(fd, p);
}

// ---- sockets: refused (a plugin uses http_request) -----------------------------

Errno SockAccept(wasm_exec_env_t, std::uint32_t, std::uint32_t, std::uint32_t) {
    return wasi::kAcces;
}
Errno SockRecv(wasm_exec_env_t, std::uint32_t, std::uint32_t, std::uint32_t, std::uint32_t,
               std::uint32_t, std::uint32_t) {
    return wasi::kAcces;
}
Errno SockSend(wasm_exec_env_t, std::uint32_t, std::uint32_t, std::uint32_t, std::uint32_t,
               std::uint32_t) {
    return wasi::kAcces;
}
Errno SockShutdown(wasm_exec_env_t, std::uint32_t, std::uint32_t) { return wasi::kAcces; }

#define WASI_FN(name, fn, sig) {name, reinterpret_cast<void*>(fn), sig, nullptr}

NativeSymbol kWasi[] = {
    WASI_FN("args_get", EmptyGet, "(ii)i"),
    WASI_FN("args_sizes_get", SizesGet, "(ii)i"),
    WASI_FN("environ_get", EmptyGet, "(ii)i"),
    WASI_FN("environ_sizes_get", SizesGet, "(ii)i"),
    WASI_FN("clock_res_get", ClockResGet, "(ii)i"),
    WASI_FN("clock_time_get", ClockTimeGet, "(iIi)i"),
    WASI_FN("fd_advise", FdAdvise, "(iIIi)i"),
    WASI_FN("fd_allocate", FdAllocate, "(iII)i"),
    WASI_FN("fd_close", FdClose, "(i)i"),
    WASI_FN("fd_datasync", FdSync, "(i)i"),
    WASI_FN("fd_fdstat_get", FdFdstatGet, "(ii)i"),
    WASI_FN("fd_fdstat_set_flags", FdFdstatSetFlags, "(ii)i"),
    WASI_FN("fd_fdstat_set_rights", FdFdstatSetRights, "(iII)i"),
    WASI_FN("fd_filestat_get", FdFilestatGet, "(ii)i"),
    WASI_FN("fd_filestat_set_size", FdFilestatSetSize, "(iI)i"),
    WASI_FN("fd_filestat_set_times", FdFilestatSetTimes, "(iIIi)i"),
    WASI_FN("fd_pread", FdPread, "(iiiIi)i"),
    WASI_FN("fd_prestat_get", FdPrestatGet, "(ii)i"),
    WASI_FN("fd_prestat_dir_name", FdPrestatDirName, "(iii)i"),
    WASI_FN("fd_pwrite", FdPwrite, "(iiiIi)i"),
    WASI_FN("fd_read", FdRead, "(iiii)i"),
    WASI_FN("fd_readdir", FdReaddir, "(iiiIi)i"),
    WASI_FN("fd_renumber", FdRenumber, "(ii)i"),
    WASI_FN("fd_seek", FdSeek, "(iIii)i"),
    WASI_FN("fd_sync", FdSync, "(i)i"),
    WASI_FN("fd_tell", FdTell, "(ii)i"),
    WASI_FN("fd_write", FdWrite, "(iiii)i"),
    WASI_FN("path_create_directory", PathCreateDirectory, "(iii)i"),
    WASI_FN("path_filestat_get", PathFilestatGet, "(iiiii)i"),
    WASI_FN("path_filestat_set_times", PathFilestatSetTimes, "(iiiiIIi)i"),
    WASI_FN("path_link", PathLink, "(iiiiiii)i"),
    WASI_FN("path_open", PathOpen, "(iiiiiIIii)i"),
    WASI_FN("path_readlink", PathReadlink, "(iiiiii)i"),
    WASI_FN("path_remove_directory", PathRemoveDirectory, "(iii)i"),
    WASI_FN("path_rename", PathRename, "(iiiiii)i"),
    WASI_FN("path_symlink", PathSymlink, "(iiiii)i"),
    WASI_FN("path_unlink_file", PathUnlinkFile, "(iii)i"),
    WASI_FN("poll_oneoff", PollOneoff, "(iiii)i"),
    WASI_FN("proc_exit", ProcExit, "(i)"),
    WASI_FN("proc_raise", ProcRaise, "(i)i"),
    WASI_FN("sched_yield", SchedYield, "()i"),
    WASI_FN("random_get", RandomGet, "(ii)i"),
    WASI_FN("sock_accept", SockAccept, "(iii)i"),
    WASI_FN("sock_recv", SockRecv, "(iiiiii)i"),
    WASI_FN("sock_send", SockSend, "(iiiii)i"),
    WASI_FN("sock_shutdown", SockShutdown, "(ii)i"),
};

#undef WASI_FN

}  // namespace

NativeTable WasiNatives() {
    return {"wasi_snapshot_preview1", kWasi,
            static_cast<std::uint32_t>(sizeof kWasi / sizeof kWasi[0])};
}

}  // namespace plugin
}  // namespace visio_schema
