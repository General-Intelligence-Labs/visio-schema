// Device-side (nanopb) round-trip for the calibration messages. The
// nanopb.options max_count/max_size bounds make foxglove.CameraCalibration and
// foxglove.FrameTransform fully FT_STATIC, so a SetCalibration command encodes
// and decodes with no callbacks and no malloc — this test proves that.
#include <gtest/gtest.h>

#include <pb_decode.h>
#include <pb_encode.h>

#include <cstring>
#include <memory>
#include <string>
#include <vector>

#include "foxglove/CameraCalibration.pb.h"
#include "foxglove/FrameTransform.pb.h"
#include "golden_vectors_test_util.hpp"
#include "visio_schema/v1/calibration/imu.pb.h"
#include "visio_schema/v1/calibration/tactile.pb.h"
#include "visio_schema/v1/control/command.pb.h"

namespace {

auto NewLayout() {
  using Layout = visio_schema_v1_calibration_TactileLayout;
  const auto release = [](Layout *layout) {
    pb_release(visio_schema_v1_calibration_TactileLayout_fields, layout);
    delete layout;
  };
  return std::unique_ptr<Layout, decltype(release)>(new Layout{}, release);
}

template <typename T>
std::string Encode(const pb_msgdesc_t* fields, const T& msg) {
  std::size_t sz = 0;
  EXPECT_TRUE(pb_get_encoded_size(&sz, fields, &msg));
  std::string out(sz, '\0');
  pb_ostream_t os = pb_ostream_from_buffer(reinterpret_cast<pb_byte_t*>(&out[0]), sz);
  EXPECT_TRUE(pb_encode(&os, fields, &msg));
  out.resize(os.bytes_written);
  return out;
}

template <typename T>
bool Decode(const pb_msgdesc_t* fields, const std::string& buf, T* out) {
  pb_istream_t is = pb_istream_from_buffer(
      reinterpret_cast<const pb_byte_t*>(buf.data()), buf.size());
  return pb_decode(&is, fields, out);
}

}  // namespace

TEST(TactileZeroWire, OldLayout) {
  const auto vectors = visio_golden::Load("tactile_vectors.txt");
  const auto &raw = vectors.at("legacy.layout");
  auto layout = NewLayout();
  ASSERT_TRUE(Decode(visio_schema_v1_calibration_TactileLayout_fields, raw,
                     layout.get()));
  EXPECT_EQ(layout->zero, nullptr);
  ASSERT_EQ(layout->points_count, 1u);
  EXPECT_STREQ(layout->points[0].part, "thumb");
  EXPECT_EQ(Encode(visio_schema_v1_calibration_TactileLayout_fields, *layout),
            raw);
}

TEST(TactileZeroWire, CompleteMatrices) {
  const auto vectors = visio_golden::Load("tactile_vectors.txt");
  for (const char *name : {"moxian.layout", "tachin.layout"}) {
    const bool bytes = std::string(name) == "moxian.layout";
    const auto &raw = vectors.at(name);
    auto layout = NewLayout();
    ASSERT_TRUE(Decode(visio_schema_v1_calibration_TactileLayout_fields, raw,
                       layout.get()))
        << name;
    ASSERT_NE(layout->zero, nullptr);
    const auto &zero = *layout->zero;
    EXPECT_STREQ(zero.unit, "glove-1");
    EXPECT_EQ(zero.binding_generation, 9007199254740993ULL);
    EXPECT_STREQ(zero.calibration_id, "boot-a/zero-1");
    ASSERT_TRUE(zero.has_start_time);
    ASSERT_TRUE(zero.has_end_time);
    EXPECT_EQ(zero.start_time.seconds, 9007199254LL);
    EXPECT_EQ(zero.end_time.seconds, 9007199259LL);
    EXPECT_EQ(zero.start_time.nanos, 123);
    EXPECT_EQ(zero.end_time.nanos, 123);
    EXPECT_EQ(zero.sample_count, 4u);
    EXPECT_EQ(zero.scalar_stride_bytes, bytes ? 1u : 2u);
    ASSERT_EQ(zero.means_count, bytes ? 460u : 1024u);
    for (std::size_t i = 0; i < zero.means_count; ++i)
      EXPECT_DOUBLE_EQ(zero.means[i],
                       bytes ? (i % 255) + .25 : double(i) - 511.5);
    EXPECT_EQ(Encode(visio_schema_v1_calibration_TactileLayout_fields, *layout),
              raw);
  }
}

TEST(TactileZeroWire, OversizedMeans) {
  const auto vectors = visio_golden::Load("tactile_vectors.txt");
  auto layout = NewLayout();
  EXPECT_FALSE(Decode(visio_schema_v1_calibration_TactileLayout_fields,
                      vectors.at("oversized.layout"), layout.get()));
  EXPECT_EQ(layout->zero, nullptr);
  ASSERT_TRUE(Decode(visio_schema_v1_calibration_TactileLayout_fields,
                     vectors.at("tachin.layout"), layout.get()));
  layout->zero->means_count = 1025;
  std::size_t size = 0;
  EXPECT_FALSE(pb_get_encoded_size(
      &size, visio_schema_v1_calibration_TactileLayout_fields, layout.get()));
}

TEST(CalibrationNanopb, SetCalibrationCameraIntrinsicsRoundTrip) {
  visio_schema_v1_control_Command cmd = visio_schema_v1_control_Command_init_zero;
  std::snprintf(cmd.target_device, sizeof(cmd.target_device), "ego");
  cmd.command_id = 7;
  cmd.which_body = visio_schema_v1_control_Command_set_calibration_tag;
  auto& sc = cmd.body.set_calibration;
  sc.sensor_kind = visio_schema_v1_control_SetCalibration_SensorKind_CAMERA;
  sc.sensor_index = 0;
  sc.which_artifact = visio_schema_v1_control_SetCalibration_intrinsics_tag;
  auto& cc = sc.artifact.intrinsics;
  cc.width = 1920;
  cc.height = 1080;
  std::snprintf(cc.distortion_model, sizeof(cc.distortion_model), "kannala_brandt");
  cc.D_count = 4;
  cc.D[0] = 0.0035; cc.D[1] = 0.0007; cc.D[2] = -0.0021; cc.D[3] = 0.0002;
  cc.K_count = 9;
  for (int i = 0; i < 9; ++i) cc.K[i] = i + 1;

  std::string buf = Encode(visio_schema_v1_control_Command_fields, cmd);
  visio_schema_v1_control_Command out = visio_schema_v1_control_Command_init_zero;
  ASSERT_TRUE(Decode(visio_schema_v1_control_Command_fields, buf, &out));

  EXPECT_STREQ(out.target_device, "ego");
  EXPECT_EQ(out.command_id, 7u);
  ASSERT_EQ(out.which_body, visio_schema_v1_control_Command_set_calibration_tag);
  const auto& osc = out.body.set_calibration;
  EXPECT_EQ(osc.sensor_kind, visio_schema_v1_control_SetCalibration_SensorKind_CAMERA);
  ASSERT_EQ(osc.which_artifact, visio_schema_v1_control_SetCalibration_intrinsics_tag);
  const auto& oc = osc.artifact.intrinsics;
  EXPECT_EQ(oc.width, 1920u);
  EXPECT_STREQ(oc.distortion_model, "kannala_brandt");
  ASSERT_EQ(oc.D_count, 4u);
  EXPECT_DOUBLE_EQ(oc.D[0], 0.0035);
  ASSERT_EQ(oc.K_count, 9u);
  EXPECT_DOUBLE_EQ(oc.K[8], 9.0);
}

TEST(CalibrationNanopb, SetCalibrationExtrinsicsRoundTrip) {
  visio_schema_v1_control_Command cmd = visio_schema_v1_control_Command_init_zero;
  cmd.which_body = visio_schema_v1_control_Command_set_calibration_tag;
  auto& sc = cmd.body.set_calibration;
  sc.sensor_kind = visio_schema_v1_control_SetCalibration_SensorKind_IMU;
  sc.which_artifact = visio_schema_v1_control_SetCalibration_extrinsics_tag;
  auto& ft = sc.artifact.extrinsics;
  std::snprintf(ft.parent_frame_id, sizeof(ft.parent_frame_id), "cam0");
  std::snprintf(ft.child_frame_id, sizeof(ft.child_frame_id), "imu0");
  ft.has_translation = true;
  ft.translation.x = 0.01; ft.translation.z = -0.05;
  ft.has_rotation = true;
  ft.rotation.w = 1.0;

  std::string buf = Encode(visio_schema_v1_control_Command_fields, cmd);
  visio_schema_v1_control_Command out = visio_schema_v1_control_Command_init_zero;
  ASSERT_TRUE(Decode(visio_schema_v1_control_Command_fields, buf, &out));

  const auto& oft = out.body.set_calibration.artifact.extrinsics;
  EXPECT_STREQ(oft.parent_frame_id, "cam0");
  EXPECT_STREQ(oft.child_frame_id, "imu0");
  EXPECT_DOUBLE_EQ(oft.translation.x, 0.01);
  EXPECT_DOUBLE_EQ(oft.rotation.w, 1.0);
}

// The cam-TCP pose is its own oneof member on the ANCHOR camera (index 0, the
// one `extrinsics` forbids), and shares FrameTransform's static bounds — so it
// too encodes and decodes with no callbacks and no malloc.
TEST(CalibrationNanopb, SetCalibrationTcpExtrinsicsRoundTrip) {
  visio_schema_v1_control_Command cmd = visio_schema_v1_control_Command_init_zero;
  cmd.which_body = visio_schema_v1_control_Command_set_calibration_tag;
  auto& sc = cmd.body.set_calibration;
  sc.sensor_kind = visio_schema_v1_control_SetCalibration_SensorKind_CAMERA;
  sc.sensor_index = 0;
  sc.which_artifact = visio_schema_v1_control_SetCalibration_tcp_extrinsics_tag;
  auto& ft = sc.artifact.tcp_extrinsics;
  std::snprintf(ft.parent_frame_id, sizeof(ft.parent_frame_id), "cam0");
  std::snprintf(ft.child_frame_id, sizeof(ft.child_frame_id), "tcp");
  ft.has_translation = true;
  ft.translation.x = 0.012; ft.translation.z = 0.085;
  ft.has_rotation = true;
  ft.rotation.w = 1.0;

  std::string buf = Encode(visio_schema_v1_control_Command_fields, cmd);
  visio_schema_v1_control_Command out = visio_schema_v1_control_Command_init_zero;
  ASSERT_TRUE(Decode(visio_schema_v1_control_Command_fields, buf, &out));

  const auto& osc = out.body.set_calibration;
  EXPECT_EQ(osc.sensor_kind, visio_schema_v1_control_SetCalibration_SensorKind_CAMERA);
  EXPECT_EQ(osc.sensor_index, 0u);
  ASSERT_EQ(osc.which_artifact, visio_schema_v1_control_SetCalibration_tcp_extrinsics_tag);
  const auto& oft = osc.artifact.tcp_extrinsics;
  EXPECT_STREQ(oft.parent_frame_id, "cam0");
  EXPECT_STREQ(oft.child_frame_id, "tcp");
  EXPECT_DOUBLE_EQ(oft.translation.x, 0.012);
  EXPECT_DOUBLE_EQ(oft.translation.z, 0.085);
  EXPECT_DOUBLE_EQ(oft.rotation.w, 1.0);
}

TEST(CalibrationNanopb, ImuCalibrationNoiseRoundTrip) {
  visio_schema_v1_calibration_ImuCalibration ic =
      visio_schema_v1_calibration_ImuCalibration_init_zero;
  ic.accel_noise_density = 0.008;
  ic.gyro_noise_density = 2.0e-5;
  ic.update_rate_hz = 200.0;
  ic.time_offset_to_cam0_s = -0.0123;

  std::string buf = Encode(visio_schema_v1_calibration_ImuCalibration_fields, ic);
  visio_schema_v1_calibration_ImuCalibration out =
      visio_schema_v1_calibration_ImuCalibration_init_zero;
  ASSERT_TRUE(Decode(visio_schema_v1_calibration_ImuCalibration_fields, buf, &out));

  EXPECT_DOUBLE_EQ(out.accel_noise_density, 0.008);
  EXPECT_DOUBLE_EQ(out.gyro_noise_density, 2.0e-5);
  EXPECT_DOUBLE_EQ(out.update_rate_hz, 200.0);
  EXPECT_DOUBLE_EQ(out.time_offset_to_cam0_s, -0.0123);
}

// A Command targeted at another device is still decodable here (filtering is the
// receiver's job); this asserts target_device is a readable static field now.
TEST(CalibrationNanopb, TargetDeviceIsReadable) {
  visio_schema_v1_control_Command cmd = visio_schema_v1_control_Command_init_zero;
  std::snprintf(cmd.target_device, sizeof(cmd.target_device), "gripper_left");
  std::string buf = Encode(visio_schema_v1_control_Command_fields, cmd);
  visio_schema_v1_control_Command out = visio_schema_v1_control_Command_init_zero;
  ASSERT_TRUE(Decode(visio_schema_v1_control_Command_fields, buf, &out));
  EXPECT_STREQ(out.target_device, "gripper_left");
}

TEST(CalibrationNanopb, MaximumFiducialBundleAndEmptyClearRoundTrip) {
  visio_schema_v1_control_Command cmd = visio_schema_v1_control_Command_init_zero;
  cmd.which_body = visio_schema_v1_control_Command_set_calibration_tag;
  auto& sc = cmd.body.set_calibration;
  sc.sensor_kind = visio_schema_v1_control_SetCalibration_SensorKind_UNIT;
  sc.which_artifact = visio_schema_v1_control_SetCalibration_fiducials_tag;
  auto& bundle = sc.artifact.fiducials;
  bundle.fiducials_count = 32;
  for (pb_size_t i = 0; i < bundle.fiducials_count; ++i) {
    auto& m = bundle.fiducials[i];
    std::memset(m.dictionary, 'D', sizeof(m.dictionary) - 1);
    m.dictionary[sizeof(m.dictionary) - 1] = 0;
    m.marker_id = i;
    m.size_m = .0225;
    m.has_T_cam0_fiducial = true;
    m.T_cam0_fiducial.has_position = true;
    m.T_cam0_fiducial.has_orientation = true;
    m.T_cam0_fiducial.position.x = .01;
    m.T_cam0_fiducial.orientation.w = 1.;
  }
  std::string buf = Encode(visio_schema_v1_control_Command_fields, cmd);
  EXPECT_GT(buf.size(), 2048u);
  visio_schema_v1_control_Command decoded = visio_schema_v1_control_Command_init_zero;
  ASSERT_TRUE(Decode(visio_schema_v1_control_Command_fields, buf, &decoded));
  EXPECT_EQ(decoded.body.set_calibration.artifact.fiducials.fiducials_count, 32u);
  bundle.fiducials_count = 0;
  buf = Encode(visio_schema_v1_control_Command_fields, cmd);
  ASSERT_TRUE(Decode(visio_schema_v1_control_Command_fields, buf, &decoded));
  EXPECT_EQ(decoded.body.set_calibration.which_artifact,
            visio_schema_v1_control_SetCalibration_fiducials_tag);
  EXPECT_EQ(decoded.body.set_calibration.artifact.fiducials.fiducials_count, 0u);
  visio_schema_v1_calibration_FiducialCalibration empty =
      visio_schema_v1_calibration_FiducialCalibration_init_zero;
  EXPECT_TRUE(Encode(visio_schema_v1_calibration_FiducialCalibration_fields, empty).empty());
}
