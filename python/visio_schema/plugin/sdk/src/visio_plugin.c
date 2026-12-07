/* visio_plugin.c - the SDK's side of the ABI: the visio_abi_version export and
 * the conveniences in visio_plugin.h. */
#include "visio_plugin.h"

#include <stdarg.h>
#include <stdio.h>
#include <string.h>

VISIO_EXPORT("visio_abi_version")
uint32_t visio_abi_version(void) { return VISIO_ABI_VERSION; }

int32_t visio_event_read_all(void *buf, uint32_t cap) {
    /* Probe the size by reading one byte past the cap: the payload is never
     * copied twice when it fits. */
    uint8_t *p = (uint8_t *)buf;
    int32_t n = visio_event_read(0, p, cap);
    if (n < 0) return n;
    if ((uint32_t)n == cap) {
        uint8_t extra;
        if (visio_event_read(cap, &extra, 1) > 0) return VISIO_E_LIMIT;
    }
    return n;
}

int32_t visio_output_str(const char *name, const char *schema) {
    return visio_output(name, (uint32_t)strlen(name), schema, (uint32_t)strlen(schema));
}

int32_t visio_logf(int32_t level, const char *fmt, ...) {
    char line[512];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(line, sizeof line, fmt, ap);
    va_end(ap);
    if (n < 0) return VISIO_E_INVALID;
    if ((size_t)n >= sizeof line) n = (int)sizeof line - 1;
    return visio_log(level, line, (uint32_t)n);
}

int32_t visio_play_sound_str(const char *name) {
    return visio_play_sound(name, (uint32_t)strlen(name));
}
