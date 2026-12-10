/* visio_schema/plugin/visio_plugin_host.h - the plugin host core as a C API.
 *
 * For drivers that cannot use the C++ class: the SDK's host runner loads the
 * shared library (libvisio_plugin_host) with ctypes. Same core, same
 * semantics as visio_schema/plugin/host.hpp; the backend is a table of
 * callbacks, all called on the thread that calls into the host.
 *
 * Strings are NUL-terminated UTF-8. Every struct is passed by pointer and
 * copied; nothing the caller passes in is kept. */
#ifndef VISIO_SCHEMA_PLUGIN_VISIO_PLUGIN_HOST_H
#define VISIO_SCHEMA_PLUGIN_VISIO_PLUGIN_HOST_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#if defined(__GNUC__)
#define VPH_API __attribute__((visibility("default")))
#else
#define VPH_API
#endif

/* Bumped when any struct below changes. */
#define VPH_API_VERSION 1

typedef struct vph_host vph_host;

typedef struct vph_manifest {
    const char *id;
    uint32_t abi_version;
    const char *const *outputs; /* Output.topic patterns */
    size_t output_count;
    int32_t network;            /* bool */
    uint32_t memory_kb;
    uint32_t storage_kb;
    const char *const *sounds;  /* the package's sound names */
    size_t sound_count;
} vph_manifest;

typedef struct vph_limits {
    uint32_t stack_kb;
    uint32_t instructions_per_call; /* 0 = unlimited, still counted */
    uint32_t max_http_in_flight;
    uint32_t max_digests_in_flight;
    uint32_t max_output_topics;
    uint32_t max_timers;
    uint32_t max_open_files;
    uint32_t log_lines_per_second;
    uint32_t publish_messages_per_second;
    uint32_t publish_bytes_per_second;
    uint32_t commands_per_second;
    uint64_t queue_bytes;
} vph_limits;

typedef struct vph_counters {
    uint64_t calls;
    uint64_t instructions;
    uint64_t max_instructions_per_call;
    uint64_t init_instructions;
    uint64_t storage_used_bytes;
    uint64_t messages_published;
    uint64_t events_delivered;
    uint64_t events_dropped;
    uint64_t log_lines_dropped;
    uint32_t peak_memory_kb;
    uint32_t traps;
} vph_counters;

/* One /recordings entry. */
typedef struct vph_entry {
    const char *name; /* ignored by stat_recording */
    int32_t is_dir;
    uint64_t size;
    int64_t mtime_ns;
} vph_entry;

typedef struct vph_entries vph_entries;
/* For list_recordings: add one entry (copied). */
VPH_API void vph_entries_add(vph_entries *list, const vph_entry *entry);

/* Everything outside the plugin (host.hpp's Backend). Methods returning int32_t
 * answer an ErrorCode or a non-negative id; those returning int a POSIX errno.
 *
 * For http, `raw` is the encoded HttpRequest as the plugin sent it and
 * `segment_fds[i]` the host fd behind its i-th body segment when that segment
 * is a file, else -1; the core keeps each open until the request's
 * EVENT_HTTP_DONE is posted or http_cancel returns. Digests are computed
 * inline, when the plugin asks. */
typedef struct vph_backend {
    void *ctx;
    const char *device_root; /* "/<device>" */
    int32_t (*announce)(void *ctx, const char *topic, const char *schema);
    int32_t (*publish)(void *ctx, int32_t id, const uint8_t *data, size_t len,
                       int64_t capture_ns);
    int32_t (*command)(void *ctx, uint32_t request_id, const uint8_t *data, size_t len);
    int32_t (*http)(void *ctx, uint32_t request_id, const uint8_t *raw, size_t raw_len,
                    const int32_t *segment_fds, size_t segment_count);
    void (*http_cancel)(void *ctx, uint32_t request_id);
    int32_t (*play_sound)(void *ctx, const char *name);
    void (*log)(void *ctx, int32_t level, const char *line, size_t len);
    int64_t (*monotonic_ns)(void *ctx);
    int64_t (*realtime_ns)(void *ctx);
    int (*list_recordings)(void *ctx, const char *dir, vph_entries *out);
    int (*stat_recording)(void *ctx, const char *path, vph_entry *out);
    int (*open_recording)(void *ctx, const char *path, int *host_fd);
    void (*close_recording)(void *ctx, int host_fd);
    int (*remove_session)(void *ctx, const char *session);
} vph_backend;

VPH_API uint32_t vph_api_version(void);

/* The ABI versions this core runs; returns how many, writing up to `cap`. */
VPH_API size_t vph_abi_versions(uint32_t *out, size_t cap);

/* Null when an argument is missing. */
VPH_API vph_host *vph_create(const vph_backend *backend, const vph_manifest *manifest,
                             const vph_limits *limits, const char *data_dir,
                             const char *config_dir);
VPH_API void vph_destroy(vph_host *host);

/* 1 = running; 0 = stopped, see vph_last_error. */
VPH_API int vph_start(vph_host *host, const uint8_t *module, size_t len);
VPH_API void vph_post(vph_host *host, int32_t kind, int32_t handle, const uint8_t *payload,
                      size_t len, int64_t value);
VPH_API void vph_post_topic(vph_host *host, int32_t handle, const char *topic,
                            const char *schema);
/* 1 while running. */
VPH_API int vph_pump(vph_host *host, size_t max_events);
VPH_API int vph_has_pending(const vph_host *host);
VPH_API int64_t vph_next_timer_ns(const vph_host *host);
VPH_API void vph_revoke(vph_host *host, int host_fd);
VPH_API void vph_shutdown(vph_host *host, int64_t ms_left);

/* 0 new, 1 running, 2 stopped. */
VPH_API int vph_state(const vph_host *host);
VPH_API const char *vph_last_error(const vph_host *host);
VPH_API int vph_exit_code(const vph_host *host);
VPH_API void vph_counters_get(const vph_host *host, vph_counters *out);

/* The module's imports, "module.name" each followed by '\n', into `buf`
 * (truncated to `cap`, NUL-terminated). Returns the length needed without the
 * NUL, or -1 with the error in `buf`. */
VPH_API long vph_module_imports(const uint8_t *module, size_t len, char *buf, size_t cap);
VPH_API int vph_import_allowed(const char *module_dot_name);

#ifdef __cplusplus
}
#endif

#endif /* VISIO_SCHEMA_PLUGIN_VISIO_PLUGIN_HOST_H */
