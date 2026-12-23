# The plugin host core (visio_schema/plugin/host.hpp) and WAMR, in a directory
# of their own: WAMR's runtime_lib.cmake sets directory-wide definitions and
# include paths that must not reach the wire library's targets.
#
#   visio_plugin_package  static: the package rules and limit profiles, no
#                         WAMR (package/CMakeLists.txt)
#   visio_plugin_core     static: the core + WAMR, for the device's plugin runtime
#   visio_plugin_host     shared: the core, the package rules and the C API,
#                         for the SDK's ctypes host runner
#                         (libvisio_plugin_host.so / .dylib)
#
# Configurable on its own too (`make plugin-host`): it needs neither OpenSSL
# nor the wire library, only nanopb and `make gen`'s plugin bindings.
cmake_minimum_required(VERSION 3.20)
project(visio_plugin_host C CXX ASM)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)  # the core goes into a shared library

# First, so that WAMR's directory-wide settings below never reach it.
add_subdirectory(package)

set(WAMR_ROOT_DIR "${CMAKE_CURRENT_SOURCE_DIR}/../../../third_party/wamr")
if(NOT EXISTS "${WAMR_ROOT_DIR}/build-scripts/runtime_lib.cmake")
  message(FATAL_ERROR "WAMR submodule not initialized; run: git submodule update --init third_party/wamr")
endif()

# ---- WAMR: the fast interpreter, metered, and nothing else -------------------
# Interpreter only (no AOT, no JIT): the instruction meter is what makes a
# host run's counts the device's counts. No libc-wasi or builtin libc: the
# core serves the WASI subset itself. No threads, SIMD or multi-module.
# Software bounds checks: no signal handlers or guard pages in a process the
# core shares (the SDK's Python runner, the device), and the same behaviour on 32 and 64 bit.
if(NOT DEFINED WAMR_BUILD_TARGET)
  string(TOLOWER "${CMAKE_SYSTEM_PROCESSOR}" _proc)
  if(_proc MATCHES "^(x86_64|amd64)$")
    set(WAMR_BUILD_TARGET "X86_64")
  elseif(_proc MATCHES "^(aarch64|arm64)$")
    set(WAMR_BUILD_TARGET "AARCH64")
  elseif(_proc MATCHES "^arm")
    set(WAMR_BUILD_TARGET "ARMV7_VFP")
  elseif(_proc MATCHES "^(i.86|x86)$")
    set(WAMR_BUILD_TARGET "X86_32")
  else()
    message(FATAL_ERROR "no WAMR target for processor '${CMAKE_SYSTEM_PROCESSOR}'; set WAMR_BUILD_TARGET")
  endif()
endif()
string(TOLOWER "${CMAKE_SYSTEM_NAME}" WAMR_BUILD_PLATFORM)
set(WAMR_BUILD_INTERP 1)
set(WAMR_BUILD_FAST_INTERP 1)
set(WAMR_BUILD_AOT 0)
set(WAMR_BUILD_JIT 0)
set(WAMR_BUILD_FAST_JIT 0)
set(WAMR_BUILD_LIBC_BUILTIN 0)
set(WAMR_BUILD_LIBC_WASI 0)
set(WAMR_BUILD_LIB_PTHREAD 0)
set(WAMR_BUILD_THREAD_MGR 0)
set(WAMR_BUILD_MULTI_MODULE 0)
set(WAMR_BUILD_SHARED_MEMORY 0)
set(WAMR_BUILD_SIMD 0)
set(WAMR_BUILD_REF_TYPES 1)
set(WAMR_BUILD_BULK_MEMORY 1)
set(WAMR_BUILD_INSTRUCTION_METERING 1)
set(WAMR_DISABLE_HW_BOUND_CHECK 1)
set(WAMR_DISABLE_STACK_HW_BOUND_CHECK 1)
include("${WAMR_ROOT_DIR}/build-scripts/runtime_lib.cmake")

# The fast interpreter keeps the instruction count in a local and never stores
# it back, so a caller cannot see how much a call used. Build a copy that
# stores it on both ways back to the caller: the normal return and a trap.
set(_interp "${WAMR_ROOT_DIR}/core/iwasm/interpreter/wasm_interp_fast.c")
file(READ "${_interp}" _src)
set(_store "\n#if WASM_ENABLE_INSTRUCTION_METERING != 0\n    if (exec_env) exec_env->instructions_to_execute = instructions_left;\n#endif\n")
foreach(_exit
    "        if (!prev_frame->ip)\n            /* Called from native. */\n            return;\n"
    "    got_exception:\n        SYNC_ALL_TO_FRAME();\n        return;\n")
  string(FIND "${_src}" "${_exit}" _at)
  if(_at EQUAL -1)
    message(FATAL_ERROR "wasm_interp_fast.c changed: the instruction meter patch no longer applies")
  endif()
  string(REPLACE "return;\n" "{${_store}            return;\n        }\n" _patched_exit "${_exit}")
  string(REPLACE "${_exit}" "${_patched_exit}" _src "${_src}")
endforeach()
# Its relative includes must still resolve from the build directory.
string(REPLACE "#include \"../common/" "#include \"${WAMR_ROOT_DIR}/core/iwasm/common/" _src "${_src}")
set(_patched "${CMAKE_CURRENT_BINARY_DIR}/wasm_interp_fast_metered.c")
file(WRITE "${_patched}.new" "${_src}")
execute_process(COMMAND "${CMAKE_COMMAND}" -E copy_if_different "${_patched}.new" "${_patched}")
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${_interp}")
list(FILTER WAMR_RUNTIME_LIB_SOURCE EXCLUDE REGEX "/interpreter/wasm_interp_fast\\.c$")
list(APPEND WAMR_RUNTIME_LIB_SOURCE "${_patched}")

add_library(visio_wamr STATIC ${WAMR_RUNTIME_LIB_SOURCE} wamr_meter.c)
target_include_directories(visio_wamr PUBLIC "${WAMR_ROOT_DIR}/core/iwasm/include")
target_link_libraries(visio_wamr PUBLIC ${CMAKE_DL_LIBS} m)
if(NOT APPLE)
  target_link_libraries(visio_wamr PUBLIC pthread)
endif()
# WAMR's own sources are not ours to keep warning-clean.
target_compile_options(visio_wamr PRIVATE -w)
if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
  # Its native-call trampoline (.s) carries no .note.GNU-stack.
  target_compile_options(visio_wamr PRIVATE $<$<COMPILE_LANGUAGE:ASM>:-Wa,--noexecstack>)
endif()

# ---- the core ---------------------------------------------------------------
set(VISIO_PLUGIN_CORE_SOURCES
  host.cc
  abi.cc
  wasi.cc
  files.cc
  requests.cc
  digest.cc
)
add_library(visio_plugin_core STATIC ${VISIO_PLUGIN_CORE_SOURCES})
target_include_directories(visio_plugin_core
  PUBLIC "${CMAKE_CURRENT_SOURCE_DIR}/../../include"
  PRIVATE "${CMAKE_CURRENT_SOURCE_DIR}/..")
target_link_libraries(visio_plugin_core PUBLIC visio_wamr)
target_compile_features(visio_plugin_core PUBLIC cxx_std_17)
target_compile_options(visio_plugin_core PRIVATE -Wall -Wextra)
add_library(visio::plugin_core ALIAS visio_plugin_core)

# ---- the C API, as a shared library for ctypes ------------------------------
# The package rules decode with nanopb: this library is a final link, so it
# carries nanopb's runtime and the plugin bindings itself.
add_library(visio_plugin_host SHARED c_api.cc c_api_package.cc ${VISIO_PLUGIN_NANOPB_SOURCES})
target_include_directories(visio_plugin_host PRIVATE "${CMAKE_CURRENT_SOURCE_DIR}/..")
target_link_libraries(visio_plugin_host PRIVATE visio_plugin_core visio_plugin_package)
set_target_properties(visio_plugin_host PROPERTIES
  C_VISIBILITY_PRESET hidden
  CXX_VISIBILITY_PRESET hidden
  VISIBILITY_INLINES_HIDDEN ON)
target_compile_options(visio_plugin_host PRIVATE -Wall -Wextra)
if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
  # Only vph_* leaves the library: not WAMR, not the core, not libstdc++.
  target_link_options(visio_plugin_host PRIVATE -Wl,--exclude-libs,ALL)
endif()
