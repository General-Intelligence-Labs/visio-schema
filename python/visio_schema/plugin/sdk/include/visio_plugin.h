/* visio_plugin.h - the Visio plugin ABI, for C and C++ plugins.
 *
 * A plugin is a WebAssembly reactor module (wasm32-wasip1, -mexec-model=
 * reactor) that exports three functions and imports module "visio" and a WASI
 * subset (docs/plugin/abi.md, docs/plugin/environment.md). Define the two
 * declared at the end of this header, visio_init and visio_event; the SDK's
 * visio_plugin.c exports the third, visio_abi_version.
 *
 * The numbers below are visio_schema.v1.plugin's enums (plugin/abi.proto) and
 * foxglove.Log.Level; the SDK's tests check them against the proto. */
#ifndef VISIO_PLUGIN_H
#define VISIO_PLUGIN_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* The ABI this header describes. 0 is the unstable preview. */
#define VISIO_ABI_VERSION 0

/* EventKind: the `kind` argument of visio_event. Ignore kinds you do not know. */
enum {
    VISIO_EVENT_TOPIC = 1,          /* handle: topic; payload: TopicInfo */
    VISIO_EVENT_MESSAGE = 2,        /* handle: topic; payload: the message; value: capture ns */
    VISIO_EVENT_COMMAND_RESULT = 3, /* handle: request id; payload: control.CommandResult */
    VISIO_EVENT_HTTP_HEAD = 4,      /* handle: request id; payload: HttpResponseHead */
    VISIO_EVENT_HTTP_BODY = 5,      /* handle: request id; payload: the next body bytes */
    VISIO_EVENT_HTTP_DONE = 6,      /* handle: request id; payload: HttpDone; the last */
    VISIO_EVENT_TIMER = 7,          /* handle: timer id */
    VISIO_EVENT_CONFIG_CHANGED = 8, /* the settings under /config changed */
    VISIO_EVENT_SHUTDOWN = 9,       /* value: milliseconds left to save state */
    VISIO_EVENT_DIGEST_DONE = 10    /* handle: request id; payload: DigestDone */
};

/* ErrorCode: what an import returns when it fails (always negative). */
enum {
    VISIO_OK = 0,
    VISIO_E_PERMISSION = -1,  /* the manifest does not allow it */
    VISIO_E_LIMIT = -2,       /* a limit is reached: retry later or ask for less */
    VISIO_E_INVALID = -3,     /* a malformed argument or an unknown handle */
    VISIO_E_OFFLINE = -4,     /* no network */
    VISIO_E_BUSY = -5,        /* the device refuses it for now */
    VISIO_E_UNSUPPORTED = -6, /* this device lacks a required feature or a speaker */
    VISIO_E_TIMEOUT = -7,     /* the request's timeout passed */
    VISIO_E_NETWORK = -8,     /* connection, TLS or protocol failure */
    VISIO_E_IO = -9           /* a file could not be read */
};

/* foxglove.Log.Level, for visio_log. */
enum {
    VISIO_LOG_DEBUG = 1,
    VISIO_LOG_INFO = 2,
    VISIO_LOG_WARNING = 3,
    VISIO_LOG_ERROR = 4,
    VISIO_LOG_FATAL = 5
};

/* DigestAlgorithm, for DigestRequest and HttpRequest.body_digests. */
enum {
    VISIO_DIGEST_SHA256 = 1,
    VISIO_DIGEST_MD5 = 2,
    VISIO_DIGEST_CRC32 = 3,
    VISIO_DIGEST_CRC32C = 4,
    VISIO_DIGEST_CRC64_ECMA = 5
};

#if defined(__wasm__)
#define VISIO_IMPORT(name) __attribute__((import_module("visio"), import_name(name)))
#define VISIO_EXPORT(name) __attribute__((export_name(name)))
#else
#define VISIO_IMPORT(name)
#define VISIO_EXPORT(name)
#endif

/* ---- the imports (module "visio") -------------------------------------------
 * Strings and messages are pointer + length. Structured arguments are encoded
 * protobuf from plugin/abi.proto. A negative return is an error code above.
 * Nothing blocks: requests return an id and complete as events. */

/* Copy the current event's payload from `offset`; only during visio_event.
 * Returns the bytes copied (fewer at the end, 0 past it). */
VISIO_IMPORT("event_read")
int32_t visio_event_read(uint32_t offset, void *buf, uint32_t len);

/* An output topic, /<device>/plugin/<name>; `name` must match a manifest
 * output. Returns its handle; the same name returns the same handle. */
VISIO_IMPORT("output")
int32_t visio_output(const char *name, uint32_t name_len, const char *schema,
                     uint32_t schema_len);

/* Publish an encoded message. capture_ns: the input's capture time for derived
 * data, 0 = now. */
VISIO_IMPORT("publish")
int32_t visio_publish(int32_t handle, const void *data, uint32_t len, int64_t capture_ns);

/* An encoded control.Command, any the phone app may send, to this device
 * unless its target_device names another. Returns a request id; the answer
 * arrives as VISIO_EVENT_COMMAND_RESULT. */
VISIO_IMPORT("command")
int32_t visio_command(const void *command, uint32_t len);

/* An encoded HttpRequest (needs the manifest's network permission). Returns a
 * request id; HEAD, BODY... and DONE events follow. */
VISIO_IMPORT("http_request")
int32_t visio_http_request(const void *request, uint32_t len);

/* No further events for that request. */
VISIO_IMPORT("http_cancel")
int32_t visio_http_cancel(int32_t id);

/* An encoded DigestRequest. Returns a request id; VISIO_EVENT_DIGEST_DONE follows. */
VISIO_IMPORT("digest")
int32_t visio_digest(const void *request, uint32_t len);

/* A timer: VISIO_EVENT_TIMER after delay_ms, then every period_ms (0 = once). */
VISIO_IMPORT("timer")
int32_t visio_timer(uint32_t delay_ms, uint32_t period_ms);

VISIO_IMPORT("timer_cancel")
int32_t visio_timer_cancel(int32_t id);

/* A line on /<device>/plugin/log (foxglove.Log), rate-limited. stdout and
 * stderr land there too. */
VISIO_IMPORT("log")
int32_t visio_log(int32_t level, const char *msg, uint32_t len);

/* Queue one of the package's sounds at the notice volume. */
VISIO_IMPORT("play_sound")
int32_t visio_play_sound(const char *name, uint32_t len);

/* ---- the exports: the plugin defines these two ----------------------------- */

/* Once, after the module is instantiated: /data, /config and /recordings are
 * open, settings are readable. Return 0 to run; anything else fails the start. */
VISIO_EXPORT("visio_init")
int32_t visio_init(void);

/* Each event, one at a time. Read its payload with visio_event_read. */
VISIO_EXPORT("visio_event")
void visio_event(int32_t kind, int32_t handle, int32_t size, int64_t value);

/* ---- conveniences (visio_plugin.c) ------------------------------------------ */

/* The current event's whole payload into `buf`. Returns its size, or
 * VISIO_E_LIMIT when it is larger than `cap` (buf then holds its start). */
int32_t visio_event_read_all(void *buf, uint32_t cap);

/* visio_output with NUL-terminated strings. */
int32_t visio_output_str(const char *name, const char *schema);

/* printf to the log at `level`. */
int32_t visio_logf(int32_t level, const char *fmt, ...) __attribute__((format(printf, 2, 3)));

/* visio_play_sound with a NUL-terminated name. */
int32_t visio_play_sound_str(const char *name);

#ifdef __cplusplus
}
#endif

#endif /* VISIO_PLUGIN_H */
