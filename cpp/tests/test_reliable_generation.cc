#include <gtest/gtest.h>
#include <unistd.h>

#include <atomic>
#include <limits>
#include <thread>
#include <utility>

#include "visio_schema/transport/framed_fd.hpp"
#include "visio_schema/transport/link.hpp"
#include "visio_schema/transport/queue.hpp"

namespace visio_schema::transport {
namespace {
using Result = Endpoint::SendResult;

struct Pair {
  Pair() {
    const auto pair = MakeFdPair();
    endpoint = pair.first;
    peer = pair.second;
  }
  ~Pair() {
    CloseFd(endpoint);
    CloseFd(peer);
  }
  int Take() { return std::exchange(endpoint, -1); }
  int endpoint = -1;
  int peer = -1;
};

class Reopenable : public FramedFdEndpoint {
 public:
  using FramedFdEndpoint::FramedFdEndpoint;
  using FramedFdEndpoint::MarkLinkDead;
  using FramedFdEndpoint::Reopen;
};

TEST(ReliableGeneration, DefaultsStayUnsupported) {
  QueueEndpoint endpoint;
  EXPECT_EQ(endpoint.ReliableGeneration(), 0u);
  EXPECT_EQ(endpoint.TrySendReliableAt(1, Message{}), Result::Unsupported);
  EXPECT_EQ(endpoint.TrySendReliable(Message{}), Result::Unsupported);
}

TEST(ReliableGeneration, InvalidTicketsDoNotEncode) {
  Pair pair;
  ASSERT_GE(pair.endpoint, 0);
  ASSERT_GE(pair.peer, 0);
  FramedFdEndpoint endpoint(pair.Take());
  const auto generation = endpoint.ReliableGeneration();
  ASSERT_NE(generation, 0u);
  Message message;
  message.stream_id = 17;
  message.payload = "piece";
  for (const auto ticket : {std::uint64_t{0}, generation + 1,
                            std::numeric_limits<std::uint64_t>::max()}) {
    EXPECT_EQ(endpoint.TrySendReliableAt(ticket, message), Result::Closed);
    EXPECT_FALSE(message.framed);
  }
  EXPECT_EQ(endpoint.TrySendReliableAt(generation, message), Result::Accepted);
  EXPECT_TRUE(message.framed);
  EXPECT_EQ(endpoint.dropped(), 0u);
}

TEST(ReliableGeneration, ReopenRejectsOldTicket) {
  Pair first, second;
  ASSERT_GE(first.endpoint, 0);
  ASSERT_GE(second.endpoint, 0);
  unsigned opens = 0;
  Reopenable endpoint(
      [&] { return opens++ == 0 ? first.Take() : second.Take(); });
  const auto old = endpoint.ReliableGeneration();
  ASSERT_NE(old, 0u);
  Message message;
  message.stream_id = 17;
  message.payload = "old-prefix";
  ASSERT_EQ(endpoint.TrySendReliableAt(old, message), Result::Accepted);
  // Exactly the Serial watchdog's close/reopen sequence, before I/O starts.
  endpoint.MarkLinkDead();
  EXPECT_EQ(endpoint.ReliableGeneration(), 0u);
  EXPECT_EQ(endpoint.TrySendReliableAt(old, message), Result::Closed);
  ASSERT_TRUE(endpoint.Reopen());
  const auto fresh = endpoint.ReliableGeneration();
  EXPECT_GT(fresh, old);
  EXPECT_EQ(endpoint.TrySendReliableAt(old, message), Result::Closed);
  EXPECT_EQ(endpoint.TrySendReliableAt(fresh, message), Result::Accepted);
  // Legacy admission remains intentionally independent of a generation.
  EXPECT_EQ(endpoint.TrySendReliable(message), Result::Accepted);
}

TEST(ReliableGeneration, PressureDoesNotAdvanceTicket) {
  Pair pair;
  ASSERT_GE(pair.endpoint, 0);
  FramedFdEndpoint endpoint(pair.Take());
  const auto generation = endpoint.ReliableGeneration();
  Message message;
  message.stream_id = 17;
  message.payload = std::string(4096, 'x');
  ASSERT_EQ(endpoint.TrySendReliableAt(generation, message), Result::Accepted);
  EXPECT_EQ(endpoint.TrySendReliableAt(generation, message),
            Result::Backpressure);
  EXPECT_EQ(endpoint.ReliableGeneration(), generation);
  EXPECT_EQ(endpoint.dropped(), 0u);
  EXPECT_EQ(endpoint.TrySendReliable(message), Result::Backpressure);
}

TEST(ReliableGeneration, StopInvalidatesTicket) {
  Pair pair;
  ASSERT_GE(pair.endpoint, 0);
  FramedFdEndpoint endpoint(pair.Take());
  const auto generation = endpoint.ReliableGeneration();
  endpoint.Stop();
  EXPECT_EQ(endpoint.ReliableGeneration(), 0u);
  EXPECT_EQ(endpoint.TrySendReliableAt(generation, Message{}), Result::Closed);
  EXPECT_EQ(endpoint.TrySendReliable(Message{}), Result::Closed);
}

TEST(ReliableGeneration, AdmissionDuringReopen) {
  Pair pair;
  ASSERT_GE(pair.endpoint, 0);
  Reopenable endpoint([&] { return ::dup(pair.endpoint); });
  ASSERT_NE(endpoint.ReliableGeneration(), 0u);
  std::atomic<bool> running{true};
  std::atomic<unsigned> attempts{0};
  std::thread producer([&] {
    Message message;
    message.stream_id = 17;
    message.payload = "piece";
    while (running.load()) {
      const auto generation = endpoint.ReliableGeneration();
      const auto result = endpoint.TrySendReliableAt(generation, message);
      EXPECT_TRUE(result == Result::Accepted ||
                  result == Result::Backpressure || result == Result::Closed);
      ++attempts;
    }
  });
  struct Finish {
    std::atomic<bool>& running;
    std::thread& thread;
    ~Finish() {
      running = false;
      thread.join();
    }
  } finish{running, producer};
  while (!attempts.load()) std::this_thread::yield();
  for (unsigned i = 0; i < 200; ++i) {
    endpoint.MarkLinkDead();
    ASSERT_TRUE(endpoint.Reopen());
  }
  EXPECT_GT(attempts.load(), 0u);
}

}  // namespace
}  // namespace visio_schema::transport
