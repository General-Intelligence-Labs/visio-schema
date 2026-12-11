# visio_plugin_package: the package rules (visio_schema/plugin/package.hpp)
# and the limit profile reader (profile.hpp). No WAMR: the firmware daemon,
# which carries no interpreter, checks packages with these same files.
#
# Added before WAMR's runtime_lib.cmake, so none of its directory-wide
# definitions reach these targets.
#
# The rules decode with nanopb and the generated plugin bindings but do not
# carry them: the final link supplies nanopb's runtime, compiled with
# PB_ENABLE_MALLOC, and the plugin bindings (manifest.pb.c,
# control/plugin.pb.c), so a binary that already has them (the wire library,
# the firmware) does not get a second copy. VISIO_PLUGIN_NANOPB_SOURCES
# lists what a link that has neither must add.
set(_root "${CMAKE_CURRENT_SOURCE_DIR}/../../../..")
set(_nanopb "${_root}/third_party/nanopb")
set(_gen "${_root}/cpp/generated_nanopb")
if(NOT EXISTS "${_gen}/visio_schema/v1/plugin/manifest.pb.c")
  message(FATAL_ERROR "nanopb bindings not found at ${_gen}: run `make gen` in visio-schema")
endif()

set(VISIO_PLUGIN_NANOPB_SOURCES
  "${_nanopb}/pb_common.c"
  "${_nanopb}/pb_encode.c"
  "${_nanopb}/pb_decode.c"
  "${_gen}/visio_schema/v1/plugin/manifest.pb.c"
  "${_gen}/visio_schema/v1/control/plugin.pb.c"
  PARENT_SCOPE)

add_library(visio_plugin_package STATIC
  manifest.cc
  walk.cc
  checks.cc
  limits.cc
  profile.cc)
target_include_directories(visio_plugin_package PUBLIC
  "${_root}/cpp/include" "${_nanopb}" "${_gen}")
target_compile_definitions(visio_plugin_package PUBLIC PB_ENABLE_MALLOC)
target_compile_features(visio_plugin_package PUBLIC cxx_std_17)
target_compile_options(visio_plugin_package PRIVATE -Wall -Wextra)
add_library(visio::plugin_package ALIAS visio_plugin_package)
