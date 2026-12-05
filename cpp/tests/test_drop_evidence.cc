#include <gtest/gtest.h>

#include <sys/socket.h>

#include <chrono>
#include <condition_variable>
#include <mutex>
#include <thread>
#include <vector>

#include "visio_schema/transport/framed_fd.hpp"
#include "visio_schema/transport/link.hpp"

using namespace std::chrono_literals;
using namespace visio_schema::transport;

namespace {

struct FdPair {
  int endpoint;
  int peer;
  ~FdPair() {
    CloseFd(endpoint);
    CloseFd(peer);
  }
};

void Put(FramedOutbox& queue, std::size_t bytes, bool keyframe = false) {
  queue.Enqueue(std::make_shared<const std::vector<std::uint8_t>>(bytes, 7),
                keyframe);
}

TEST(DropEvidence, DepthKeepsFirstOperation) {
  std::int64_t calls = 0;
  FramedOutbox queue(WritePolicy::drop_oldest(2), [&] { return ++calls; });
  Put(queue, 2);
  Put(queue, 3);
  Put(queue, 4);
  Put(queue, 5);
  const auto event = queue.TakeDrop();
  ASSERT_TRUE(event);
  EXPECT_EQ(event->reason, OutboxDrop::Reason::Depth);
  EXPECT_EQ(event->mono_us, 4);  // fresh lock-held read after removal
  EXPECT_EQ(event->first_drop, 1u);
  EXPECT_EQ(event->count, 1u);
  EXPECT_EQ(event->dropped_at_take, 2u);
  EXPECT_EQ(event->frames_before, 2u);
  EXPECT_EQ(event->bytes_before, 5u);
  EXPECT_EQ(event->frames_after, 1u);
  EXPECT_EQ(event->bytes_after, 3u);
  EXPECT_TRUE(event->has_incoming);
  EXPECT_EQ(event->incoming_bytes, 4u);
  EXPECT_EQ(queue.Dropped(), 2u);
  EXPECT_EQ(queue.PendingBytes(), 9u);
  EXPECT_FALSE(queue.TakeDrop());
  Put(queue, 6);
  ASSERT_TRUE(queue.TakeDrop());
  EXPECT_EQ(queue.Dropped(), 3u);
}

TEST(DropEvidence, BytesCapturesWholeBoundOperation) {
  FramedOutbox queue(WritePolicy::stale_eviction(150, 0us));
  Put(queue, 64);
  Put(queue, 64);
  Put(queue, 100);
  const auto event = queue.TakeDrop();
  ASSERT_TRUE(event);
  EXPECT_EQ(event->reason, OutboxDrop::Reason::Bytes);
  EXPECT_EQ(event->frames_before, 2u);
  EXPECT_EQ(event->bytes_before, 128u);
  EXPECT_EQ(event->frames_after, 0u);
  EXPECT_EQ(event->bytes_after, 0u);
  EXPECT_EQ(event->count, 2u);
  EXPECT_EQ(event->first_drop, 1u);
  EXPECT_EQ(event->dropped_at_take, 2u);
  EXPECT_EQ(event->incoming_bytes, 100u);
  EXPECT_EQ(queue.PendingBytes(), 100u);
}

TEST(DropEvidence, AgePreservesProtectedFrames) {
  std::int64_t now = 1;
  auto policy = WritePolicy::stale_eviction(
      1000, 5us, WritePolicy::DrainMode::OneAtATime, 8);
  FramedOutbox queue(policy, [&] { return now; });
  Put(queue, 4, true);
  Put(queue, 4);
  Put(queue, 20);
  now = 20;
  ASSERT_TRUE(queue.Drain([](const auto*, auto) { return 0; }));
  queue.Clear();  // lifecycle cleanup must not erase unconsumed evidence
  const auto event = queue.TakeDrop();
  ASSERT_TRUE(event);
  EXPECT_EQ(event->reason, OutboxDrop::Reason::Age);
  EXPECT_EQ(event->mono_us, 20);
  EXPECT_EQ(event->frames_before, 3u);
  EXPECT_EQ(event->bytes_before, 28u);
  EXPECT_EQ(event->frames_after, 2u);
  EXPECT_EQ(event->bytes_after, 8u);
  EXPECT_FALSE(event->has_incoming);
  EXPECT_EQ(event->count, 1u);
  EXPECT_EQ(queue.Dropped(), 1u);
  EXPECT_EQ(queue.PendingBytes(), 0u);
}

TEST(DropEvidence, RejectedIsNotAnEviction) {
  FramedOutbox queue(WritePolicy::drop_on_fail(1));
  Put(queue, 2);
  const std::uint8_t incoming[3] = {};
  EXPECT_FALSE(queue.Enqueue(incoming, sizeof(incoming)));
  const auto event = queue.TakeDrop();
  ASSERT_TRUE(event);
  EXPECT_EQ(event->reason, OutboxDrop::Reason::Rejected);
  EXPECT_EQ(event->frames_before, 1u);
  EXPECT_EQ(event->frames_after, 1u);
  EXPECT_EQ(event->bytes_before, 2u);
  EXPECT_EQ(event->bytes_after, 2u);
  EXPECT_EQ(event->incoming_bytes, 3u);
}

TEST(DropEvidence, ReliablePressureIsNotADrop) {
  FramedOutbox queue(WritePolicy::lossless());
  const auto frame = std::make_shared<const std::vector<std::uint8_t>>(5, 8);
  ASSERT_TRUE(queue.TryEnqueue(frame, 8));
  EXPECT_FALSE(queue.TryEnqueue(frame, 8));
  queue.DiscardQueued();
  queue.Clear();
  EXPECT_EQ(queue.Dropped(), 0u);
  EXPECT_FALSE(queue.TakeDrop());
}

struct Notices {
  std::mutex mu;
  std::condition_variable cv;
  std::vector<DropNotice> seen;
  std::thread::id thread;
  bool closed_after_notice = false;
  bool wait() {
    std::unique_lock<std::mutex> lock(mu);
    return cv.wait_for(lock, 2s, [&] { return closed_after_notice; });
  }
};

TEST(DropEvidence, FixedDeathReportsBeforeClosed) {
  auto fds = MakeFdPair();
  FdPair cleanup{fds.first, fds.second};
  ASSERT_GE(fds.first, 0);
  ASSERT_GE(fds.second, 0);
  Notices notices;  // outlives endpoint Stop/join, including early assertions
  FramedFdEndpoint endpoint(fds.first, WritePolicy::drop_oldest(1));
  cleanup.endpoint = -1;
  endpoint.SetDropObserver(37, [&](const auto& notice) {
    endpoint.pending_bytes();  // no outbox mutex may be held by the callback
    std::lock_guard<std::mutex> lock(notices.mu);
    notices.thread = std::this_thread::get_id();
    notices.seen.push_back(notice);
  });
  visio_schema::wire::Message frame;
  frame.stream_id = 16;
  frame.bulk = true;
  frame.payload = "video";
  endpoint.Send(frame);
  endpoint.Send(frame);
  CloseFd(fds.second);
  cleanup.peer = -1;
  endpoint.Start({}, [&](auto*) {
    std::lock_guard<std::mutex> lock(notices.mu);
    notices.closed_after_notice = !notices.seen.empty();
    notices.cv.notify_all();
  });
  EXPECT_TRUE(notices.wait());
  endpoint.Stop();
  ASSERT_EQ(notices.seen.size(), 1u);
  const auto& notice = notices.seen.front();
  EXPECT_EQ(notice.link_id, 37u);
  EXPECT_EQ(notice.open_at_read, 1u);
  EXPECT_TRUE(notice.cleanup);
  EXPECT_EQ(notice.borrowed_fd_at_read, -1);
  ASSERT_TRUE(notice.drop);
  EXPECT_EQ(notice.drop->first_drop, 1u);
  EXPECT_NE(notices.thread, std::this_thread::get_id());
}

TEST(DropEvidence, RecoveryReportsANewEpisode) {
  auto fds = MakeFdPair();
  FdPair cleanup{fds.first, fds.second};
  ASSERT_GE(fds.first, 0);
  ASSERT_GE(fds.second, 0);
  std::mutex mu;
  std::condition_variable cv;
  std::vector<DropNotice> seen;
  bool resume = false;
  FramedFdEndpoint endpoint(fds.first, WritePolicy::drop_oldest(1),
                            10'000'000'000LL, 1);
  cleanup.endpoint = -1;
  struct Release {
    std::mutex& mu;
    std::condition_variable& cv;
    bool& resume;
    ~Release() {
      std::lock_guard<std::mutex> lock(mu);
      resume = true;
      cv.notify_all();
    }
  } release{mu, cv, resume};  // releases before endpoint's destructor joins
  endpoint.SetDropObserver(41, [&](const auto &notice) {
    int type = 0;
    socklen_t size = sizeof(type);
    EXPECT_EQ(notice.borrowed_fd_at_read, fds.first);
    EXPECT_EQ(::getsockopt(notice.borrowed_fd_at_read, SOL_SOCKET, SO_TYPE,
                           &type, &size),
              0);
    EXPECT_EQ(type, SOCK_STREAM);
    std::unique_lock<std::mutex> lock(mu);
    seen.push_back(notice);
    seen.back().borrowed_fd_at_read = -1; // retain facts, never the borrowed fd
    cv.notify_all();
    if (seen.size() == 1)
      cv.wait(lock, [&] { return resume; });
  });
  visio_schema::wire::Message frame;
  frame.stream_id = 16;
  frame.bulk = true;
  frame.keyframe = true;
  frame.payload = std::string(1024, 'x');
  for (unsigned i = 0; i < 3; ++i) endpoint.Send(frame);
  endpoint.Start({}, {});
  {
    std::unique_lock<std::mutex> lock(mu);
    ASSERT_TRUE(cv.wait_for(lock, 2s, [&] { return !seen.empty(); }));
  }
  // With I/O held in the observer, the next keyframe clears the original
  // 1ns hold. Further enqueues produce the next genuine policy drop.
  for (unsigned i = 0; i < 64; ++i) endpoint.Send(frame);
  EXPECT_FALSE(endpoint.video_degraded());
  {
    std::unique_lock<std::mutex> lock(mu);
    resume = true;
    cv.notify_all();
    EXPECT_TRUE(cv.wait_for(lock, 2s, [&] { return seen.size() >= 2; }));
  }
  endpoint.Stop();
  ASSERT_EQ(seen.size(), 2u);
  ASSERT_TRUE(seen[0].drop);
  ASSERT_TRUE(seen[1].drop);
  EXPECT_GT(seen[1].drop->first_drop, seen[0].drop->dropped_at_take);
  EXPECT_FALSE(seen[0].cleanup);
  EXPECT_FALSE(seen[1].cleanup);
}

}  // namespace
