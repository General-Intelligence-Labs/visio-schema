/* visio_pb.h - a minimal protobuf writer and reader for the ABI's messages.
 *
 * The requests a plugin builds (HttpRequest, DigestRequest, control.Command)
 * and the answers it reads (HttpResponseHead, HttpDone, DigestDone,
 * CommandResult) are small and flat. nanopb handles them too, but its
 * repeated and string fields are callbacks; this is the short way. Field
 * numbers are the .proto's (plugin/abi.proto, control/command.proto).
 *
 *     uint8_t buf[1024];
 *     visio_pbw w;
 *     visio_pbw_init(&w, buf, sizeof buf);
 *     visio_pbw_str(&w, 1, "PUT");                 // HttpRequest.method
 *     uint32_t h = visio_pbw_begin(&w, 3);         // HttpRequest.headers
 *     visio_pbw_str(&w, 1, "Content-Type");
 *     visio_pbw_str(&w, 2, "application/octet-stream");
 *     visio_pbw_end(&w, h);
 *     if (!w.overflow) visio_http_request(buf, w.len);
 */
#ifndef VISIO_PB_H
#define VISIO_PB_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Wire types. */
enum { VISIO_PB_VARINT = 0, VISIO_PB_I64 = 1, VISIO_PB_LEN = 2, VISIO_PB_I32 = 5 };

typedef struct {
    uint8_t *buf;
    uint32_t cap;
    uint32_t len;
    int overflow; /* set once anything did not fit; the message is then unusable */
} visio_pbw;

void visio_pbw_init(visio_pbw *w, void *buf, uint32_t cap);
void visio_pbw_varint(visio_pbw *w, uint32_t field, uint64_t value);
void visio_pbw_bytes(visio_pbw *w, uint32_t field, const void *data, uint32_t len);
void visio_pbw_str(visio_pbw *w, uint32_t field, const char *s);
/* A nested message: fields written between begin and end are its body. */
uint32_t visio_pbw_begin(visio_pbw *w, uint32_t field);
void visio_pbw_end(visio_pbw *w, uint32_t mark);

typedef struct {
    const uint8_t *p;
    const uint8_t *end;
} visio_pbr;

typedef struct {
    uint32_t field;
    uint32_t wire;
    uint64_t value;      /* VARINT, I64 and I32 */
    const uint8_t *data; /* LEN: the bytes, a string or a nested message */
    uint32_t len;
} visio_pbf;

void visio_pbr_init(visio_pbr *r, const void *data, uint32_t len);
/* The next field: 1, 0 at the end, -1 for a malformed message. */
int visio_pbr_next(visio_pbr *r, visio_pbf *f);
/* Copy a LEN field into `out` as a NUL-terminated string, cut to fit. */
void visio_pbf_str(const visio_pbf *f, char *out, uint32_t cap);

#ifdef __cplusplus
}
#endif

#endif /* VISIO_PB_H */
