#include <gtest/gtest.h>
#include <pb_decode.h>
#include <pb_encode.h>

#include <string>

#include "visio_schema/v1/control/command_result.pb.h"

namespace {

using Reply = visio_schema_v1_control_CommandResult;
const auto* const kFields = visio_schema_v1_control_CommandResult_fields;

// Independently encoded existing state fields: task 19, width 27, height 28,
// explicit mute 34 and explicit unlimited recording duration 47.
const std::string kState = std::string(
                               "\x9a\x01\x08"
                               "existing",
                               11) +
                           std::string(
                               "\xd8\x01\x80\x0f\xe0\x01\xb8\x08"
                               "\x90\x02\x00\xf8\x02\x00",
                               14);

std::string StateReply(const std::string& state) {
  std::string wire("\x08\x2a\x10\x01\x52", 5);
  wire.push_back(static_cast<char>(state.size()));
  return wire + state;
}

bool Decode(const std::string& wire, Reply* reply) {
  auto input = pb_istream_from_buffer(
      reinterpret_cast<const pb_byte_t*>(wire.data()), wire.size());
  return pb_decode(&input, kFields, reply);
}

void ExpectState(const Reply& reply) {
  EXPECT_EQ(reply.command_id, 42u);
  EXPECT_TRUE(reply.ok);
  ASSERT_EQ(reply.which_payload,
            visio_schema_v1_control_CommandResult_state_tag);
  const auto& state = reply.payload.state;
  EXPECT_STREQ(state.recording_task, "existing");
  EXPECT_EQ(state.video_width, 1920u);
  EXPECT_EQ(state.video_height, 1080u);
  EXPECT_TRUE(state.has_notice_volume);
  EXPECT_EQ(state.notice_volume, 0u);
  EXPECT_TRUE(state.has_max_recording_duration_s);
  EXPECT_EQ(state.max_recording_duration_s, 0u);
}

}  // namespace

TEST(ReplyCompat, OldState) {
  // Former field 59 at either side of known fields. The second unknown
  // submessage exceeds the removed model capacity and must still be skipped.
  const std::string sensor(
      "\xda\x03\x0a\x08\x03\x12\x06"
      "ar0235",
      13);
  const std::string long_sensor =
      std::string("\xda\x03\x2a\x12\x28", 5) + std::string(40, 'm');
  const auto wire = StateReply(sensor + kState + long_sensor);
  Reply reply = visio_schema_v1_control_CommandResult_init_zero;
  ASSERT_TRUE(Decode(wire, &reply));
  ExpectState(reply);
  pb_release(kFields, &reply);
}

TEST(ReplyCompat, NewStateBytes) {
  Reply reply = visio_schema_v1_control_CommandResult_init_zero;
  reply.command_id = 42;
  reply.ok = true;
  reply.which_payload = visio_schema_v1_control_CommandResult_state_tag;
  auto& state = reply.payload.state;
  std::string("existing").copy(state.recording_task, 8);
  state.video_width = 1920;
  state.video_height = 1080;
  state.has_notice_volume = true;
  state.has_max_recording_duration_s = true;
  std::string encoded(128, '\0');
  auto output = pb_ostream_from_buffer(
      reinterpret_cast<pb_byte_t*>(encoded.data()), encoded.size());
  ASSERT_TRUE(pb_encode(&output, kFields, &reply));
  encoded.resize(output.bytes_written);
  EXPECT_EQ(encoded, StateReply(kState));
  Reply decoded = visio_schema_v1_control_CommandResult_init_zero;
  ASSERT_TRUE(Decode(encoded, &decoded));
  ExpectState(decoded);
  pb_release(kFields, &decoded);
}
