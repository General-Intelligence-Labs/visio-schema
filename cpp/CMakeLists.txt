cmake_minimum_required(VERSION 3.20)
project(visio_schema CXX C)

set(CMAKE_CXX_STANDARD 17)  # embeddable target is gcc 8.3 / C++17 (no <span>)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)

if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE RelWithDebInfo)
endif()

# The embeddable wire library is nanopb-only — no full libprotobuf, no abseil —
# so it cross-compiles for the embedded target (uClibc armv7). The wire
# codec only (de)serializes the Header, but a device ORIGINATES payloads (camera
# frames, IMU/encoder batches, DeviceInfo, ...) and needs their nanopb structs
# too — so we compile the WHOLE generated tree. Per-field encoding (zero-copy
# callback for big blobs, bounded inline for small fields, pointer for the
# once-per-run DeviceInfo Response) is set in proto/nanopb.options. Host-side
# full-protobuf tooling lives in the Python package.

set(NANOPB_DIR "${CMAKE_CURRENT_SOURCE_DIR}/../third_party/nanopb")
set(NANOPB_GEN "${CMAKE_CURRENT_SOURCE_DIR}/generated_nanopb")

if(NOT EXISTS "${NANOPB_GEN}/visio_schema/v1/wire/header.pb.h")
  message(FATAL_ERROR
    "nanopb bindings not found at ${NANOPB_GEN}. Run `make gen` first.")
endif()
if(NOT EXISTS "${NANOPB_DIR}/pb_encode.c")
  message(FATAL_ERROR
    "nanopb runtime not found at ${NANOPB_DIR}. "
    "Run `git submodule update --init third_party/nanopb`.")
endif()

# ---- vendored mcap (header-only) -------------------------------------------
# The MCAP C++ writer, lz4/zstd compiled out (we only ever use Compression::None)
# so the recording layer cross-compiles for the device with no extra deps. The
# .inl implementation is pulled into mcap_writer.cc alone, and mcap_writer.hpp
# does NOT expose any mcap type, so this include stays PRIVATE to the library.
# Header-only mcap submodule, pinned to v1.4.1 (see .gitmodules for the pin).
set(MCAP_INCLUDE_DIR "${CMAKE_CURRENT_SOURCE_DIR}/../third_party/mcap/cpp/mcap/include")
if(NOT EXISTS "${MCAP_INCLUDE_DIR}/mcap/writer.hpp")
  message(FATAL_ERROR "mcap submodule not initialized; run: git submodule update --init third_party/mcap")
endif()

# Every generated payload type, not just the Header. CONFIGURE_DEPENDS re-globs
# when the set changes (e.g. a new proto added to the schema).
file(GLOB_RECURSE NANOPB_GEN_SRCS CONFIGURE_DEPENDS "${NANOPB_GEN}/*.pb.c")

add_library(visio_schema STATIC
  # nanopb runtime
  "${NANOPB_DIR}/pb_encode.c"
  "${NANOPB_DIR}/pb_decode.c"
  "${NANOPB_DIR}/pb_common.c"
  # nanopb-generated bindings for the whole schema (Header + all payloads)
  ${NANOPB_GEN_SRCS}
  # where the library reports what it notices (visio_schema/log.hpp)
  src/log.cc
  # hand-written codec
  src/codec/crc16.cc
  src/codec/cobs.cc
  src/codec/frame.cc
  # routing (id<->Channel table) + the MCAP container codec + its writer sink
  # + the sink's write-time read-back (verify the media against RAM)
  src/routing/registry.cc
  src/mcap/storage.cc
  src/mcap/writer/parts.cc
  src/mcap/writer/record.cc
  src/mcap/writer/continuation.cc
  src/mcap/writer_endpoint.cc
  src/mcap/writer_endpoint_start.cc
  src/mcap/payload_arena.cc
  src/mcap/span_readback.cc
  src/mcap/part_readback_file.cc
  # transport: links + endpoints + framing
  src/transport/link.cc
  src/transport/framing.cc
  src/transport/framed_outbox.cc
  src/transport/framed_fd.cc
  src/transport/framed_fd_outbound.cc
  src/transport/serial.cc
  src/transport/tcp.cc
)
# ---- VREC recording encryption ---------------------------------------------
# Always built. It was briefly a default-OFF option, which was wrong twice
# over: the PyPI wheel hand-lists its sources in python/setup.py and compiles
# neither this file nor the writer, so nothing was being kept dependency-free;
# and a build flag that silently decides whether recordings are encrypted is a
# foot-gun — one forgotten -D and a customer image ships plaintext with no
# signal anywhere. The recorder asks for a key or it does not; that is a
# runtime decision the device reports in DeviceState, not a compile-time one.
#
# The cost is one dependency: OpenSSL. visio-embedded already links -lcrypto
# for sigv4 and the OTA envelope, and the device sysroots stage it.
find_package(OpenSSL REQUIRED)
target_sources(visio_schema PRIVATE src/mcap/recording_crypto.cc)
target_link_libraries(visio_schema PUBLIC OpenSSL::Crypto)

target_include_directories(visio_schema PUBLIC
  "${NANOPB_DIR}"
  "${NANOPB_GEN}"
  "${CMAKE_CURRENT_SOURCE_DIR}/include"
)
# mcap is an implementation detail of mcap_writer.cc (the header hides it).
target_include_directories(visio_schema PRIVATE "${MCAP_INCLUDE_DIR}")
# src/mcap/writer's pieces reach the mcap module's private headers by path
# from src ("mcap/file_sync.hpp"), never by a relative one.
target_include_directories(visio_schema PRIVATE
  "${CMAKE_CURRENT_SOURCE_DIR}/src")
# DeviceInfo (its repeated Channel list + each Channel's strings/bytes) uses
# nanopb FT_POINTER fields, which require malloc support to encode/decode.
# PUBLIC so pb_decode.c, the generated *.pb.c, and every consumer (the
# DeviceInfoService encode/decode + pb_release) compile with the same ABI.
target_compile_definitions(visio_schema PUBLIC PB_ENABLE_MALLOC)
add_library(visio::schema ALIAS visio_schema)

# ---- the plugin host core (WAMR) ---------------------------------------------
# On for this repo's own builds (tests, `make plugin-host`); off for a consumer
# unless it asks, as the firmware does for umi_plugin.
if(CMAKE_SOURCE_DIR STREQUAL CMAKE_CURRENT_SOURCE_DIR)
  set(_plugin_host_default ON)
else()
  set(_plugin_host_default OFF)
endif()
option(VISIO_SCHEMA_PLUGIN_HOST "Build the plugin host core (WAMR)" ${_plugin_host_default})
if(VISIO_SCHEMA_PLUGIN_HOST)
  add_subdirectory(src/plugin)
endif()

# ---- tests (top-level host builds only; skipped when cross-compiling) -------
if(CMAKE_SOURCE_DIR STREQUAL CMAKE_CURRENT_SOURCE_DIR AND NOT CMAKE_CROSSCOMPILING)
  include(FetchContent)
  # Older supported CMake versions preserve archive timestamps by default.
  set(GOOGLETEST_TIMESTAMP_ARGS)
  if(CMAKE_VERSION VERSION_GREATER_EQUAL 3.24)
    set(GOOGLETEST_TIMESTAMP_ARGS DOWNLOAD_EXTRACT_TIMESTAMP TRUE)
  endif()
  FetchContent_Declare(
    googletest
    URL https://github.com/google/googletest/archive/refs/tags/v1.15.2.tar.gz
    URL_HASH SHA256=7b42b4d6ed48810c5362c265a17faebe90dc2373c885e5216439d37927f02926
    ${GOOGLETEST_TIMESTAMP_ARGS}
  )
  set(gtest_force_shared_crt ON CACHE BOOL "" FORCE)
  FetchContent_MakeAvailable(googletest)

  enable_testing()
  include(GoogleTest)

  add_executable(visio_schema_tests
    tests/test_crc16.cc
    tests/test_crc64.cc
    tests/test_cobs.cc
    tests/test_frame_roundtrip.cc
    tests/test_channel_registry.cc
    tests/test_mcap_writer.cc
    tests/test_mcap_video_count.cc
    tests/test_mcap_writer_storage.cc
    tests/test_part_outcome.cc
    tests/test_mcap_writer_endpoint.cc
    tests/test_mcap_writer_endpoint_arena.cc
    tests/test_payload_arena.cc
    tests/test_mcap_readback.cc
    tests/test_mcap_readback_faults.cc
    tests/test_io.cc
    tests/test_io_work.cc
    tests/test_wake_fd.cc
    tests/test_message_inbox.cc
    tests/test_framed_outbox.cc
    tests/test_reliable_generation.cc
    tests/test_drop_evidence.cc
    tests/test_frame_once.cc
    tests/test_framed_fast_path.cc
    tests/test_topic_match.cc
    tests/test_log.cc
    tests/test_golden_vectors.cc
    tests/test_time_history.cc
    tests/test_ota_vectors.cc
    tests/test_wire_recordings.cc
    tests/test_wire_ota_quiesce.cc
    tests/test_image.cc
    tests/test_calibration_nanopb.cc
    tests/test_control_nanopb.cc
    tests/test_camera_sensor.cc
    tests/test_sensor_nanopb.cc
    tests/test_service_thread.cc
    tests/test_monotonic_cv.cc
    tests/test_tcp_io.cc
    tests/test_backpressure.cc
    tests/test_frame_priority.cc
    tests/test_serial_watchdog.cc
    tests/test_endpoint_reconnect.cc
  )
  target_sources(visio_schema_tests PRIVATE tests/test_recording_crypto.cc)
  # The private part-outcome header is unit-tested on its own.
  target_include_directories(visio_schema_tests PRIVATE "${MCAP_INCLUDE_DIR}"
    "${CMAKE_CURRENT_SOURCE_DIR}/src/mcap")
  target_link_libraries(visio_schema_tests
    PRIVATE visio_schema GTest::gtest GTest::gtest_main ${CMAKE_DL_LIBS})
  # Path to the committed cross-language byte fixtures (shared with the Python
  # golden-vector test) so the test loads them at runtime.
  target_compile_definitions(visio_schema_tests PRIVATE
    VISIO_GOLDEN_DIR="${CMAKE_CURRENT_SOURCE_DIR}/../tests/golden")
  # Bound each test so a hung endpoint/thread join fails the test instead of
  # wedging CI (these tests spawn I/O threads + ptys/sockets).
  gtest_discover_tests(visio_schema_tests PROPERTIES TIMEOUT 60)

  # The plugin host core's own pieces: no plugin module needed. Whole plugins
  # run through the core in the SDK's tests (python/tests/plugin).
  if(VISIO_SCHEMA_PLUGIN_HOST)
    add_executable(visio_plugin_tests
      tests/plugin/test_digest.cc
      tests/plugin/test_files.cc
      tests/plugin/test_requests.cc)
    target_include_directories(visio_plugin_tests PRIVATE "${CMAKE_CURRENT_SOURCE_DIR}/src")
    target_link_libraries(visio_plugin_tests PRIVATE visio_plugin_core GTest::gtest_main)
    gtest_discover_tests(visio_plugin_tests PROPERTIES TIMEOUT 30)

    # The package rules and limit profiles: no WAMR, as the firmware daemon
    # builds them. The wire library supplies nanopb and the plugin bindings.
    add_executable(visio_plugin_package_tests
      tests/plugin/test_package.cc
      tests/plugin/test_profile.cc)
    target_include_directories(visio_plugin_package_tests PRIVATE
      "${CMAKE_CURRENT_SOURCE_DIR}/tests")
    target_link_libraries(visio_plugin_package_tests
      PRIVATE visio_plugin_package visio_schema GTest::gtest_main)
    target_compile_definitions(visio_plugin_package_tests PRIVATE
      VISIO_GOLDEN_DIR="${CMAKE_CURRENT_SOURCE_DIR}/../tests/golden"
      PLUGIN_PROFILE_DIR="${CMAKE_CURRENT_SOURCE_DIR}/../python/visio_schema/plugin/sdk/limits")
    gtest_discover_tests(visio_plugin_package_tests PROPERTIES TIMEOUT 30)
  endif()

  # The firmware fault contracts use Linux /proc and libc interposition.
  # Isolate them from the portable functional suite (also run on macOS).
  # Strict assertions intentionally expose current recording error gaps.
  if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
    add_executable(visio_schema_mcap_io_tests
      tests/test_mcap_io_contract.cc tests/mcap_io_fault.cc)
    target_include_directories(visio_schema_mcap_io_tests PRIVATE
      "${MCAP_INCLUDE_DIR}")
    target_link_options(visio_schema_mcap_io_tests PRIVATE
      -Wl,--wrap=_Znwm -Wl,--wrap=_ZdlPv -Wl,--wrap=_ZdlPvm)
    target_link_libraries(visio_schema_mcap_io_tests PRIVATE
      visio_schema GTest::gtest_main ${CMAKE_DL_LIBS})
    gtest_discover_tests(visio_schema_mcap_io_tests PROPERTIES TIMEOUT 30)

    # Keep the actual arena syscall wrapper out of all other test targets.
    add_executable(visio_schema_mcap_arena_boundary_tests
      tests/test_mcap_arena_boundary.cc tests/mcap_arena_boundary.cc
      tests/test_mcap_memory.cc tests/test_prepared_writer.cc
      tests/test_write_work.cc)
    target_include_directories(visio_schema_mcap_arena_boundary_tests PRIVATE
      "${MCAP_INCLUDE_DIR}")
    target_link_libraries(visio_schema_mcap_arena_boundary_tests PRIVATE
      visio_schema GTest::gtest_main pthread ${CMAKE_DL_LIBS})
    target_link_options(visio_schema_mcap_arena_boundary_tests PRIVATE
      -Wl,--wrap=madvise -Wl,--wrap=pthread_cond_wait)
    gtest_discover_tests(visio_schema_mcap_arena_boundary_tests
      PROPERTIES TIMEOUT 20)
  endif()
endif()
