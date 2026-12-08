// Real FramedFd write calls, raw send outcomes and final diagnostic output.
#include <dlfcn.h>
#include <gtest/gtest.h>
#include <pthread.h>
#include <sys/socket.h>
#include <time.h>

#include <array>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <condition_variable>
#include <cstddef>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <future>
#include <iostream>
#include <map>
#include <mutex>
#include <sstream>
#include <string>
#include <thread>
#include <utility>
#include <vector>

#include "active_object_test_util.hpp"
#include "visio_schema/transport/framed_fd.hpp"
#include "visio_schema/transport/link.hpp"
#include "visio_schema/wire/control.hpp"

namespace {
struct SendEvent {
  std::size_t requested = 0;
  ssize_t result = 0;
  int error = 0;
};
struct Trace {
  int fd = -1;
  bool inject_eintr = false, interrupted = false, fail_cpu_end = false;
  std::array<SendEvent, 2048> sends{};
  std::array<std::uint64_t, 4096> cpu{};
  std::size_t send_count = 0, cpu_count = 0;
  bool overflow = false;
  std::mutex mu;
  std::condition_variable cv;
  bool partial_seen = false, zero_seen = false;

  bool Wait(bool zero) {
    std::unique_lock<std::mutex> lock(mu);
    return cv.wait_for(lock, std::chrono::seconds(2), [this, zero] {
      return zero ? zero_seen : partial_seen;
    });
  }
};
std::atomic<Trace*> io_trace{nullptr};
}  // namespace

extern "C" ssize_t send(int fd, const void* data, size_t size, int flags) {
  using Send = ssize_t (*)(int, const void*, size_t, int);
  static const auto real = reinterpret_cast<Send>(::dlsym(RTLD_NEXT, "send"));
  if (!real) std::abort();
  auto* trace = io_trace.load();
  if (!trace || trace->fd != fd) return real(fd, data, size, flags);
  ssize_t result;
  if (trace->inject_eintr && !trace->interrupted) {
    trace->interrupted = true;
    result = -1;
    errno = EINTR;
  } else {
    result = real(fd, data, size, flags);
  }
  const int saved_errno = errno;
  if (trace->send_count < trace->sends.size())
    trace->sends[trace->send_count] = {size, result,
                                       result < 0 ? saved_errno : 0};
  else
    trace->overflow = true;
  ++trace->send_count;
  {
    std::lock_guard<std::mutex> lock(trace->mu);
    if (result > 0 && static_cast<std::size_t>(result) < size)
      trace->partial_seen = true;
    if (result < 0 && (saved_errno == EAGAIN || saved_errno == EWOULDBLOCK))
      trace->zero_seen = true;
    trace->cv.notify_all();
  }
  errno = saved_errno;
  return result;
}

extern "C" int clock_gettime(clockid_t clock, timespec* stamp) noexcept {
  using Clock = int (*)(clockid_t, timespec*);
  static const auto real =
      reinterpret_cast<Clock>(::dlsym(RTLD_NEXT, "clock_gettime"));
  if (!real) std::abort();
  const int result = real(clock, stamp);
  const int saved_errno = errno;
  auto* trace = io_trace.load();
  if (!trace || clock != CLOCK_THREAD_CPUTIME_ID) return result;
  char name[16]{};
  const bool owner =
      ::pthread_getname_np(::pthread_self(), name, sizeof(name)) == 0 &&
      std::strcmp(name, "vs_ep_io") == 0;
  errno = saved_errno;
  if (!owner) return result;  // identifies the very first begin, before send
  const auto index = trace->cpu_count++;
  if (index < trace->cpu.size())
    trace->cpu[index] =
        std::uint64_t(stamp->tv_sec) * 1'000'000'000 + stamp->tv_nsec;
  else
    trace->overflow = true;
  if (trace->fail_cpu_end && index % 2 == 1) {
    errno = EIO;
    return -1;
  }
  return result;
}

namespace {
using namespace std::chrono_literals;
using namespace visio_schema::transport;
using test::ReadFramesFromFd;
using visio_schema::wire::Message;
using Fields = std::map<std::string, std::string>;

Message Data(std::uint32_t stream, std::string bytes, bool bulk = false) {
  Message message;
  message.stream_id = stream;
  message.payload = std::move(bytes);
  message.bulk = bulk;
  message.keyframe = bulk;
  return message;
}

std::vector<Fields> Rows(const std::string& text) {
  std::vector<Fields> rows;
  std::istringstream input(text);
  for (std::string line; std::getline(input, line);) {
    constexpr auto marker = "[LEDGER] io_write ";
    const auto start = line.find(marker);
    if (start == std::string::npos) continue;
    EXPECT_LE(line.size(), 768u);
    EXPECT_EQ(line.find(" ..."), std::string::npos);
    std::istringstream fields(line.substr(start + std::strlen(marker)));
    Fields row;
    for (std::string item; fields >> item;) {
      const auto at = item.find('=');
      EXPECT_NE(at, std::string::npos);
      EXPECT_TRUE(row.emplace(item.substr(0, at), item.substr(at + 1)).second);
    }
    rows.push_back(std::move(row));
  }
  return rows;
}

class IoWork : public testing::Test {
 protected:
  void SetUp() override {
    testing::internal::CaptureStderr();
    io_trace.store(&trace);
  }
  void TearDown() override {
    io_trace.store(nullptr);  // all endpoint locals have already Stop/joined
    if (capturing) output = testing::internal::GetCapturedStderr();
    if (HasFailure()) std::cerr << output;
  }
  std::vector<Fields> Finish() {
    io_trace.store(nullptr);
    capturing = false;
    output = testing::internal::GetCapturedStderr();
    return Rows(output);
  }
  struct Counts {
    std::uint64_t calls = 0, accepted = 0;
    std::uint64_t partial = 0, zero = 0, fatal = 0;
  };
  Counts Check() {
    EXPECT_FALSE(trace.overflow);
    Counts out;
    if (trace.overflow) return out;
    for (std::size_t i = 0; i < trace.send_count; ++i) {
      const auto& event = trace.sends[i];
      if (event.result < 0 && event.error == EINTR) continue;
      ++out.calls;
      if (event.result > 0) {
        out.accepted += event.result;
        out.partial += std::size_t(event.result) < event.requested;
      } else if (event.result == 0 || event.error == EAGAIN ||
                 event.error == EWOULDBLOCK) {
        ++out.zero;
      } else {
        ++out.fatal;
      }
    }
    EXPECT_EQ(trace.cpu_count, 0u);
    return out;
  }
  Trace trace;
  bool capturing = true;
  std::string output;
};

TEST_F(IoWork, ClockHookSeesCpuControl) {
  std::thread worker([] {
    ::pthread_setname_np(::pthread_self(), "vs_ep_io");
    timespec stamp{};
    EXPECT_EQ(::clock_gettime(CLOCK_THREAD_CPUTIME_ID, &stamp), 0);
  });
  worker.join();
  EXPECT_EQ(trace.cpu_count, 1u);
}

TEST_F(IoWork, AllLanesKeepOrder) {
  auto [sender, peer] = MakeFdPair();
  FramedFdEndpoint peer_owner(peer);
  trace.fd = sender;
  FramedFdEndpoint endpoint(sender);
  endpoint.SetDropObserver(41, {});
  endpoint.Send(Data(16, "control"));
  endpoint.Send(Data(17, "video", true));
  ASSERT_EQ(endpoint.TrySendReliable(Data(18, "reliable")),
            Endpoint::SendResult::Accepted);
  endpoint.SendTimed(Data(3, "timed"), [](Message&, std::int64_t) {}, {});
  endpoint.Start({}, {});
  const auto frames = ReadFramesFromFd(peer, 4);
  ASSERT_EQ(frames.size(), 4u);
  EXPECT_EQ(frames[0].payload, "timed");
  EXPECT_EQ(frames[1].payload, "control");
  EXPECT_EQ(frames[2].payload, "reliable");
  EXPECT_EQ(frames[3].payload, "video");
  endpoint.Stop();
  endpoint.Stop();
  EXPECT_TRUE(Finish().empty());
  EXPECT_GT(Check().accepted, 0u);
}

TEST_F(IoWork, PartialAndZeroKeepFrameOrder) {
  auto [sender, peer] = MakeFdPair();
  FramedFdEndpoint peer_owner(peer);
  const int small = 4096;
  ASSERT_EQ(::setsockopt(sender, SOL_SOCKET, SO_SNDBUF, &small, sizeof(small)),
            0);
  trace.fd = sender;
  FramedFdEndpoint endpoint(
      sender, WritePolicy::stale_eviction(
                  2u << 20, 10s, WritePolicy::DrainMode::OneAtATime, 8));
  const std::string video(256u << 10, 'V');
  endpoint.Send(Data(16, video, true));
  endpoint.Start({}, {});
  ASSERT_TRUE(trace.Wait(false));
  endpoint.Send(
      Data(17, "control"));  // wake while the peer still reads nothing
  ASSERT_TRUE(trace.Wait(true));
  const auto frames = ReadFramesFromFd(peer, 2);
  ASSERT_EQ(frames.size(), 2u);
  EXPECT_EQ(frames[0].payload, video);
  EXPECT_EQ(frames[1].payload, "control");
  endpoint.Stop();
  EXPECT_TRUE(Finish().empty());
  const auto calls = Check();
  EXPECT_GT(calls.partial, 0u);
  EXPECT_GT(calls.zero, 0u);
}

TEST_F(IoWork, EintrIsInsideOneCall) {
  auto [sender, peer] = MakeFdPair();
  FramedFdEndpoint peer_owner(peer);
  trace.fd = sender;
  trace.inject_eintr = true;
  FramedFdEndpoint endpoint(sender);
  endpoint.Send(Data(16, "retry exactly once"));
  endpoint.Start({}, {});
  const auto frames = ReadFramesFromFd(peer, 1);
  ASSERT_EQ(frames.size(), 1u);
  EXPECT_EQ(frames[0].payload, "retry exactly once");
  endpoint.Stop();
  EXPECT_TRUE(Finish().empty());
  ASSERT_TRUE(trace.interrupted);
  EXPECT_EQ(trace.send_count, Check().calls + 1);
}

TEST_F(IoWork, ClockFailureKeepsTheBytes) {
  auto [sender, peer] = MakeFdPair();
  FramedFdEndpoint peer_owner(peer);
  trace.fd = sender;
  trace.fail_cpu_end = true;
  FramedFdEndpoint endpoint(sender);
  endpoint.Send(Data(16, "clock failure"));
  endpoint.Start({}, {});
  const auto frames = ReadFramesFromFd(peer, 1);
  ASSERT_EQ(frames.size(), 1u);
  EXPECT_EQ(frames[0].payload, "clock failure");
  endpoint.Stop();
  EXPECT_TRUE(Finish().empty());
  EXPECT_GT(Check().accepted, 0u);
}

TEST_F(IoWork, FatalWriteStillClosesOnce) {
  auto [sender, peer] = MakeFdPair();
  CloseFd(peer);
  trace.fd = sender;
  test::InboundCollector collector;
  FramedFdEndpoint endpoint(sender);
  endpoint.Send(Data(16, "closed peer"));
  endpoint.Start({}, collector.on_closed());
  ASSERT_TRUE(collector.wait_closed());
  endpoint.Stop();
  EXPECT_TRUE(Finish().empty());
  const auto calls = Check();
  EXPECT_EQ(calls.fatal, 1u);
  EXPECT_EQ(calls.accepted, 0u);
}

TEST_F(IoWork, ZeroCallsAreKnown) {
  auto [sender, peer] = MakeFdPair();
  FramedFdEndpoint peer_owner(peer);
  trace.fd = sender;
  FramedFdEndpoint endpoint(sender);
  endpoint.Start({}, {});
  endpoint.Stop();
  EXPECT_TRUE(Finish().empty());
  EXPECT_EQ(Check().calls, 0u);
}
TEST_F(IoWork, ReopenKeepsDelivery) {
  auto [first, peer] = MakeFdPair();
  FramedFdEndpoint peer_owner(peer);
  std::promise<int> next_peer;
  auto ready = next_peer.get_future();
  unsigned opens = 0;
  FramedFdEndpoint endpoint([&] {
    if (++opens == 1) {
      trace.fd = first;
      return first;
    }
    if (opens != 2) return -1;
    auto pair = MakeFdPair();
    trace.fd = pair.first;
    next_peer.set_value(pair.second);
    return pair.first;
  });
  endpoint.Send(Data(16, "before"));
  endpoint.Start({}, {});
  ASSERT_EQ(ReadFramesFromFd(peer, 1).size(), 1u);
  peer_owner.Stop();
  ASSERT_EQ(ready.wait_for(2s), std::future_status::ready);
  const int second = ready.get();
  FramedFdEndpoint second_owner(second);
  endpoint.Send(Data(16, "after"));
  const auto frames = ReadFramesFromFd(second, 1);
  ASSERT_EQ(frames.size(), 1u);
  EXPECT_EQ(frames[0].payload, "after");
  endpoint.Stop();
  EXPECT_TRUE(Finish().empty());
  EXPECT_GE(Check().calls, 2u);
}

TEST_F(IoWork, StopStartKeepsDelivery) {
  std::array<std::promise<int>, 2> peers;
  std::array<std::future<int>, 2> ready{peers[0].get_future(),
                                        peers[1].get_future()};
  unsigned opens = 0;
  FramedFdEndpoint endpoint([&] {
    if (opens >= peers.size()) return -1;
    auto pair = MakeFdPair();
    trace.fd = pair.first;
    peers[opens++].set_value(pair.second);
    return pair.first;
  });
  endpoint.SetDropObserver(53, {});
  for (unsigned run = 0; run < 2; ++run) {
    if (run) {
      trace.send_count = trace.cpu_count = 0;
      trace.overflow = false;
      testing::internal::CaptureStderr();
      capturing = true;
      io_trace.store(&trace);
    }
    endpoint.Send(Data(16, run ? "second" : "first"));
    endpoint.Start({}, {});
    ASSERT_EQ(ready[run].wait_for(2s), std::future_status::ready);
    const int peer = ready[run].get();
    FramedFdEndpoint peer_owner(peer);
    const auto frames = ReadFramesFromFd(peer, 1);
    ASSERT_EQ(frames.size(), 1u);
    EXPECT_EQ(frames[0].payload, run ? "second" : "first");
    endpoint.Stop();
    EXPECT_TRUE(Finish().empty());
    EXPECT_GE(Check().calls, 1u);
  }
}
}  // namespace
