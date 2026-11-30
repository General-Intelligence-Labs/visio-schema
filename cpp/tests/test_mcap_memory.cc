// Observe the actual writer while storage and handback are deliberately held.
#include <gtest/gtest.h>
#include <unistd.h>

#include <cerrno>
#include <chrono>
#include <cstdio>
#include <memory>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

#include "mcap_arena_boundary.hpp"
#include "mcap_writer_test_util.hpp"
#include "visio_schema/mcap/writer_endpoint.hpp"
#include "visio_schema/wire/control.hpp"
#include "visio_schema/wire/time.hpp"

#define MCAP_COMPRESSION_NO_LZ4
#define MCAP_COMPRESSION_NO_ZSTD
#define MCAP_IMPLEMENTATION
#define mcap admission_test_mcap
#include <mcap/reader.hpp>
#undef mcap
#undef MCAP_IMPLEMENTATION

namespace {
using namespace visio_schema;
using namespace visio_schema::mcap;
using namespace mcap_arena_test;
constexpr std::size_t kPayload = 200u << 10;
constexpr std::size_t kChunk = 256u << 10;

class FinishWriter {
public:
 FinishWriter(McapWriterEndpoint& writer, Gate& gate, Gate* second = nullptr,
              std::thread* producer = nullptr)
     : writer_(writer), gate_(gate), second_(second), producer_(producer) {}
 ~FinishWriter() {
   gate_.Release();
   if (second_) second_->Release();
   writer_.Stop();
   if (producer_ && producer_->joinable()) producer_->join();
 }

private:
  McapWriterEndpoint& writer_;
  Gate& gate_;
  Gate* second_;
  std::thread* producer_;
};

class McapMemory : public testing::Test {
protected:
  void SetUp() override {
    path_ = mcap_test::TempPath(
        "mcap_memory_" + std::to_string(::getpid()) + "_" +
        testing::UnitTest::GetInstance()->current_test_info()->name());
  }
  void TearDown() override { std::remove(path_.c_str()); }
  static auto Policy() {
    return transport::WritePolicy::stale_eviction(
        16u << 20, std::chrono::milliseconds(0));
  }
  static void Send(McapWriterEndpoint& writer, std::size_t size) {
    writer.Send(mcap_test::Data(kFirstDynamic, std::string(size, 'm')));
  }
  std::vector<std::string> Payloads() const {
    admission_test_mcap::McapReader reader;
    const auto opened = reader.open(path_);
    EXPECT_TRUE(opened.ok()) << opened.message;
    if (!opened.ok()) return {};
    std::vector<std::string> result;
    for (const auto& row : reader.readMessages([](const auto& status) {
           ADD_FAILURE() << status.message;
         }))
      result.emplace_back(reinterpret_cast<const char*>(row.message.data),
                          row.message.dataSize);
    return result;
  }
  std::string path_;
  Channel channel_ = mcap_test::MakeChannel(kFirstDynamic, "/dev/imu");
  StreamResolver resolve_ = [this](std::uint32_t id) -> const Channel* {
    return id == channel_.id ? &channel_ : nullptr;
  };
};

TEST_F(McapMemory, ReceiptPreservesOrder) {
  using Result = transport::Endpoint::SendResult;
  McapWriterEndpoint writer(path_, resolve_, 0, 0,
                            transport::WritePolicy::drop_on_fail(1));
  writer.PrepareStart();
  EXPECT_EQ(writer.Enqueue(mcap_test::Data(kFirstDynamic, "kept")),
            Result::Accepted);
  EXPECT_EQ(writer.pending_frames(), 1u);
  EXPECT_EQ(writer.stats().writes, 0u);
  EXPECT_EQ(writer.Enqueue(mcap_test::Data(kFirstDynamic, "rejected")),
            Result::Backpressure);
  EXPECT_EQ(writer.Enqueue(mcap_test::Data(kFirstDynamic + 1, "unmapped")),
            Result::Unsupported);
  EXPECT_EQ(writer.stats().dropped, 1u);
  EXPECT_EQ(writer.stats().unmapped, 1u);
  writer.ActivatePrepared();
  writer.Stop();
  EXPECT_EQ(Payloads(), (std::vector<std::string>{"kept"}));
  EXPECT_EQ(writer.Enqueue(mcap_test::Data(kFirstDynamic, "closed")),
            Result::Closed);
  EXPECT_EQ(writer.Enqueue(mcap_test::Data(kFirstDynamic + 2, "unknown")),
            Result::Unsupported);
  EXPECT_EQ(writer.stats().unmapped, 2u);
  EXPECT_EQ(writer.pending_frames(), 0u);
}

TEST_F(McapMemory, ReceiptCanEvictAccepted) {
  using Result = transport::Endpoint::SendResult;
  McapWriterEndpoint writer(path_, resolve_, 0, 0,
                            transport::WritePolicy::drop_oldest(1));
  writer.PrepareStart();
  EXPECT_EQ(writer.Enqueue(mcap_test::Data(kFirstDynamic, "old")),
            Result::Accepted);
  EXPECT_EQ(writer.Enqueue(mcap_test::Data(kFirstDynamic, "new")),
            Result::Accepted);
  EXPECT_EQ(writer.stats().dropped, 1u);
  const auto memory = writer.memory_stats();
  ASSERT_TRUE(memory);
  EXPECT_EQ(memory->queued_entries, 1u);
  EXPECT_EQ(memory->batch_entries, 0u);
  EXPECT_GT(memory->entry_size, sizeof(wire::Payload));
  writer.ActivatePrepared();
  writer.Stop();
  EXPECT_EQ(Payloads(), (std::vector<std::string>{"new"}));
}

TEST_F(McapMemory, ReceiptKeepsVideoSelection) {
  using Result = transport::Endpoint::SendResult;
  channel_.schema_name = kCompressedVideoSchema;
  auto foreign = mcap_test::MakeChannel(kFirstDynamic + 1, "/foreign");
  foreign.schema_name = kCompressedVideoSchema;
  const StreamResolver resolve = [&](auto id) -> const Channel* {
    return id == foreign.id ? &foreign : resolve_(id);
  };
  McapRotationPolicy rotation;
  rotation.video_ids = {channel_.id};
  McapWriterEndpoint writer(path_, resolve, 0, 0, Policy(), {}, true, 0, 0,
                            {}, {}, {}, {}, rotation);
  writer.PrepareStart();
  const wire::SyncPoint point{1, 1, 1};
  writer.ArmStart(point, std::chrono::seconds(1));
  EXPECT_EQ(writer.Enqueue(mcap_test::Data(foreign.id, "foreign")),
            Result::Unsupported);
  EXPECT_EQ(writer.pending_frames(), 0u);
  EXPECT_EQ(writer.stats().unmapped, 0u);
  auto message = mcap_test::Data(channel_.id, "selected");
  message.keyframe = true;
  message.sync_point = point;
  SetTimestampNs(&message.timestamp, 1'000'000'000);
  // The original Endpoint interface uses the same queue.
  writer.Send(message);
  writer.ActivatePrepared();
  ASSERT_TRUE(writer.WaitForStart(std::chrono::seconds(1)));
  writer.Stop();
  EXPECT_EQ(Payloads(), (std::vector<std::string>{"selected"}));
  EXPECT_EQ(writer.Enqueue(mcap_test::Data(foreign.id, "filtered-closed")),
            Result::Unsupported);
}

TEST_F(McapMemory, ReceiptPropagatesResolverError) {
  const StreamResolver resolve = [](auto) -> const Channel* {
    throw std::runtime_error("resolver fault");
  };
  McapWriterEndpoint writer(path_, resolve);
  writer.PrepareStart();
  EXPECT_THROW(writer.Enqueue(mcap_test::Data(kFirstDynamic, "error")),
               std::runtime_error);
  EXPECT_EQ(writer.pending_frames(), 0u);
  EXPECT_EQ(writer.stats().unmapped, 0u);
  writer.ActivatePrepared();
  writer.Stop();
  EXPECT_TRUE(Payloads().empty());
}

TEST_F(McapMemory, ReceiptDoesNotProveDurability) {
  using Result = transport::Endpoint::SendResult;
  auto storage = std::make_shared<Storage>();
  McapWriterEndpoint writer(path_, resolve_, 0, 0, Policy(), {}, false, 0, 0,
                            {}, {}, storage);
  writer.PrepareStart();
  EXPECT_EQ(writer.Enqueue(mcap_test::Data(kFirstDynamic, "not-durable")),
            Result::Accepted);
  storage->fail_append.store(true);
  writer.ActivatePrepared();
  writer.Stop();
  EXPECT_TRUE(writer.write_failed() || writer.storage_fault());
  EXPECT_EQ(writer.stats().dropped, 0u);
}

TEST_F(McapMemory, BlockedWriteKeepsBothQueuesVisible) {
  auto storage = std::make_shared<Storage>();
  McapWriterEndpoint writer(path_, resolve_, 0, 0, Policy(), {}, false, 0, 0,
                            {}, {}, storage);
  FinishWriter finish(writer, storage->append);
  for (unsigned i = 0; i < 8; ++i)
    Send(writer, kPayload);
  const auto prepared = writer.memory_stats();
  ASSERT_TRUE(prepared);
  EXPECT_EQ(prepared->queued_payload_bytes, 8 * kPayload);
  EXPECT_EQ(prepared->batch_payload_bytes, 0u);
  ASSERT_TRUE(prepared->write);
  EXPECT_EQ(prepared->write->calls, 0u);
  storage->append.Arm();
  writer.Start(nullptr, nullptr);
  ASSERT_TRUE(storage->append.WaitEntered());
  const auto written = writer.stats().writes;
  ASSERT_LT(written, 8u);
  Send(writer, kPayload);
  Send(writer, kPayload);
  const auto held = writer.memory_stats();
  ASSERT_TRUE(held);
  EXPECT_GT(held->read_ns, 0u);
  EXPECT_EQ(held->queued_payload_bytes, 2 * kPayload);
  EXPECT_EQ(held->batch_payload_bytes, (8 - written) * kPayload);
  EXPECT_EQ(held->arena.live_payload_bytes,
            held->queued_payload_bytes + held->batch_payload_bytes);
  EXPECT_GE(held->peak_held_payload_bytes, 8 * kPayload);
  EXPECT_FALSE(held->reclaim_in_flight);
  EXPECT_FALSE(held->write);  // real Write is blocked in actual Append
  storage->append.Release();
  writer.Stop();
  const auto drained = writer.memory_stats();
  ASSERT_TRUE(drained);
  EXPECT_EQ(drained->queued_payload_bytes, 0u);
  EXPECT_EQ(drained->batch_payload_bytes, 0u);
  EXPECT_EQ(drained->arena.live_payload_bytes, 0u);
  EXPECT_LE(drained->arena.touched_chunk_bytes, 2 * kChunk);
  ASSERT_TRUE(drained->write);
  EXPECT_TRUE(drained->write->valid);
  EXPECT_EQ(drained->write->calls, 10u);
  EXPECT_EQ(drained->write->requested_bytes, 10 * kPayload);
  EXPECT_EQ(drained->write->completed_bytes, 10 * kPayload);
  EXPECT_EQ(writer.stats().writes, 10u);
  EXPECT_EQ(writer.stats().dropped, 0u);
}

TEST_F(McapMemory, HandbackIsVisibleUntilCompleted) {
  for (int error : {0, EIO}) {
    SCOPED_TRACE(error);
    auto storage = std::make_shared<Storage>();
    McapWriterEndpoint writer(path_, resolve_, 0, 0, Policy(), {}, false, 0, 0,
                              {}, {}, storage);
    ReclaimProbe probe([&writer] { return writer.stats().writes; }, error);
    FinishWriter finish(writer, probe.reclaim);
    for (unsigned i = 0; i < 8; ++i)
      Send(writer, kPayload);
    writer.Start(nullptr, nullptr);
    ASSERT_TRUE(probe.reclaim.WaitEntered());
    const auto held = writer.memory_stats();
    ASSERT_TRUE(held);
    EXPECT_TRUE(held->reclaim_in_flight);
    EXPECT_EQ(held->release_payload_bytes, kPayload);
    EXPECT_EQ(held->arena.reclaiming_chunk_bytes, kChunk);
    EXPECT_EQ(held->arena.live_payload_bytes, held->batch_payload_bytes);
    EXPECT_EQ(held->batch_payload_bytes,
              (8 - probe.writes_at_entry()) * kPayload);
    Send(writer, 100);
    const auto enqueued = writer.memory_stats();
    ASSERT_TRUE(enqueued);
    EXPECT_EQ(enqueued->queued_payload_bytes, 100u);
    EXPECT_EQ(enqueued->arena.live_payload_bytes,
              enqueued->batch_payload_bytes + 100);
    probe.reclaim.Release();
    writer.Stop();
    const auto done = writer.memory_stats();
    ASSERT_TRUE(done);
    EXPECT_FALSE(done->reclaim_in_flight);
    EXPECT_EQ(done->release_payload_bytes, 0u);
    EXPECT_EQ(done->arena.live_payload_bytes, 0u);
    EXPECT_EQ(done->arena.reclaiming_chunk_bytes, 0u);
    EXPECT_GT(done->arena.reclaim_attempts, 0u);
    EXPECT_EQ(done->arena.reclaim_failures,
              error ? done->arena.reclaim_attempts : 0u);
    EXPECT_EQ(writer.stats().writes, 9u);
    EXPECT_EQ(writer.stats().dropped, 0u);
    EXPECT_EQ(done->arena.reclaim.calls, probe.calls());
    EXPECT_EQ(done->arena.reclaim.completed_bytes,
              error ? 0u : probe.calls() * kChunk);
  }
}

TEST_F(McapMemory, CapacityWaitKeepsInclusiveWork) {
  // Fill the real 768 KiB MCAP chunk with this fixture's opaque schema so
  // the first Write reaches Append before either resident payload is freed.
  // This tests synchronization and counters, not production memory cost.
  channel_.schema.resize(3 * kChunk, 's');
  auto storage = std::make_shared<Storage>();
  const auto policy = transport::WritePolicy::stale_eviction(
      2 * kPayload, std::chrono::milliseconds(0));
  McapWriterEndpoint writer(path_, resolve_, 0, 0, policy, {}, false, 0, 0, {},
                            {}, storage);
  ReclaimProbe probe([&writer] { return writer.stats().writes; });
  WaitProbe waits;
  std::thread producer;
  FinishWriter finish(writer, storage->append, &probe.reclaim, &producer);
  Send(writer, kPayload);
  Send(writer, kPayload);
  storage->append.Arm();
  writer.Start(nullptr, nullptr);
  ASSERT_TRUE(storage->append.WaitEntered());
  Send(writer, kPayload);
  Send(writer, kPayload);
  storage->append.Release();
  ASSERT_TRUE(probe.reclaim.WaitEntered());
  // The sole excess chunk is quarantined. Fill the two resident chunks so
  // the next Send reaches the real predicate wait, observed by libc wrapping.
  Send(writer, kPayload);
  Send(writer, kPayload);
  producer = std::thread([&] {
    WaitProbe::Scope scope(waits, 0);
    Send(writer, kPayload);
  });
  ASSERT_TRUE(waits.WaitEntered(1));
  // Wait entry precedes the real condvar call releasing the writer mutex.
  // A busy snapshot is unknown, so wait for a readable one within 2 seconds.
  const auto read_deadline =
      std::chrono::steady_clock::now() + std::chrono::seconds(2);
  auto held = writer.memory_stats();
  while (!held && std::chrono::steady_clock::now() < read_deadline) {
    std::this_thread::yield();
    held = writer.memory_stats();
  }
  ASSERT_TRUE(held);
  EXPECT_EQ(held->admission.in_flight, 1u);
  EXPECT_EQ(held->capacity_wait.in_flight, 1u);
  EXPECT_EQ(held->arena.reclaim.calls, 0u);
  probe.reclaim.Release();
  producer.join();
  writer.Stop();
  const auto done = writer.memory_stats();
  ASSERT_TRUE(done);
  EXPECT_TRUE(done->admission.valid);
  EXPECT_TRUE(done->capacity_wait.valid);
  EXPECT_EQ(done->admission.calls, 7u);
  EXPECT_EQ(done->admission.requested_bytes, 7 * kPayload);
  EXPECT_EQ(done->admission.completed_bytes, 7 * kPayload);
  // Two predicate calls returned immediately; only the third needed a wake.
  EXPECT_EQ(done->capacity_wait.calls, 3u);
  EXPECT_EQ(done->capacity_wait.in_flight, 0u);
  EXPECT_GT(done->capacity_wait.wall_ns, 0u);
  EXPECT_GE(done->admission.wall_ns, done->capacity_wait.wall_ns);
  EXPECT_GE(done->admission.cpu_ns, done->capacity_wait.cpu_ns);
  EXPECT_EQ(done->arena.reclaim.calls, probe.calls());
  EXPECT_EQ(writer.stats().writes + writer.stats().dropped, 7u);
}

TEST_F(McapMemory, RefusalAndStopKeepAttemptCounts) {
  McapWriterEndpoint writer(path_, resolve_, 0, 0, Policy());
  Send(writer, 0);
  Send(writer, kChunk + 1);
  writer.Stop();
  Send(writer, 100);  // The original stopped return must still be measured.
  const auto stats = writer.memory_stats();
  ASSERT_TRUE(stats);
  EXPECT_EQ(stats->admission.calls, 3u);
  EXPECT_EQ(stats->admission.requested_bytes, kChunk + 101);
  EXPECT_EQ(stats->admission.completed_bytes, kChunk + 1);
  EXPECT_EQ(stats->arena.put.calls, 2u);
  EXPECT_EQ(stats->arena.put.requested_bytes, kChunk + 1);
  EXPECT_EQ(stats->arena.put.completed_bytes, 0u);
  EXPECT_EQ(stats->arena_fallbacks, 1u);
}

TEST_F(McapMemory, EvictionCountsSynchronousReclaim) {
  const auto policy = transport::WritePolicy::stale_eviction(
      3u << 20, std::chrono::milliseconds(0));
  McapWriterEndpoint writer(path_, resolve_, 0, 0, policy);
  for (unsigned i = 0; i < 18; ++i) Send(writer, kPayload);
  const auto queued = writer.memory_stats();
  ASSERT_TRUE(queued);
  EXPECT_EQ(writer.stats().dropped, 3u);
  EXPECT_EQ(queued->arena.put.calls, 18u);
  EXPECT_EQ(queued->arena.put.completed_bytes, 18 * kPayload);
  EXPECT_EQ(queued->arena.reclaim.calls, 1u);
  writer.Stop();
  const auto final = writer.memory_stats();
  ASSERT_TRUE(final);
  // Fifteen live chunks remain: thirteen excess plus the reused third chunk.
  EXPECT_EQ(final->arena.reclaim.calls, 14u);
  EXPECT_EQ(final->arena.reclaim.completed_bytes, 14 * kChunk);
  EXPECT_EQ(final->arena.reclaim.calls, final->arena.reclaim_attempts);
  EXPECT_TRUE(final->arena.reclaim.valid);
  EXPECT_EQ(writer.stats().writes + writer.stats().dropped, 18u);
}

TEST_F(McapMemory, RejectedAdmissionIsStillCounted) {
  McapWriterEndpoint writer(path_, resolve_, 0, 0,
                            transport::WritePolicy::drop_on_fail(1));
  Send(writer, 20);
  Send(writer, 30);
  const auto stats = writer.memory_stats();
  ASSERT_TRUE(stats);
  EXPECT_EQ(stats->admission.calls, 2u);
  EXPECT_EQ(stats->admission.requested_bytes, 50u);
  EXPECT_EQ(stats->admission.completed_bytes, 20u);
  EXPECT_EQ(stats->arena.put.calls, 1u);
  EXPECT_EQ(writer.stats().dropped, 1u);
  EXPECT_TRUE(stats->admission.valid);
}

TEST_F(McapMemory, EvictionDuringUnlockedReclaim) {
  const auto policy = transport::WritePolicy::stale_eviction(
      3u << 20, std::chrono::milliseconds(0));
  McapWriterEndpoint writer(path_, resolve_, 0, 0, policy);
  ReclaimProbe probe([&writer] { return writer.stats().writes; });
  Gate append;
  std::thread producer;
  FinishWriter finish(writer, append, &probe.reclaim, &producer);
  for (int i = 0; i < 4; ++i) Send(writer, kPayload);
  writer.Start(nullptr, nullptr);
  ASSERT_TRUE(probe.reclaim.WaitEntered());
  // The first ticket is running without the endpoint mutex. Enough later
  // arrivals evict an excess chunk, whose separate ticket completes inline.
  producer = std::thread([&] {
    for (int i = 0; i < 18; ++i) Send(writer, kPayload);
    probe.reclaim.Sent();
  });
  ASSERT_TRUE(probe.reclaim.WaitSent());
  producer.join();
  const auto held = writer.memory_stats();
  ASSERT_TRUE(held);
  EXPECT_TRUE(held->reclaim_in_flight);
  EXPECT_GE(probe.calls(), 2u);
  EXPECT_EQ(held->arena.reclaim.calls + 1, probe.calls());
  EXPECT_EQ(held->arena.reclaiming_chunk_bytes, kChunk);
  probe.reclaim.Release();
  writer.Stop();
  const auto done = writer.memory_stats();
  ASSERT_TRUE(done);
  EXPECT_EQ(done->arena.reclaim.calls, probe.calls());
  EXPECT_EQ(done->arena.reclaiming_chunk_bytes, 0u);
  EXPECT_EQ(done->arena.live_payload_bytes, 0u);
  EXPECT_TRUE(done->arena.reclaim.valid);
  EXPECT_EQ(writer.stats().writes + writer.stats().dropped, 22u);
}

TEST_F(McapMemory, ReclaimErrorPreservesErrno) {
  PayloadArena arena(kChunk, kChunk, 0);
  auto record = arena.Put("original payload");
  ASSERT_TRUE(record);
  auto ticket = record->Release();
  ASSERT_TRUE(ticket);
  ReclaimProbe probe([] { return 0; }, EIO);
  probe.reclaim.Release();
  errno = EBUSY;
  EXPECT_EQ(ticket->Run(), EIO);
  EXPECT_EQ(errno, EIO);
  arena.CompleteReclaim(std::move(*ticket), EIO);
  const auto stats = arena.memory();
  EXPECT_EQ(stats.reclaim.calls, 1u);
  EXPECT_EQ(stats.reclaim.requested_bytes, kChunk);
  EXPECT_EQ(stats.reclaim.completed_bytes, 0u);
  EXPECT_EQ(stats.reclaim_failures, 1u);
  EXPECT_TRUE(stats.reclaim.valid);
}
} // namespace
