/* wamr_meter.c - read WAMR's instruction meter back.
 *
 * WASMExecEnv's layout depends on WAMR's build configuration, so this file is
 * compiled with WAMR's own definitions (src/plugin/CMakeLists.txt). The fast
 * interpreter keeps the count in a local; the build patches it to store the
 * count back on every exit to the caller. */
#include "wasm_exec_env.h"

int visio_wamr_instructions_left(struct WASMExecEnv *env) {
    return env->instructions_to_execute; /* wasm_exec_env_t is struct WASMExecEnv * */
}
