// Writer behavior through real storage, without library profiling hooks.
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
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <functional>
#include <map>
#include <memory>
#include <mutex>
#include <optional>
#include <stdexcept>
#include <string>
#include <thread>

#include "mcap_arena_boundary.hpp"
#include "mcap_writer_test_util.hpp"
#include "visio_schema/mcap/writer_endpoint.hpp"
#include "visio_schema/wire/control.hpp"
#include "visio_schema/wire/time.hpp"

namespace {
using namespace visio_schema;
using namespace visio_schema::mcap;

struct WriterClock {
  std::atomic<McapWriterEndpoint*> writer{nullptr};
  std::atomic<bool> constructing{true};
};
std::atomic<WriterClock*> active_clock{nullptr};

struct ClockScope {
  explicit ClockScope(WriterClock& clock) { active_clock.store(&clock); }
  ~ClockScope() { active_clock.store(nullptr); }
};
}  // namespace

extern "C" int clock_gettime(clockid_t clock, timespec* stamp) noexcept {
  using Clock = int (*)(clockid_t, timespec*);
  static const auto real =
      reinterpret_cast<Clock>(::dlsym(RTLD_NEXT, "clock_gettime"));
  if (!real) std::abort();
  const int result = real(clock, stamp);
  const int saved_errno = errno;
  auto* control = active_clock.load();
  if (!control || clock != CLOCK_MONOTONIC) return result;
  char name[16]{};
  const bool writer_thread =
      ::pthread_getname_np(::pthread_self(), name, sizeof(name)) == 0 &&
      std::strcmp(name, "mcap_wr") == 0;
  errno = saved_errno;
  if (!writer_thread && !control->constructing.load()) return result;
  std::uint64_t ns = 0;
  if (auto* writer = control->writer.load()) {
    const auto writes = writer->stats().writes;
    // Advance rotation only after each preceding write has returned.
    if (writes == 2) ns = 2;
    if (writes >= 3) ns = 20'000'002;
  }
  stamp->tv_sec = ns / 1'000'000'000;
  stamp->tv_nsec = ns % 1'000'000'000;
  return 0;
}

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

TEST_F(WriteWork, PacingCountsStorageDelay) {
  using namespace std::chrono_literals;
  auto storage = std::make_shared<mcap_arena_test::Storage>();
  McapWriterEndpoint writer(path_, resolve_, 0, 0,
                            transport::WritePolicy::lossless(), {}, false,
                            0, 0, mcap_test::TestKey(7), {}, storage, 0ms,
                            std::nullopt, {10ms, 1024 * 1024});
  storage->append.Arm();
  writer.Start(nullptr, nullptr);
  writer.Send(mcap_test::Data(channel_.id, std::string(800 * 1024, 'x')));
  EXPECT_TRUE(storage->append.WaitEntered());
  std::this_thread::sleep_for(80ms);
  storage->append.Release();
  ASSERT_TRUE(writer.StopFor(2s));
  const auto stats = writer.stats();
  EXPECT_EQ(stats.slow_writes, 1u);
  EXPECT_GE(stats.max_block_ns, 80'000'000u);
  EXPECT_EQ(stats.blocked_ns, stats.max_block_ns);
}

TEST_F(WriteWork, LateFrameKeepsAlignedCut) {
  using namespace std::chrono_literals;
  auto left = mcap_test::MakeChannel(kFirstDynamic, "/left");
  auto right = mcap_test::MakeChannel(kFirstDynamic + 1, "/right");
  left.schema_name = right.schema_name = kCompressedVideoSchema;
  const auto resolve = [&](std::uint32_t id) {
    return id == left.id ? &left : &right;
  };
  McapRotationPolicy rotation;
  rotation.video_ids = {left.id, right.id};
  const auto key = mcap_test::TestKey(7);
  McapWriterEndpoint writer(path_, resolve, 720 * 1024, 0,
                            transport::WritePolicy::lossless(), {}, true,
                            0, 0, key, {}, {}, 0ms, rotation,
                            {5s, 4 * 1024 * 1024});
  const auto send = [&](const Channel& eye, unsigned frame, int kib) {
    auto msg = mcap_test::Data(eye.id, std::string(kib * 1024, 'x'));
    msg.keyframe = frame != 2;
    msg.sync_point = {1, 1, frame};
    SetTimestampNs(&msg.timestamp, frame * 33'000'000LL);
    writer.Send(msg);
  };
  send(left, 1, 360);
  send(right, 1, 360);
  send(left, 3, 1);
  // The late right P-frame flushes a full old chunk while the left IDR
  // waits. Pacing here would expire the 100 ms cut before the right IDR.
  send(right, 2, 64);
  send(right, 3, 1);
  writer.Start(nullptr, nullptr);
  const auto deadline = std::chrono::steady_clock::now() + 2s;
  while (writer.pending_bytes() &&
         std::chrono::steady_clock::now() < deadline)
    std::this_thread::sleep_for(1ms);
  EXPECT_EQ(writer.pending_bytes(), 0u);
  writer.Stop();
  EXPECT_EQ(writer.stats().rotation.aligned, 1u);
  EXPECT_EQ(writer.stats().rotation.cancelled, 0u);
  EXPECT_EQ(writer.stats().video_frames, 5u);
  ASSERT_EQ(mcap_test::PartCount(stem_), 2);
  for (int part : {0, 1})
    EXPECT_TRUE(mcap_test::PartIsWhole(mcap_test::PartPath(stem_, part), key));
}

TEST_F(WriteWork, BothModesKeepPayload) {
  for (const bool continuation : {false, true}) {
    SCOPED_TRACE(continuation);
    auto writer = Open(continuation);
    for (const auto *value : {"write-work-one", "write-work-two"})
      writer->Send(mcap_test::Data(channel_.id, value));
    writer->Start(nullptr, nullptr);
    writer->Stop();
    const auto memory = writer->memory_stats();
    ASSERT_TRUE(memory);
    EXPECT_EQ(memory->queued_payload_bytes, 0u);
    EXPECT_EQ(memory->batch_payload_bytes, 0u);
    EXPECT_EQ(writer->stats().writes, 2u);
    const auto bytes = mcap_test::SlurpFile(path_);
    EXPECT_TRUE(mcap_test::EndsWithMcapMagic(bytes));
    EXPECT_NE(bytes.find("write-work-one"), std::string::npos);
    EXPECT_NE(bytes.find("write-work-two"), std::string::npos);
    if (HasFailure()) return;
  }
}

TEST_F(WriteWork, WritesKeepLegacyCounters) {
  auto writer = Open();
  const std::string payload = "write-work-payload";
  writer->Send(mcap_test::Data(channel_.id, payload));
  writer->Start(nullptr, nullptr);
  writer->Stop();
  EXPECT_EQ(writer->stats().writes, 1u);
  EXPECT_FALSE(writer->write_failed());
  const auto bytes = mcap_test::SlurpFile(path_);
  EXPECT_TRUE(mcap_test::EndsWithMcapMagic(bytes));
  EXPECT_NE(bytes.find(payload), std::string::npos);
}

TEST_F(WriteWork, ThrowingWriteKeepsPriorPayload) {
  auto writer = Open(false, 1, std::make_shared<RefuseRoll>());
  writer->Send(mcap_test::Data(channel_.id, "first"));
  writer->Send(mcap_test::Data(channel_.id, "second"));
  writer->Start(nullptr, nullptr);
  writer->Stop();
  EXPECT_TRUE(writer->write_failed());
  EXPECT_EQ(writer->stats().writes, 1u);
  EXPECT_EQ(writer->stats().dropped, 1u);
  EXPECT_EQ(writer->pending_bytes(), 0u);
  const auto bytes = mcap_test::SlurpFile(mcap_test::PartPath(stem_, 0));
  EXPECT_TRUE(mcap_test::EndsWithMcapMagic(bytes));
  EXPECT_NE(bytes.find("first"), std::string::npos);
  EXPECT_EQ(bytes.find("second"), std::string::npos);
}

TEST_F(WriteWork, EmptyStartStillTimesOut) {
  auto writer = Open(true, 0, {}, true);
  writer->Start(nullptr, nullptr);
  EXPECT_FALSE(writer->WaitForStart(std::chrono::seconds(2)));
  writer->Stop();
  EXPECT_EQ(writer->stats().writes, 0u);
  EXPECT_EQ(writer->start_status(), McapWriter::StartStatus::TimedOut);
  EXPECT_FALSE(writer->write_failed());
}

TEST_F(WriteWork, PendingCloseRetainsOwner) {
  Gate gate;
  unsigned completions = 0;
  auto storage = std::make_shared<RefuseRoll>();
  storage->before_complete = [&] {
    ++completions;
    gate.Block();
  };
  auto writer = Open(false, 0, storage);
  Release release{gate};
  EXPECT_FALSE(writer->StopFor(std::chrono::milliseconds(0)));
  ASSERT_TRUE(gate.Entered());
  EXPECT_FALSE(writer->finalized());
  gate.Open();
  writer->Stop();
  EXPECT_TRUE(writer->finalized());
  writer->Stop();
  EXPECT_EQ(completions, 1u);
  EXPECT_TRUE(mcap_test::EndsWithMcapMagic(mcap_test::SlurpFile(path_)));
}

TEST_F(WriteWork, ThrowingCloseFinishesOnce) {
  unsigned completions = 0;
  auto storage = std::make_shared<RefuseRoll>();
  storage->before_complete = [&] {
    ++completions;
    throw std::runtime_error("close");
  };
  auto writer = Open(false, 0, storage);
  writer->Stop();
  EXPECT_TRUE(writer->write_failed());
  EXPECT_TRUE(writer->finalized());
  writer->Stop();
  EXPECT_EQ(completions, 1u);
}

TEST_F(WriteWork, OuterFlushPreservesFailure) {
  WriterClock clock;
  ClockScope clock_scope{clock};
  Gate gate;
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
    gate.Block();
    throw std::runtime_error("outer flush");
  };
  auto resolve = [&](std::uint32_t id) -> const Channel * {
    for (const auto& channel : channels)
      if (channel.id == id)
        return &channel;
    return nullptr;
  };
  auto writer = std::make_unique<McapWriterEndpoint>(
      path_, resolve, 0, 1e-9, transport::WritePolicy::lossless(),
      std::map<std::string, std::string>{}, true, 0, 0,
      std::optional<RecordingKey>{}, McapReadbackOptions{}, storage,
      std::chrono::milliseconds(0), rotation);
  Release release{gate};
  writer->ArmStart({1, 1, 1});
  clock.writer.store(writer.get());
  clock.constructing.store(false);
  for (unsigned i = 0; i < 3; ++i) {
    auto message = mcap_test::Data(channels[i % 2].id, "idr");
    message.keyframe = true;
    message.sync_point = {1, 1, i == 2 ? 2u : 1u};
    SetTimestampNs(&message.timestamp, i == 2 ? 66'006'600 : 33'003'300);
    writer->Send(message);
  }
  writer->Start(nullptr, nullptr);
  ASSERT_TRUE(gate.Entered());
  EXPECT_EQ(writer->stats().writes, 3u);
  gate.Open();
  writer->Stop();
  EXPECT_TRUE(writer->write_failed());
  EXPECT_EQ(completions, 1u);
  EXPECT_EQ(writer->stats().video_frames, 2u);
  EXPECT_EQ(writer->pending_bytes(), 0u);
}
}  // namespace
