// Actual endpoint Write: real clocks, storage and the original worker.
#include <dlfcn.h>
#include <gtest/gtest.h>
#include <pthread.h>
#include <time.h>
#include <unistd.h>

#include <array>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <condition_variable>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <functional>
#include <limits>
#include <map>
#include <memory>
#include <mutex>
#include <optional>
#include <stdexcept>
#include <string>

#include "mcap_writer_test_util.hpp"
#include "visio_schema/mcap/writer_endpoint.hpp"
#include "visio_schema/wire/control.hpp"
#include "visio_schema/wire/time.hpp"

namespace {
class Gate {
 public:
  void Block() {
    std::unique_lock<std::mutex> lock(mu_);
    entered_ = true;
    cv_.notify_all();
    cv_.wait(lock, [this] { return open_; });
  }
  bool Entered() {
    std::unique_lock<std::mutex> lock(mu_);
    return cv_.wait_for(lock, std::chrono::seconds(2),
                        [this] { return entered_; });
  }
  void Open() {
    std::lock_guard<std::mutex> lock(mu_);
    open_ = true;
    cv_.notify_all();
  }

 private:
  std::mutex mu_;
  std::condition_variable cv_;
  bool entered_ = false, open_ = false;
};

struct Release {
  Gate& gate;
  ~Release() {
    gate.Open();
  }  // declare after the endpoint: release before join
};

struct ClockTrace {
  std::array<std::uint64_t, 32> cpu{};
  std::size_t reads = 0;
  bool overflow = false, fail_end = false;
  Gate* gate = nullptr;
  bool phase_wall = false;    // deterministic rotation test only, not perf
  bool constructing = false;  // main thread only, cleared before Start
  std::atomic<std::uint64_t> wall_ns{0};
  std::size_t pause_read = std::numeric_limits<std::size_t>::max();
};
std::atomic<ClockTrace*> active_trace{nullptr};

// Publish before worker creation and retire only after endpoint Stop/destruct.
class TraceScope {
 public:
  explicit TraceScope(ClockTrace& trace)
      : previous_(active_trace.exchange(&trace)) {}
  ~TraceScope() { active_trace.store(previous_); }

 private:
  ClockTrace* previous_;
};
}  // namespace

extern "C" int clock_gettime(clockid_t clock, timespec* stamp) noexcept {
  using Clock = int (*)(clockid_t, timespec*);
  static const auto real =
      reinterpret_cast<Clock>(::dlsym(RTLD_NEXT, "clock_gettime"));
  if (!real) std::abort();
  const int result = real(clock, stamp);
  const int saved_errno = errno;
  auto* trace = active_trace.load();
  if (!trace || (clock != CLOCK_THREAD_CPUTIME_ID &&
                 !(trace->phase_wall && clock == CLOCK_MONOTONIC)))
    return result;
  char name[16]{};
  const bool writer =
      ::pthread_getname_np(::pthread_self(), name, sizeof(name)) == 0 &&
      std::strcmp(name, "mcap_wr") == 0;
  errno = saved_errno;
  if (trace->phase_wall && clock == CLOCK_MONOTONIC) {
    if (!writer && !trace->constructing) return result;
    const auto ns = trace->wall_ns.load();
    stamp->tv_sec = ns / 1'000'000'000;
    stamp->tv_nsec = ns % 1'000'000'000;
    return 0;
  }
  if (!writer) return result;
  const auto index = trace->reads++;
  if (index < trace->cpu.size()) {
    trace->cpu[index] = result == 0
                            ? static_cast<std::uint64_t>(stamp->tv_sec) *
                                  1'000'000'000 + stamp->tv_nsec
                            : 0;
  } else {
    trace->overflow = true;
  }
  if (trace->phase_wall && index == 6) trace->wall_ns.fetch_add(2);
  if (trace->phase_wall && index == 7) trace->wall_ns.fetch_add(20'000'000);
  if (trace->gate && index == trace->pause_read) trace->gate->Block();
  if (trace->fail_end && index % 2 == 1) {
    errno = EIO;
    return -1;
  }
  return result;
}

namespace {
using namespace visio_schema;
using namespace visio_schema::mcap;

class RefuseRoll final : public WriterStorage {
 public:
  std::unique_ptr<OutputFile> Create(const std::string& path,
                                     IoResult& result) override {
    if (creates_++ != 0) {
      result = {IoStep::open, ENOSPC, 0, false};
      return nullptr;
    }
    return inner_->Create(path, result);
  }
  IoResult SyncParent(const std::string& path) override {
    return inner_->SyncParent(path);
  }
  IoResult Remove(const std::string& path) override {
    return inner_->Remove(path);
  }
  IoResult Completed(const std::string& path,
                     const IoResult& result) override {
    if (before_complete) before_complete();
    return inner_->Completed(path, result);
  }
  std::function<void()> before_complete;

 private:
  unsigned creates_ = 0;  // constructor, then the single original writer
  std::shared_ptr<WriterStorage> inner_ = LocalWriterStorage();
};

class WriteWork : public testing::Test {
 protected:
  void SetUp() override {
    stem_ = "write_work_" + std::to_string(::getpid()) + "_" +
            testing::UnitTest::GetInstance()->current_test_info()->name();
    path_ = mcap_test::TempPath(stem_ + ".mcap");
  }
  void TearDown() override {
    if (HasFailure()) return;  // keep evidence for an unresolved test failure
    std::remove(path_.c_str());
    mcap_test::RemoveParts(stem_);
  }
  std::unique_ptr<McapWriterEndpoint> Open(
      bool continuation = false, std::uint64_t max_bytes = 0,
      std::shared_ptr<WriterStorage> storage = {}, bool wait_start = false) {
    std::optional<McapRotationPolicy> rotation;
    if (continuation) rotation.emplace();  // no video barrier for this IMU
    if (wait_start) {
      rotation->video_ids = {channel_.id};
      rotation->start_wait = std::chrono::milliseconds(20);
    }
    return std::make_unique<McapWriterEndpoint>(
        path_, resolve_, max_bytes, 0, transport::WritePolicy::lossless(),
        std::map<std::string, std::string>{}, false, 0, 0,
        std::optional<RecordingKey>{}, McapReadbackOptions{}, storage,
        std::chrono::milliseconds(0), rotation);
  }
  std::string stem_, path_;
  Channel channel_ = mcap_test::MakeChannel(kFirstDynamic, "/write/imu");
  StreamResolver resolve_ = [this](std::uint32_t id) -> const Channel* {
    return id == channel_.id ? &channel_ : nullptr;
  };
};

TEST_F(WriteWork, BothModesUseActualThreadCpu) {
  for (const bool continuation : {false, true}) {
    SCOPED_TRACE(continuation);
    ClockTrace trace;
    TraceScope scope(trace);
    auto writer = Open(continuation);
    std::uint64_t requested = 0;
    for (const auto* value : {"write-work-one", "write-work-two"}) {
      requested += std::strlen(value);
      writer->Send(mcap_test::Data(channel_.id, value));
    }
    writer->Start(nullptr, nullptr);
    writer->Stop();
    const auto memory = writer->memory_stats();
    ASSERT_TRUE(memory && memory->write);
    const auto& work = *memory->write;
    EXPECT_TRUE(work.valid);
    EXPECT_EQ(work.calls, 2u);
    EXPECT_EQ(work.requested_bytes, requested);
    EXPECT_EQ(work.completed_bytes, requested);
    EXPECT_EQ(work.in_flight, 0u);
    ASSERT_FALSE(trace.overflow);
    ASSERT_EQ(trace.reads, 8u);  // outer flush, two Writes, final Close
    EXPECT_EQ(work.cpu_ns,
              trace.cpu[3] - trace.cpu[2] + trace.cpu[5] - trace.cpu[4]);
    ASSERT_TRUE(memory->flush_due && memory->close);
    for (const auto* measured : {&*memory->flush_due, &*memory->close}) {
      EXPECT_TRUE(measured->valid);
      EXPECT_EQ(measured->calls, 1u);
      EXPECT_EQ(measured->in_flight, 0u);
      EXPECT_EQ(measured->requested_bytes, 0u);
      EXPECT_EQ(measured->completed_bytes, 0u);
    }
    EXPECT_EQ(memory->flush_due->cpu_ns, trace.cpu[1] - trace.cpu[0]);
    EXPECT_EQ(memory->close->cpu_ns, trace.cpu[7] - trace.cpu[6]);
    EXPECT_EQ(writer->stats().writes, 2u);  // legacy counter still independent
    const auto bytes = mcap_test::SlurpFile(path_);
    EXPECT_TRUE(mcap_test::EndsWithMcapMagic(bytes));
    EXPECT_NE(bytes.find("write-work-one"), std::string::npos);
    EXPECT_NE(bytes.find("write-work-two"), std::string::npos);
    if (HasFailure()) return;
  }
}

TEST_F(WriteWork, ClockFailureKeepsActualWrite) {
  ClockTrace trace;
  trace.fail_end = true;
  TraceScope scope(trace);
  auto writer = Open();
  const std::string payload = "write-work-clock-failure";
  writer->Send(mcap_test::Data(channel_.id, payload));
  writer->Start(nullptr, nullptr);
  writer->Stop();
  const auto memory = writer->memory_stats();
  ASSERT_TRUE(memory && memory->write);
  const auto& work = *memory->write;
  EXPECT_FALSE(work.valid);
  EXPECT_EQ(work.calls, 1u);
  EXPECT_EQ(work.requested_bytes, payload.size());
  EXPECT_EQ(work.completed_bytes, payload.size());
  EXPECT_EQ(work.wall_ns, 0u);  // unknown, not a measured zero
  EXPECT_EQ(work.cpu_ns, 0u);
  EXPECT_EQ(writer->stats().writes, 1u);
  EXPECT_FALSE(writer->write_failed());
  EXPECT_EQ(trace.reads, 6u);
  ASSERT_TRUE(memory->flush_due && memory->close);
  for (const auto* measured : {&*memory->flush_due, &*memory->close}) {
    EXPECT_FALSE(measured->valid);
    EXPECT_EQ(measured->calls, 1u);
    EXPECT_EQ(measured->requested_bytes, 0u);
    EXPECT_EQ(measured->completed_bytes, 0u);
    EXPECT_EQ(measured->cpu_ns, 0u);
    EXPECT_EQ(measured->wall_ns, 0u);
  }
  const auto bytes = mcap_test::SlurpFile(path_);
  EXPECT_TRUE(mcap_test::EndsWithMcapMagic(bytes));
  EXPECT_NE(bytes.find(payload), std::string::npos);
}

TEST_F(WriteWork, ThrowingCallIsMergedOnce) {
  ClockTrace trace;
  TraceScope scope(trace);
  auto writer = Open(false, 1, std::make_shared<RefuseRoll>());
  writer->Send(mcap_test::Data(channel_.id, "first"));
  writer->Send(mcap_test::Data(channel_.id, "second"));
  writer->Start(nullptr, nullptr);
  writer->Stop();
  EXPECT_TRUE(writer->write_failed());
  const auto memory = writer->memory_stats();
  ASSERT_TRUE(memory && memory->write);
  const auto& work = *memory->write;
  EXPECT_TRUE(work.valid);
  EXPECT_EQ(work.in_flight, 0u);
  EXPECT_EQ(work.calls, 2u);
  EXPECT_EQ(work.requested_bytes, 11u);
  EXPECT_EQ(work.completed_bytes, 5u);  // only the normally returned input
  EXPECT_EQ(writer->stats().writes, 1u);  // legacy excludes the throwing call
  ASSERT_FALSE(trace.overflow);
  ASSERT_EQ(trace.reads, 8u);
  EXPECT_EQ(work.cpu_ns,
            trace.cpu[3] - trace.cpu[2] + trace.cpu[5] - trace.cpu[4]);
  ASSERT_TRUE(memory->flush_due && memory->close);
  EXPECT_EQ(memory->flush_due->calls, 1u);
  EXPECT_EQ(memory->close->calls, 1u);
}
TEST_F(WriteWork, EmptyTimedFlushIsUnknown) {
  Gate gate;
  ClockTrace trace;
  trace.gate = &gate;
  trace.pause_read = 0;
  TraceScope scope(trace);
  auto writer = Open(true, 0, {}, true);
  Release release{gate};
  writer->Start(nullptr, nullptr);  // no input: wake solely on start deadline
  ASSERT_TRUE(gate.Entered());
  const auto pending = writer->memory_stats();
  ASSERT_TRUE(pending);
  EXPECT_EQ(pending->batch_payload_bytes, 0u);
  EXPECT_TRUE(pending->write);
  EXPECT_FALSE(pending->flush_due);
  EXPECT_FALSE(pending->close);
  gate.Open();
  writer->Stop();
  const auto done = writer->memory_stats();
  ASSERT_TRUE(done && done->flush_due && done->close);
  EXPECT_TRUE(done->flush_due->valid);
  EXPECT_EQ(done->flush_due->calls, 1u);
  EXPECT_EQ(done->close->calls, 1u);
  EXPECT_EQ(writer->stats().writes, 0u);
  ASSERT_TRUE(done->write);
  EXPECT_EQ(done->write->calls, 0u);
  EXPECT_EQ(writer->start_status(), McapWriter::StartStatus::TimedOut);
  EXPECT_FALSE(writer->write_failed());
}

TEST_F(WriteWork, PendingCloseIsUnknown) {
  Gate gate;
  auto storage = std::make_shared<RefuseRoll>();
  storage->before_complete = [&] { gate.Block(); };
  auto writer = Open(false, 0, storage);
  Release release{gate};
  EXPECT_FALSE(writer->StopFor(std::chrono::milliseconds(0)));
  ASSERT_TRUE(gate.Entered());
  const auto pending = writer->memory_stats();
  ASSERT_TRUE(pending && pending->flush_due);
  EXPECT_EQ(pending->flush_due->calls, 0u);  // empty Stop skips outer flush
  EXPECT_FALSE(pending->close);
  EXPECT_FALSE(writer->finalized());
  gate.Open();
  writer->Stop();
  const auto done = writer->memory_stats();
  ASSERT_TRUE(done && done->close);
  EXPECT_TRUE(done->close->valid);
  EXPECT_EQ(done->close->calls, 1u);
  EXPECT_EQ(done->close->requested_bytes, 0u);
  EXPECT_EQ(done->close->completed_bytes, 0u);
  writer->Stop();
  EXPECT_EQ(writer->memory_stats()->close->calls, 1u);
  EXPECT_TRUE(mcap_test::EndsWithMcapMagic(mcap_test::SlurpFile(path_)));
}

TEST_F(WriteWork, ThrowingCloseIsMergedOnce) {
  auto storage = std::make_shared<RefuseRoll>();
  storage->before_complete = [] { throw std::runtime_error("close"); };
  auto writer = Open(false, 0, storage);
  writer->Stop();  // Stop before Start still uses the original close owner
  EXPECT_TRUE(writer->write_failed());
  EXPECT_TRUE(writer->finalized());
  const auto memory = writer->memory_stats();
  ASSERT_TRUE(memory && memory->close && memory->flush_due);
  EXPECT_TRUE(memory->close->valid);
  EXPECT_EQ(memory->close->calls, 1u);
  EXPECT_EQ(memory->close->in_flight, 0u);
  EXPECT_EQ(memory->flush_due->calls, 0u);
  writer->Stop();
  EXPECT_EQ(writer->memory_stats()->close->calls, 1u);
}
TEST_F(WriteWork, ThrowingOuterFlushIsMergedOnce) {
  Gate gate;
  ClockTrace trace;
  timespec now{};
  ASSERT_EQ(::clock_gettime(CLOCK_MONOTONIC, &now), 0);
  trace.wall_ns = std::uint64_t(now.tv_sec) * 1'000'000'000 + now.tv_nsec;
  trace.phase_wall = true;
  trace.gate = &gate;
  trace.pause_read = 8;  // second outer FlushDue, after all three Writes
  TraceScope scope(trace);
  std::array<Channel, 2> channels{
      channel_, mcap_test::MakeChannel(channel_.id + 1, "/write/peer")};
  McapRotationPolicy rotation;
  for (auto& channel : channels) {
    channel.schema_name = kCompressedVideoSchema;
    rotation.video_ids.push_back(channel.id);
  }
  rotation.idr_wait = std::chrono::milliseconds(0);
  rotation.max_wait = std::chrono::milliseconds(20);
  unsigned completions = 0;
  auto storage = std::make_shared<RefuseRoll>();
  storage->before_complete = [&] {
    ++completions;
    EXPECT_EQ(trace.reads, 9u);  // inside outer flush, after its CPU begin
    throw std::runtime_error("outer flush");
  };
  auto resolve = [&](std::uint32_t id) -> const Channel* {
    for (const auto& channel : channels)
      if (channel.id == id) return &channel;
    return nullptr;
  };
  trace.constructing = true;
  auto writer = std::make_unique<McapWriterEndpoint>(
      path_, resolve, 0, 1e-9, transport::WritePolicy::lossless(),
      std::map<std::string, std::string>{}, true, 0, 0,
      std::optional<RecordingKey>{}, McapReadbackOptions{}, storage,
      std::chrono::milliseconds(0), rotation);
  trace.constructing = false;  // Gate/ASSERT deadlines retain real time
  Release release{gate};
  writer->ArmStart({1, 1, 1});
  for (unsigned i = 0; i < 3; ++i) {
    auto message = mcap_test::Data(channels[i % 2].id, "idr");
    message.keyframe = true;
    message.sync_point = {1, 1, i == 2 ? 2u : 1u};
    SetTimestampNs(&message.timestamp, i == 2 ? 66'006'600 : 33'003'300);
    writer->Send(message);
  }
  writer->Start(nullptr, nullptr);
  ASSERT_TRUE(gate.Entered());
  const auto pending = writer->memory_stats();
  ASSERT_TRUE(pending && pending->write);
  EXPECT_EQ(pending->write->calls, 3u);
  EXPECT_FALSE(pending->flush_due);
  gate.Open();
  writer->Stop();
  EXPECT_TRUE(writer->write_failed());
  EXPECT_EQ(completions, 1u);
  const auto done = writer->memory_stats();
  ASSERT_TRUE(done && done->flush_due && done->write && done->close);
  EXPECT_EQ(done->flush_due->calls, 2u);
  EXPECT_TRUE(done->flush_due->valid);
  EXPECT_EQ(done->write->completed_bytes, 9u);  // all Writes returned normally
  EXPECT_EQ(writer->stats().writes, 3u);
  EXPECT_EQ(writer->stats().video_frames, 2u);  // third was still staged
  EXPECT_EQ(done->close->calls, 1u);
  ASSERT_FALSE(trace.overflow);
  ASSERT_EQ(trace.reads, 12u);
  EXPECT_EQ(done->flush_due->cpu_ns,
            trace.cpu[1] - trace.cpu[0] + trace.cpu[9] - trace.cpu[8]);
  EXPECT_EQ(done->write->cpu_ns, trace.cpu[3] - trace.cpu[2] + trace.cpu[5] -
                                     trace.cpu[4] + trace.cpu[7] -
                                     trace.cpu[6]);
  EXPECT_EQ(done->close->cpu_ns, trace.cpu[11] - trace.cpu[10]);
}
}  // namespace
