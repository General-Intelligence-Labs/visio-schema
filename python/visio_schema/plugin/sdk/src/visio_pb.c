/* visio_pb.c - see visio_pb.h. */
#include "visio_pb.h"

#include <string.h>

void visio_pbw_init(visio_pbw *w, void *buf, uint32_t cap) {
    w->buf = (uint8_t *)buf;
    w->cap = cap;
    w->len = 0;
    w->overflow = 0;
}

static uint32_t varint_size(uint64_t v) {
    uint32_t n = 1;
    while (v >= 0x80) {
        v >>= 7;
        n++;
    }
    return n;
}

static void put_varint(visio_pbw *w, uint64_t v) {
    if (w->overflow || w->cap - w->len < varint_size(v)) {
        w->overflow = 1;
        return;
    }
    while (v >= 0x80) {
        w->buf[w->len++] = (uint8_t)(v | 0x80);
        v >>= 7;
    }
    w->buf[w->len++] = (uint8_t)v;
}

void visio_pbw_varint(visio_pbw *w, uint32_t field, uint64_t value) {
    put_varint(w, (uint64_t)field << 3 | VISIO_PB_VARINT);
    put_varint(w, value);
}

void visio_pbw_bytes(visio_pbw *w, uint32_t field, const void *data, uint32_t len) {
    put_varint(w, (uint64_t)field << 3 | VISIO_PB_LEN);
    put_varint(w, len);
    if (w->overflow || w->cap - w->len < len) {
        w->overflow = 1;
        return;
    }
    memcpy(w->buf + w->len, data, len);
    w->len += len;
}

void visio_pbw_str(visio_pbw *w, uint32_t field, const char *s) {
    visio_pbw_bytes(w, field, s, (uint32_t)strlen(s));
}

/* begin writes the tag and one length byte; end widens the length when the
 * body needs more, moving the body up. */
uint32_t visio_pbw_begin(visio_pbw *w, uint32_t field) {
    put_varint(w, (uint64_t)field << 3 | VISIO_PB_LEN);
    put_varint(w, 0);
    return w->len;
}

void visio_pbw_end(visio_pbw *w, uint32_t mark) {
    if (w->overflow) return;
    const uint32_t body = w->len - mark;
    const uint32_t extra = varint_size(body) - 1;
    if (w->cap - w->len < extra) {
        w->overflow = 1;
        return;
    }
    memmove(w->buf + mark + extra, w->buf + mark, body);
    w->len = mark - 1;
    put_varint(w, body);
    w->len += body;
}

void visio_pbr_init(visio_pbr *r, const void *data, uint32_t len) {
    r->p = (const uint8_t *)data;
    r->end = r->p + len;
}

static int get_varint(visio_pbr *r, uint64_t *v) {
    *v = 0;
    for (int shift = 0; shift < 64 && r->p < r->end; shift += 7) {
        const uint8_t b = *r->p++;
        *v |= (uint64_t)(b & 0x7F) << shift;
        if (!(b & 0x80)) return 1;
    }
    return 0;
}

static int get_fixed(visio_pbr *r, uint32_t n, uint64_t *v) {
    if ((uint32_t)(r->end - r->p) < n) return 0;
    *v = 0;
    for (uint32_t i = 0; i < n; i++) *v |= (uint64_t)r->p[i] << (8 * i);
    r->p += n;
    return 1;
}

int visio_pbr_next(visio_pbr *r, visio_pbf *f) {
    if (r->p >= r->end) return 0;
    uint64_t key;
    if (!get_varint(r, &key) || key >> 3 == 0 || key >> 3 > 0x1FFFFFFF) return -1;
    f->field = (uint32_t)(key >> 3);
    f->wire = (uint32_t)(key & 7);
    f->value = 0;
    f->data = 0;
    f->len = 0;
    switch (f->wire) {
        case VISIO_PB_VARINT:
            return get_varint(r, &f->value) ? 1 : -1;
        case VISIO_PB_I64:
            return get_fixed(r, 8, &f->value) ? 1 : -1;
        case VISIO_PB_I32:
            return get_fixed(r, 4, &f->value) ? 1 : -1;
        case VISIO_PB_LEN:
            break;
        default:
            return -1;
    }
    uint64_t len;
    if (!get_varint(r, &len) || len > (uint64_t)(r->end - r->p)) return -1;
    f->data = r->p;
    f->len = (uint32_t)len;
    r->p += len;
    return 1;
}

void visio_pbf_str(const visio_pbf *f, char *out, uint32_t cap) {
    if (cap == 0) return;
    const uint32_t n = f->len < cap - 1 ? f->len : cap - 1;
    if (n) memcpy(out, f->data, n);
    out[n] = '\0';
}
