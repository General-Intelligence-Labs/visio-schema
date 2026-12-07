/* visio_sha256.h - SHA-256 and HMAC-SHA256, for signing requests (AWS
 * SigV4 and the like) inside a plugin.
 *
 * For a file's digest, ask the runtime instead (visio_digest, or an
 * HttpRequest's body_digests): it reads the file natively, once, without the
 * bytes entering the plugin. This is for the small strings a signature
 * covers. */
#ifndef VISIO_SHA256_H
#define VISIO_SHA256_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define VISIO_SHA256_SIZE 32

typedef struct {
    uint32_t state[8];
    uint64_t bytes;
    uint8_t block[64];
    uint32_t used;
} visio_sha256_ctx;

void visio_sha256_init(visio_sha256_ctx *c);
void visio_sha256_update(visio_sha256_ctx *c, const void *data, size_t len);
void visio_sha256_final(visio_sha256_ctx *c, uint8_t out[VISIO_SHA256_SIZE]);

void visio_sha256(const void *data, size_t len, uint8_t out[VISIO_SHA256_SIZE]);
void visio_hmac_sha256(const void *key, size_t key_len, const void *msg, size_t msg_len,
                       uint8_t out[VISIO_SHA256_SIZE]);
/* Lowercase hex of `len` bytes into `out` (2 * len + 1 bytes). */
void visio_hex(const uint8_t *data, size_t len, char *out);

#ifdef __cplusplus
}
#endif

#endif /* VISIO_SHA256_H */
