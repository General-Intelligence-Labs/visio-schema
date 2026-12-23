// ChannelRegistry tests — the single-source topic/schema table (no bus): own
// outputs, learned channels by id, the unique-topic invariant, Forget, the
// Accept/consume path, and the DeviceInfo announce round-trip. Mirrors
// python/visio_schema/tests/test_channel_registry.py.
#include "visio_schema/routing/registry.hpp"

#include <gtest/gtest.h>

#include "visio_schema/v1/wire/header.pb.h"

using visio_schema::Channel;
using visio_schema::kFirstDynamic;
using visio_schema::routing::ChannelRegistry;
using visio_schema::routing::DuplicateTopicError;
using visio_schema::wire::Message;

namespace {

constexpr std::uint32_t kDeviceInfo =
    visio_schema_v1_wire_ControlStream_CONTROL_STREAM_DEVICE_INFO;
constexpr std::uint32_t kHeartbeat =
    visio_schema_v1_wire_ControlStream_CONTROL_STREAM_HEARTBEAT;

Channel MakeChannel(std::uint32_t id, const std::string& topic) {
  Channel c;
  c.id = id;
  c.topic = topic;
  c.schema_name = "visio_schema.v1.sensor.ImuRaw";
  return c;
}

Message Announce(std::uint32_t id, const std::string& topic) {
  Message m;
  m.stream_id = kDeviceInfo;
  m.payload = ChannelRegistry::Encode("dev", "", "", "", "", 0, {MakeChannel(id, topic)});
  return m;
}

}  // namespace

TEST(ChannelRegistry, DeclareAllocatesFromFirstDynamicIdempotent) {
  ChannelRegistry r("dev");
  EXPECT_EQ(r.Declare("/g/imus/0/raw", "S"), kFirstDynamic);
  EXPECT_EQ(r.Declare("/g/imus/1/raw", "S"), kFirstDynamic + 1);
  EXPECT_EQ(r.Declare("/g/imus/0/raw", "S"), kFirstDynamic);  // idempotent
  ASSERT_TRUE(r.LocalIdFor("/g/imus/0/raw").has_value());
  EXPECT_EQ(*r.LocalIdFor("/g/imus/0/raw"), kFirstDynamic);
  EXPECT_FALSE(r.LocalIdFor("/never").has_value());
}

TEST(ChannelRegistry, DeclareCannotBorrowALearnedTopicsId) {
  ChannelRegistry r;
  const auto id = r.Alloc();
  r.Learn(MakeChannel(id, "/glove_left/tactile/0"));
  EXPECT_THROW(r.Declare("/glove_left/tactile/0", "S"), DuplicateTopicError);
  ASSERT_NE(r.Resolve(id), nullptr);
  EXPECT_EQ(r.Resolve(id)->topic, "/glove_left/tactile/0");
  EXPECT_TRUE(r.OwnChannels().empty());
}

TEST(ChannelRegistry, DeclareAtTakesBackOnlyAFreedId) {
  // An output that comes back unchanged re-takes the id it had, so listeners
  // that learned it keep it. Only an id that was handed out and is free again.
  ChannelRegistry r("dev");
  const std::uint32_t a = r.Declare("/dev/a", "S");
  const std::uint32_t b = r.Declare("/dev/b", "S");
  r.Forget({a});
  ChannelRegistry::DeviceView v;
  ASSERT_TRUE(ChannelRegistry::Decode(r.SelfInfo(), &v));  // primes the cache
  ASSERT_EQ(v.channels.size(), 1u);

  const auto at = [](std::uint32_t id, const char* topic) {
    Channel c;
    c.id = id;
    c.topic = topic;
    c.schema_name = "S";
    return c;
  };
  EXPECT_FALSE(r.DeclareAt(at(b, "/dev/c")));            // in use
  EXPECT_FALSE(r.DeclareAt(at(a, "/dev/b")));            // topic mapped
  EXPECT_FALSE(r.DeclareAt(at(b + 1, "/dev/c")));        // never allocated
  EXPECT_FALSE(r.DeclareAt(at(kDeviceInfo, "/dev/c")));  // a control id
  EXPECT_FALSE(r.LocalIdFor("/dev/c").has_value());

  ASSERT_TRUE(r.DeclareAt(at(a, "/dev/a")));
  EXPECT_EQ(r.LocalIdFor("/dev/a"), a);
  EXPECT_TRUE(r.IsOwnOutput(a));
  ASSERT_TRUE(ChannelRegistry::Decode(r.SelfInfo(), &v));
  EXPECT_EQ(v.channels.size(), 2u);
  EXPECT_EQ(r.Declare("/dev/d", "S"), b + 1);  // the counter never moved back
}

TEST(ChannelRegistry, LearnByIdAndResolve) {
  ChannelRegistry r;
  r.Learn(MakeChannel(16, "/c/imu/0/raw"));
  const Channel* ch = r.Resolve(16);
  ASSERT_NE(ch, nullptr);
  EXPECT_EQ(ch->topic, "/c/imu/0/raw");
}

TEST(ChannelRegistry, LearnSameIdIsIdempotent) {
  ChannelRegistry r;
  r.Learn(MakeChannel(16, "/c/imu/0/raw"));
  r.Learn(MakeChannel(16, "/c/imu/0/raw"));  // re-announce
  EXPECT_EQ(r.Resolve(16)->topic, "/c/imu/0/raw");
}

TEST(ChannelRegistry, DuplicateTopicThrows) {
  ChannelRegistry r;
  r.Learn(MakeChannel(16, "/c/imu/0/raw"));
  EXPECT_THROW(r.Learn(MakeChannel(17, "/c/imu/0/raw")), DuplicateTopicError);
}

TEST(ChannelRegistry, ForgetFreesIdAndTopic) {
  ChannelRegistry r;
  r.Learn(MakeChannel(16, "/c/imu/0/raw"));
  r.Forget({16});
  EXPECT_EQ(r.Resolve(16), nullptr);
  r.Learn(MakeChannel(99, "/c/imu/0/raw"));   // topic freed: re-map under new id
  EXPECT_EQ(r.Resolve(99)->topic, "/c/imu/0/raw");
}

TEST(ChannelRegistry, AcceptLearnsAnnounceAndAbsorbs) {
  ChannelRegistry r;
  auto out = r.Accept(Announce(16, "/c/imu/0/raw"));
  EXPECT_FALSE(out.message.has_value());
  EXPECT_EQ(out.channel, nullptr);
  EXPECT_EQ(r.Resolve(16)->topic, "/c/imu/0/raw");
}

TEST(ChannelRegistry, AcceptResolvesDataAndDropsUntilKnown) {
  ChannelRegistry r;
  Message data;
  data.stream_id = 16;
  data.payload = "x";
  auto dropped = r.Accept(data);
  EXPECT_FALSE(dropped.message.has_value());
  EXPECT_EQ(r.dropped_unmapped(), 1u);

  r.Accept(Announce(16, "/c/imu/0/raw"));
  auto out = r.Accept(data);
  ASSERT_TRUE(out.message.has_value());
  ASSERT_NE(out.channel, nullptr);
  EXPECT_EQ(out.channel->topic, "/c/imu/0/raw");
}

TEST(ChannelRegistry, AcceptPassesOtherControl) {
  ChannelRegistry r;
  Message hb;
  hb.stream_id = kHeartbeat;
  hb.payload = "b";
  auto out = r.Accept(hb);
  ASSERT_TRUE(out.message.has_value());
  EXPECT_EQ(out.message->stream_id, kHeartbeat);
  EXPECT_EQ(out.channel, nullptr);
}

TEST(ChannelRegistry, EncodeDecodeRoundTrip) {
  std::vector<Channel> chans = {MakeChannel(kFirstDynamic, "/g/imus/0/raw")};
  chans[0].schema = std::string(8, '\x01');
  std::string payload =
      ChannelRegistry::Encode("dev", "glove_left", "fw", "hw", "sn", 42, chans);
  ChannelRegistry::DeviceView view;
  ASSERT_TRUE(ChannelRegistry::Decode(payload, &view));
  EXPECT_EQ(view.device_name, "dev");
  EXPECT_EQ(view.equipment_type, "glove_left");  // role round-trips (Decode)
  EXPECT_EQ(view.firmware_version, "fw");        // identity round-trips (Decode)
  EXPECT_EQ(view.hardware_revision, "hw");
  EXPECT_EQ(view.serial, "sn");
  EXPECT_EQ(view.boot_unix_seconds, 42u);
  ASSERT_EQ(view.channels.size(), 1u);
  EXPECT_EQ(view.channels[0].topic, "/g/imus/0/raw");
  EXPECT_EQ(view.channels[0].schema, std::string(8, '\x01'));
}

TEST(ChannelRegistry, SelfInfoIsOwnOnly) {
  // SelfInfo announces OWN outputs only; learned channels propagate by the bus
  // forwarding each leaf's announce, not by recombining them here. The learned
  // channel stays resolvable, just not re-announced.
  ChannelRegistry r("hub");
  r.Declare("/hub/imus/0/raw", "S");
  const std::uint32_t learned = r.Alloc();
  r.Learn(MakeChannel(learned, "/child/imus/0/quat"));   // global id, no collision
  ChannelRegistry::DeviceView view;
  ASSERT_TRUE(ChannelRegistry::Decode(r.SelfInfo(), &view));
  ASSERT_EQ(view.channels.size(), 1u);
  EXPECT_EQ(view.channels[0].topic, "/hub/imus/0/raw");
  ASSERT_NE(r.Resolve(learned), nullptr);                // still resolvable
  EXPECT_EQ(r.Resolve(learned)->topic, "/child/imus/0/quat");
}

TEST(ChannelRegistry, SelfInfoReflectsMutationsAfterCaching) {
  // SelfInfo() is cached between calls; every mutation that changes the
  // announce content must invalidate it. Each SelfInfo() call here re-primes
  // the cache, so each of the three reset sites (Declare, SetMetadata,
  // own-id Forget) is individually load-bearing.
  ChannelRegistry r("dev");
  const std::uint32_t id0 = r.Declare("/dev/imus/0/raw", "S");
  ChannelRegistry::DeviceView v;
  ASSERT_TRUE(ChannelRegistry::Decode(r.SelfInfo(), &v));
  ASSERT_EQ(v.channels.size(), 1u);

  r.Declare("/dev/imus/1/raw", "S");
  ASSERT_TRUE(ChannelRegistry::Decode(r.SelfInfo(), &v));
  EXPECT_EQ(v.channels.size(), 2u);

  r.SetMetadata("glove_left", "fw2", "hw", "sn", 7);
  ASSERT_TRUE(ChannelRegistry::Decode(r.SelfInfo(), &v));
  EXPECT_EQ(v.equipment_type, "glove_left");
  EXPECT_EQ(v.firmware_version, "fw2");

  r.Forget({id0});
  ASSERT_TRUE(ChannelRegistry::Decode(r.SelfInfo(), &v));
  ASSERT_EQ(v.channels.size(), 1u);
  EXPECT_EQ(v.channels[0].topic, "/dev/imus/1/raw");
}

TEST(ChannelRegistry, LearnRejectsOwnIdCollision) {
  // A learned id colliding with an own output would silently corrupt
  // OwnChannels() (and serve a stale SelfInfo); Learn must refuse loudly.
  // OnAnnounce catches the throw, so a garbage peer announce cannot crash.
  ChannelRegistry r("dev");
  const std::uint32_t own = r.Declare("/dev/imus/0/raw", "S");
  EXPECT_THROW(r.Learn(MakeChannel(own, "/peer/imus/0/raw")),
               DuplicateTopicError);
}

TEST(ChannelRegistry, WellKnownDeviceInfoChannelResolves) {
  // The DeviceInfo control stream resolves to a built-in well-known channel so a
  // recorder can write forwarded announces on "/device_info" — without it being
  // an own output or appearing in Channels().
  ChannelRegistry r("hub");
  const Channel* ch = r.Resolve(kDeviceInfo);
  ASSERT_NE(ch, nullptr);
  EXPECT_EQ(ch->topic, "/device_info");
  EXPECT_EQ(ch->schema_name, "visio_schema.v1.service.device_info.DeviceInfo");
  EXPECT_FALSE(ch->schema.empty());        // carries the FileDescriptorSet
  EXPECT_TRUE(r.Channels().empty());       // not an own/learned data channel
  EXPECT_FALSE(r.HasOwnOutputs());
}

TEST(ChannelRegistry, LinkLocalControlMembership) {
  // Disposition is structural: heartbeat is link-scoped; device_info and command
  // are end-to-end (forwarded).
  EXPECT_TRUE(visio_schema::IsLinkLocalControl(visio_schema::kHeartbeat));
  EXPECT_FALSE(visio_schema::IsLinkLocalControl(visio_schema::kDeviceInfo));
  EXPECT_FALSE(visio_schema::IsLinkLocalControl(visio_schema::kCommand));
}

TEST(ChannelRegistry, SelfInfoSharedIsStableAndOldBuffersSurviveInvalidation) {
  // The 1 Hz announce adopts this buffer by refcount (wire::Payload), so the
  // zero-copy contract lives HERE: same pointer while nothing changed (no
  // re-encode per announce), a fresh buffer after a mutation, and the old
  // buffer's bytes intact — an announce already in an outbox must not see
  // the registry re-encoding underneath it.
  ChannelRegistry r("dev");
  r.Declare("/dev/imu/0/raw", "S");
  auto first = r.SelfInfoShared();
  EXPECT_EQ(r.SelfInfoShared().get(), first.get());
  const std::string held = *first;
  r.Declare("/dev/imu/1/raw", "S");  // invalidates the cache
  auto second = r.SelfInfoShared();
  EXPECT_NE(second.get(), first.get());
  EXPECT_EQ(*first, held);
}
