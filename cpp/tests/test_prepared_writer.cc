// Prepared startup uses the real queue, writer and gated local storage.
#include <dlfcn.h>
#include <gtest/gtest.h>
#include <pthread.h>
#include <unistd.h>

#include <array>
#include <cerrno>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <future>
#include <map>
#include <memory>
#include <optional>
#include <stdexcept>
#include <string>
#include <system_error>
#include <thread>

#include "mcap_arena_boundary.hpp"
#include "mcap_writer_test_util.hpp"
#include "visio_schema/mcap/writer_endpoint.hpp"
#include "visio_schema/wire/control.hpp"
#include "visio_schema/wire/time.hpp"

namespace {
struct CreateFault;
thread_local CreateFault* create_fault = nullptr;

// The caller's next create fails; other threads never inherit this scope.
struct CreateFault {
  CreateFault() : previous(create_fault) { create_fault = this; }
  ~CreateFault() { create_fault = previous; }
  CreateFault(const CreateFault&) = delete;
  CreateFault& operator=(const CreateFault&) = delete;

  CreateFault* previous;
  unsigned attempts = 0, failures = 0;
};
}  // namespace

// Interpose the symbol itself: libstdc++ calls it through a shared library.
// --wrap only rewrites references resolved by this executable's linker.
extern "C" int pthread_create(pthread_t* thread, const pthread_attr_t* attr,
                              void* (*entry)(void*), void* argument) noexcept {
  if (create_fault) {
    ++create_fault->attempts;
    if (create_fault->failures == 0) {
      ++create_fault->failures;
      return EAGAIN;
    }
  }
  static const auto real = reinterpret_cast<decltype(&::pthread_create)>(
      ::dlsym(RTLD_NEXT, "pthread_create"));
  if (!real) std::abort();  // Missing forwarding must fail visibly.
  return real(thread, attr, entry, argument);
}

namespace {
using namespace std::chrono_literals;
using namespace visio_schema;
using namespace visio_schema::mcap;
using mcap_arena_test::Storage;
using mcap_test::Data;
using mcap_test::SlurpFile;
using Point = wire::SyncPoint;

// One competing caller; exceptions still join the other before unwinding.
template <typename First, typename Second>
void Race(First first, Second second) {
  std::promise<void> release;
  auto ready = release.get_future();
  auto worker = std::async(std::launch::async, [&] {
    ready.wait();
    second();
  });
  release.set_value();
  first();
  worker.get();
}

class PreparedWriter : public testing::Test {
 protected:
  void SetUp() override {
    path_ = mcap_test::TempPath(
        "prepared_writer_" + std::to_string(::getpid()) + "_" +
        testing::UnitTest::GetInstance()->current_test_info()->name() +
        ".mcap");
  }
  void TearDown() override {
    // Always release before the endpoint destructor can wait on its worker.
    storage_->append.Release();
    writer_.reset();
    std::remove(path_.c_str());
  }
  void Open(bool video = true, McapWritePacing pacing = {}) {
    writer_.reset();
    McapRotationPolicy rotation;
    rotation.start_wait = 20ms;
    for (std::size_t i = 0; i < channels_.size(); ++i) {
      channels_[i] = mcap_test::MakeChannel(kFirstDynamic + i,
                                            "/prepared/" + std::to_string(i));
      if (video) {
        channels_[i].schema_name = kCompressedVideoSchema;
        rotation.video_ids.push_back(channels_[i].id);
      }
    }
    writer_ = std::make_unique<McapWriterEndpoint>(
        path_, resolve_, 0, 0, transport::WritePolicy::lossless(),
        std::map<std::string, std::string>{}, true, 0, 0,
        pacing.backlog_bytes ? std::optional{mcap_test::TestKey(7)}
                             : std::nullopt,
        McapReadbackOptions{}, storage_, 0ms, rotation, pacing);
  }
  void StartBurst() {
    Open(false, {5s, 1024 * 1024});
    writer_->PrepareStart();
    writer_->Send(Data(kFirstDynamic, std::string(800 * 1024, 'x')));
    writer_->ActivatePrepared();
    // Observe the first real slice with the remainder still pending.
    const auto deadline = std::chrono::steady_clock::now() + 2s;
    while (std::filesystem::file_size(path_) < 64 * 1024 &&
           std::chrono::steady_clock::now() < deadline)
      std::this_thread::sleep_for(1ms);
    ASSERT_GE(std::filesystem::file_size(path_), 64u * 1024);
    writer_->Send(Data(kFirstDynamic, "first-tail"));
    std::this_thread::sleep_for(100ms);
    ASSERT_EQ(writer_->stats().writes, 0u);
  }
  void ExpectDrained() {
    // Stop would also wake the writer, so require progress before Stop.
    const auto deadline = std::chrono::steady_clock::now() + 2s;
    while (writer_->pending_bytes() &&
           std::chrono::steady_clock::now() < deadline)
      std::this_thread::sleep_for(1ms);
    EXPECT_EQ(writer_->pending_bytes(), 0u);
    ASSERT_TRUE(writer_->StopFor(2s));
    EXPECT_EQ(writer_->stats().writes, 3u);
    EXPECT_EQ(writer_->stats().dropped, 0u);
    const auto bytes =
        mcap_test::DecryptPart(SlurpFile(path_), mcap_test::TestKey(7));
    EXPECT_TRUE(mcap_test::EndsWithMcapMagic(bytes));
    EXPECT_NE(bytes.find(std::string(800 * 1024, 'x')), std::string::npos);
    EXPECT_NE(bytes.find("first-tail"), std::string::npos);
    EXPECT_NE(bytes.find("last-tail"), std::string::npos);
  }
  void Pair(Point point, const char* left = "exact-left",
            const char* right = "exact-right") {
    for (std::size_t i = 0; i < channels_.size(); ++i) {
      auto message = Data(channels_[i].id, i ? right : left);
      message.keyframe = true;
      message.sync_point = point;
      SetTimestampNs(
          &message.timestamp,
          1'000'000'000 + point.frame_index * 33'003'300 + i * 10'000);
      writer_->Send(message);
    }
  }
  void ExpectData(const std::string& payload) {
    const auto bytes = SlurpFile(path_);
    EXPECT_TRUE(mcap_test::EndsWithMcapMagic(bytes));
    EXPECT_NE(bytes.find(payload), std::string::npos);
  }
  void FailPrepare() {
    try {
      writer_->PrepareStart();
      FAIL() << "PrepareStart did not throw";
    } catch (const std::system_error& error) {
      EXPECT_EQ(error.code().value(), EAGAIN);
    }
  }
  const Point target_{42, 7, 5};
  std::string path_;
  std::array<Channel, 2> channels_;
  StreamResolver resolve_ = [this](std::uint32_t id) -> const Channel* {
    for (const auto& channel : channels_)
      if (channel.id == id) return &channel;
    return nullptr;
  };
  std::shared_ptr<Storage> storage_ = std::make_shared<Storage>();
  std::unique_ptr<McapWriterEndpoint> writer_;
};

TEST_F(PreparedWriter, DrainWakesAndAcceptsTail) {
  for (int take = 0; take < 2; ++take) {
    ASSERT_NO_FATAL_FAILURE(StartBurst());
    writer_->BeginDrain();
    writer_->Send(Data(kFirstDynamic, "last-tail"));
    ASSERT_NO_FATAL_FAILURE(ExpectDrained());
    const auto stats = writer_->stats();
    EXPECT_EQ(stats.slow_writes, 0u);
    EXPECT_LT(stats.max_block_ns, 100'000'000u);
    EXPECT_LT(stats.blocked_ns, 100'000'000u);
  }
}

TEST_F(PreparedWriter, StartPairBypassesPacing) {
  Open(true, {5s, 4 * 1024 * 1024});
  writer_->PrepareStart();
  writer_->ArmStart(target_, 1s);
  Pair(target_, std::string(800 * 1024, 'x').c_str());
  writer_->ActivatePrepared();
  ASSERT_TRUE(writer_->WaitForStart(2s));
  EXPECT_TRUE(writer_->StopFor(2s));
  EXPECT_EQ(writer_->stats().video_frames, 2u);
}

TEST_F(PreparedWriter, BacklogWakesNonemptyQueue) {
  ASSERT_NO_FATAL_FAILURE(StartBurst());
  // Only the sum of the in-flight and queued payload crosses 1 MiB.
  writer_->Send(Data(kFirstDynamic, std::string(256 * 1024, 'y') +
                                       "last-tail"));
  ExpectDrained();
}

TEST_F(PreparedWriter, StopInterruptsPacing) {
  ASSERT_NO_FATAL_FAILURE(StartBurst());
  ASSERT_TRUE(writer_->StopFor(2s));
  EXPECT_EQ(writer_->stats().writes, 2u);
  EXPECT_TRUE(mcap_test::PartIsWhole(path_, mcap_test::TestKey(7)));
}

TEST_F(PreparedWriter, QueuesUntilActivation) {
  Open();
  writer_->PrepareStart();
  Pair({42, 7, 0}, "old-left", "old-right");
  Pair(target_);
  // The constructor's 20ms budget passes while queued traffic wakes the cv.
  EXPECT_FALSE(writer_->WaitForStart(60ms));
  EXPECT_EQ(writer_->start_status(), McapWriter::StartStatus::Waiting);
  EXPECT_EQ(writer_->stats().writes, 0u);
  EXPECT_EQ(writer_->pending_frames(), 4u);
  writer_->ArmStart(target_, 2s);
  writer_->ActivatePrepared();
  ASSERT_TRUE(writer_->WaitForStart(2s));
  writer_->Stop();
  EXPECT_EQ(writer_->stats().video_frames, 2u);
  EXPECT_EQ(writer_->stats().rotation.startup_dropped, 2u);
  const auto bytes = SlurpFile(path_);
  EXPECT_EQ(bytes.find("old-left"), std::string::npos);
  EXPECT_EQ(bytes.find("old-right"), std::string::npos);
  EXPECT_NE(bytes.find("visio.sync.start"), std::string::npos);
  ExpectData("exact-left");
  ExpectData("exact-right");
}

TEST_F(PreparedWriter, EmptyTrafficStillTimesOut) {
  Open();
  writer_->PrepareStart();
  EXPECT_FALSE(writer_->WaitForStart(60ms));
  ASSERT_EQ(writer_->start_status(), McapWriter::StartStatus::Waiting);
  writer_->ArmStart(target_, 20ms);
  writer_->ActivatePrepared();
  EXPECT_FALSE(writer_->WaitForStart(2s));
  EXPECT_EQ(writer_->start_status(), McapWriter::StartStatus::TimedOut);
  writer_->Stop();
  EXPECT_EQ(writer_->stats().writes, 0u);
}

TEST_F(PreparedWriter, NoVideoStillDrains) {
  Open(false);
  writer_->PrepareStart();
  writer_->Send(Data(kFirstDynamic, "prepared-imu"));
  writer_->ActivatePrepared();
  writer_->Stop();
  EXPECT_EQ(writer_->stats().writes, 1u);
  EXPECT_EQ(writer_->pending_bytes(), 0u);
  ExpectData("prepared-imu");
}

TEST_F(PreparedWriter, StopReleasesDeferredWorker) {
  Open(false);
  writer_->PrepareStart();
  writer_->Send(Data(kFirstDynamic, "stopped-imu"));
  ASSERT_TRUE(writer_->StopFor(2s));
  ASSERT_TRUE(writer_->finalized());
  writer_->Start(nullptr, nullptr);
  writer_->PrepareStart();
  writer_->ActivatePrepared();
  writer_->Send(Data(kFirstDynamic, "late-imu"));
  EXPECT_THROW(writer_->ArmStart(target_), std::logic_error);
  EXPECT_TRUE(writer_->StopFor(0ms));
  EXPECT_EQ(writer_->pending_bytes(), 0u);
  EXPECT_EQ(writer_->stats().writes, 1u);
  EXPECT_EQ(SlurpFile(path_).find("late-imu"), std::string::npos);
  ExpectData("stopped-imu");
}

TEST_F(PreparedWriter, TimedStopRetainsOwner) {
  Open(false);
  writer_->PrepareStart();
  writer_->Send(Data(kFirstDynamic, "held-imu"));
  storage_->append.Arm();
  EXPECT_FALSE(writer_->StopFor(0ms));
  ASSERT_TRUE(storage_->append.WaitEntered());
  EXPECT_FALSE(writer_->finalized());
  EXPECT_FALSE(writer_->StopFor(0ms));
  auto payload = std::make_shared<const std::string>(512u << 10, 'x');
  std::weak_ptr<const std::string> weak = payload;
  auto late = Data(kFirstDynamic, {});
  late.payload = wire::Payload(std::move(payload));
  writer_->Send(late);
  late.payload = wire::Payload{};
  EXPECT_TRUE(weak.expired());
  writer_->ActivatePrepared();
  storage_->append.Release();
  ASSERT_TRUE(writer_->StopFor(2s));
  EXPECT_TRUE(writer_->finalized());
  EXPECT_EQ(writer_->stats().writes, 1u);
  ExpectData("held-imu");
}

TEST_F(PreparedWriter, ArmAfterActivationIsRejected) {
  Open();
  writer_->PrepareStart();
  writer_->ArmStart(target_, 2s);
  writer_->ActivatePrepared();
  EXPECT_THROW(writer_->ArmStart({42, 7, 30}), std::logic_error);
  Pair(target_);
  ASSERT_TRUE(writer_->WaitForStart(2s));
  writer_->Stop();
  EXPECT_EQ(writer_->stats().video_frames, 2u);
}

TEST_F(PreparedWriter, PrepareCannotPauseRunning) {
  Open(false);
  writer_->Start(nullptr, nullptr);
  EXPECT_THROW(writer_->PrepareStart(), std::logic_error);
  writer_->Send(Data(kFirstDynamic, "running-imu"));
  writer_->Stop();
  EXPECT_EQ(writer_->stats().writes, 1u);
  ExpectData("running-imu");
}

TEST_F(PreparedWriter, StartDoesNotReleasePrepared) {
  Open();
  writer_->PrepareStart();
  writer_->Start(nullptr, nullptr);
  Pair(target_);
  EXPECT_FALSE(writer_->WaitForStart(60ms));
  EXPECT_EQ(writer_->start_status(), McapWriter::StartStatus::Waiting);
  writer_->ArmStart(target_, 2s);
  writer_->ActivatePrepared();
  ASSERT_TRUE(writer_->WaitForStart(2s));
  writer_->Stop();
  EXPECT_EQ(writer_->stats().video_frames, 2u);
}

TEST_F(PreparedWriter, DefaultStartStillDrains) {
  Open(false);
  writer_->Send(Data(kFirstDynamic, "default-imu"));
  writer_->Start(nullptr, nullptr);
  writer_->Stop();
  EXPECT_EQ(writer_->stats().writes, 1u);
  ExpectData("default-imu");
}

TEST_F(PreparedWriter, DefaultStartKeepsTimeout) {
  Open();
  writer_->Start(nullptr, nullptr);
  EXPECT_FALSE(writer_->WaitForStart(2s));
  EXPECT_EQ(writer_->start_status(), McapWriter::StartStatus::TimedOut);
  writer_->Stop();
}

TEST_F(PreparedWriter, ArmBeforeStartStillWorks) {
  Open();
  writer_->ArmStart(target_, 2s);
  writer_->Start(nullptr, nullptr);
  EXPECT_THROW(writer_->ArmStart(target_), std::logic_error);
  Pair(target_);
  ASSERT_TRUE(writer_->WaitForStart(2s));
  writer_->Stop();
  EXPECT_EQ(writer_->stats().video_frames, 2u);
}

TEST_F(PreparedWriter, ThreadFailureAllowsStart) {
  Open(false);
  CreateFault fault;
  FailPrepare();
  ASSERT_EQ(fault.attempts, 1u);
  ASSERT_EQ(fault.failures, 1u);
  // Cross the real MCAP chunk threshold before Stop can flush the file.
  const auto payload = "after-failed-prepare" + std::string(1u << 20, 'x');
  writer_->Send(Data(kFirstDynamic, payload));
  storage_->append.Arm();
  writer_->Start(nullptr, nullptr);
  ASSERT_TRUE(storage_->append.WaitEntered());
  storage_->append.Release();
  ASSERT_TRUE(writer_->StopFor(2s));
  EXPECT_EQ(fault.attempts, 2u);
  EXPECT_EQ(fault.failures, 1u);
  EXPECT_TRUE(writer_->finalized());
  EXPECT_EQ(writer_->stats().writes, 1u);
  ExpectData("after-failed-prepare");
}

TEST_F(PreparedWriter, ThreadFailureAllowsStop) {
  Open(false);
  CreateFault fault;
  FailPrepare();
  ASSERT_EQ(fault.attempts, 1u);
  ASSERT_EQ(fault.failures, 1u);
  writer_->Send(Data(kFirstDynamic, "finalize-after-failure"));
  ASSERT_TRUE(writer_->StopFor(2s));
  EXPECT_EQ(fault.attempts, 2u);
  EXPECT_EQ(fault.failures, 1u);
  EXPECT_TRUE(writer_->finalized());
  EXPECT_EQ(writer_->stats().writes, 1u);
  ExpectData("finalize-after-failure");
}

TEST_F(PreparedWriter, ThreadFailureAllowsRetry) {
  Open();
  CreateFault fault;
  FailPrepare();
  ASSERT_EQ(fault.attempts, 1u);
  ASSERT_EQ(fault.failures, 1u);
  writer_->PrepareStart();
  writer_->ArmStart(target_, 2s);
  Pair(target_);
  writer_->ActivatePrepared();
  ASSERT_TRUE(writer_->WaitForStart(2s));
  ASSERT_TRUE(writer_->StopFor(2s));
  EXPECT_EQ(fault.attempts, 2u);
  EXPECT_EQ(fault.failures, 1u);
  EXPECT_EQ(writer_->stats().video_frames, 2u);
  ExpectData("exact-left");
  ExpectData("exact-right");
}

TEST_F(PreparedWriter, ArmRacesActivation) {
  for (unsigned i = 0; i < 20; ++i) {
    SCOPED_TRACE(i);
    Open();
    writer_->PrepareStart();
    bool armed = false;
    Race(
        [&] {
          try {
            writer_->ArmStart(target_, 2s);
            armed = true;
          } catch (const std::logic_error&) {
            // Activation won: a late target must not be installed.
          }
        },
        [&] { writer_->ActivatePrepared(); });
    if (armed) {
      Pair(target_);
      EXPECT_TRUE(writer_->WaitForStart(2s));
    } else {
      EXPECT_THROW(writer_->ArmStart(target_), std::logic_error);
    }
    EXPECT_TRUE(writer_->StopFor(2s));
    EXPECT_TRUE(writer_->finalized());
  }
}

TEST_F(PreparedWriter, ArmRacesStop) {
  for (unsigned i = 0; i < 20; ++i) {
    SCOPED_TRACE(i);
    Open();
    writer_->PrepareStart();
    bool stopped = false;
    Race(
        [&] {
          try {
            writer_->ArmStart(target_, 2s);
          } catch (const std::logic_error&) {
            // Stop won: its finalizer owns the writer from this point.
          }
        },
        [&] { stopped = writer_->StopFor(2s); });
    EXPECT_TRUE(stopped);
    EXPECT_TRUE(writer_->finalized());
    EXPECT_THROW(writer_->ArmStart(target_), std::logic_error);
  }
}

TEST_F(PreparedWriter, StopRacesActivation) {
  for (unsigned i = 0; i < 20; ++i) {
    SCOPED_TRACE(i);
    Open(false);
    writer_->PrepareStart();
    writer_->Send(Data(kFirstDynamic, "racing-imu"));
    bool stopped = false;
    Race([&] { stopped = writer_->StopFor(2s); },
         [&] { writer_->ActivatePrepared(); });
    EXPECT_TRUE(stopped);
    EXPECT_TRUE(writer_->finalized());
    EXPECT_EQ(writer_->pending_bytes(), 0u);
    EXPECT_EQ(writer_->stats().writes, 1u);
    ExpectData("racing-imu");
  }
}
}  // namespace
