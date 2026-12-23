/* recording_uploader - uploads every recording part to a bucket, fast.
 *
 * ===========================================================================
 * What this plugin does
 * ===========================================================================
 *
 * Every file of every recorded session on the card (the .mcap parts and the
 * session's metadata) is uploaded to an object store, one HTTP PUT per file,
 * at the key "<prefix><session>/<file>". Each upload is checked against the
 * checksum the store reports, and listed in a ledger in /data so it is never
 * sent twice. Optionally, a session is deleted from the card once every file
 * of it is confirmed.
 *
 *   destination  an S3-compatible bucket (AWS S3, Aliyun OSS, Google Cloud
 *                Storage's XML API, MinIO...), signed with AWS SigV4; or,
 *                when no bucket is set, a plain HTTP PUT to the endpoint
 *                with no signature (receiver.py is such a receiver)
 *   transport    https; or "http-first": plain http, switching to https for
 *                good the first time plain http is refused. Keeping https
 *                is this plugin's choice: the firmware's own uploader tries
 *                plain http again on every new attempt
 *   parallel     how many files are in flight at once, 1 by default
 *
 * All of these are settings (plugin.toml).
 *
 * ===========================================================================
 * Why it is fast: the file's bytes never enter the plugin
 * ===========================================================================
 *
 * A plugin runs in a WebAssembly interpreter, so every byte it touches costs
 * many instructions. This plugin never reads a part. It opens the file,
 * hands the runtime its fd as the request body (a FileRange segment: "this
 * many bytes of this open file"), and the runtime streams the file natively
 * while it sends. In the same pass it computes the body's digest (MD5, CRC-64
 * or CRC32C, whichever the store reports), and returns it with the request's
 * end. Comparing that digest with the store's own checksum proves the store
 * holds exactly what was read from the card, and the card is read once.
 * docs/plugin/network.md ("File-range bodies", "Digests") has the details.
 *
 * The store's checksum, by store (store_sum() picks one by the endpoint):
 *   S3, MinIO, others   the ETag of a single PUT: the body's MD5, in hex
 *   Aliyun OSS          x-oss-hash-crc64ecma: the CRC-64, in decimal
 *   Google Cloud        x-goog-hash: "crc32c=<base64>"
 *
 * ===========================================================================
 * Signing
 * ===========================================================================
 *
 * A SigV4 signature normally covers the body's SHA-256, which would mean
 * reading the whole file before sending it. S3 allows the literal
 * "UNSIGNED-PAYLOAD" instead, and the checksum above still proves the bytes,
 * so that is what this plugin sends. A store that refuses it gets, from then
 * on, each part's SHA-256 first, from visio_digest() (computed natively
 * too, a second read of the file), and then a signed PUT.
 *
 * The signature includes the date, from the device's wall clock. A device
 * without network time may have a wrong clock; the store then refuses the
 * request and the part is retried at the next rescan.
 *
 * ===========================================================================
 * Recording comes first
 * ===========================================================================
 *
 * The plugin follows the device's CaptureState. When a recording starts it
 * cancels every PUT in flight (the parts go back to pending) and starts
 * nothing new; when the device is idle again it looks for new parts and
 * starts sending again, so uploads stay out of a recording's way. (A
 * SHA-256 being computed cannot be cancelled; its answer is dropped.)
 *
 * On a rig's head the subscription also matches each limb's
 * /<limb>/capture_state, and a topic's name does not say which device is
 * the head. The plugin does not need to know: the device counts as
 * recording while any CaptureState topic has said so within the last
 * STATE_FRESH_NS. Each is published on every change and at least once a
 * second, so a limb reporting idle cannot hide the head's recording, and a
 * member that leaves the rig while recording stops counting within that
 * time.
 *
 * ===========================================================================
 * What it keeps in /data
 * ===========================================================================
 *
 *   /data/ledger   one line per part sent and confirmed:
 *                  "<session>/<file> <size> <digest hex> <HTTP status>"
 *                  At start, every part listed there is skipped, so a
 *                  restart, an update of the plugin or a reboot resumes
 *                  where it stopped. /data survives all three.
 *   /data/learned  "https=<0|1> signed=<0|1>": the two things learned from
 *                  the store (http-first fell back to https; the store wants
 *                  signed payloads), so they are not learned again with a
 *                  failed request after each restart. Deleted when the
 *                  settings change: a new store may behave differently.
 *
 * ===========================================================================
 * The life of one part
 * ===========================================================================
 *
 *   PART_PENDING  found on the card, not sent yet
 *        |  pump() -> start_one(): open the file, take a free slot
 *        |  [signed payloads only: visio_digest() ... VISIO_EVENT_DIGEST_DONE]
 *        |  visio_http_request()
 *   PART_SENDING  then, for that request id:
 *        |  VISIO_EVENT_HTTP_HEAD   status and the store's checksum header
 *        |  VISIO_EVENT_HTTP_BODY   the response body, kept only for errors
 *        |  VISIO_EVENT_HTTP_DONE   the outcome, and the body's digest
 *        v
 *   PART_DONE     the store answered 2xx and its checksum matches (or it
 *                 gave none): logged in the ledger.
 *                 Anything else: back to PART_PENDING, either at once (after
 *                 learning http-first or signing) or marked `failed` until
 *                 the next rescan, every 30 s.
 *
 * A "slot" is one transfer in flight: its request id, the part, the open
 * file and the response so far. There are `parallel` slots in use at most.
 *
 * ===========================================================================
 * Events used (visio_plugin.h)
 * ===========================================================================
 *
 *   VISIO_EVENT_MESSAGE         a CaptureState (the only subscription)
 *   VISIO_EVENT_HTTP_HEAD/BODY/DONE, VISIO_EVENT_DIGEST_DONE
 *                               progress of a request; handle = request id
 *   VISIO_EVENT_TIMER           the 30 s rescan
 *   VISIO_EVENT_CONFIG_CHANGED  a setting changed
 *
 * Protobuf is read and written with the SDK's visio_pb.h (record_gate's
 * header explains it); the messages are HttpRequest, HttpResponseHead,
 * HttpDone, DigestRequest and DigestDone from visio-schema's
 * proto/visio_schema/v1/plugin/abi.proto, and this plugin's own
 * UploaderStatus (status.proto). Each field written or read below names
 * its message and field.
 *
 * ===========================================================================
 * Simplifications of this example
 * ===========================================================================
 *
 *   - At most MAX_PARTS files are tracked, and a path ("<session>/<file>")
 *     longer than PATH_CAP - 1 is skipped.
 *   - Of the endpoint setting only the scheme and host[:port] are used; a
 *     path in it is ignored.
 *   - One PUT per file, never a multipart upload: S3 limits a single PUT
 *     to 5 GiB. */
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#include "visio_pb.h"     /* the SDK's minimal protobuf reader and writer */
#include "visio_plugin.h" /* the plugin ABI */
#include "visio_sha256.h" /* SHA-256, HMAC-SHA256 and hex, for SigV4 */

#define MAX_PARTS 512    /* files tracked at once */
#define MAX_SLOTS 8      /* transfers in flight at most; `parallel` is capped to it */
#define PATH_CAP 128     /* "<session>/<file>", with its NUL */
#define RESCAN_MS 30000  /* how often failed parts are retried and new ones looked for */
#define TIMEOUT_MS 600000 /* one PUT, connect to last byte: 10 min */
#define LEDGER "/data/ledger"
/* CaptureState topics followed: the device's, and on a rig each limb's. */
#define MAX_TOPICS 16
/* How long a CaptureState saying "recording" counts: three of the device's
 * once-a-second publications (see "Recording comes first"). */
#define STATE_FRESH_NS 3000000000LL
#define LEARNED "/data/learned"

/* ---- settings ------------------------------------------------------------------ */

/* The settings, as read from /config, plus what is derived from them. */
static struct {
    char endpoint[160]; /* as configured */
    char host[128];     /* host[:port] of the endpoint */
    char bucket[64];    /* empty: a plain PUT, no signature */
    char region[32];    /* part of the SigV4 scope */
    char access_key[128];
    char secret_key[128];
    char prefix[64];    /* put before "<session>/<file>" in the key */
    bool https;         /* the endpoint's own scheme */
    bool http_first;
    bool path_style;
    bool delete_sessions;
    int parallel;
} cfg;

/* Learned from the store, kept in /data until the settings change. */
static bool fell_back_to_https, sign_payload;

/* One setting's text. The runtime keeps one file per setting under /config,
 * named by its key and holding its value (a setting never set holds the
 * manifest's default; a missing file reads as empty). */
static void read_setting(const char *key, char *out, size_t cap) {
    char path[64];
    snprintf(path, sizeof path, "/config/%s", key);
    FILE *f = fopen(path, "r");
    size_t n = f ? fread(out, 1, cap - 1, f) : 0;
    if (f) fclose(f);
    out[n] = '\0';
}

/* A bool setting: the app writes "true" or "false". */
static bool setting_true(const char *key) {
    char v[8];
    read_setting(key, v, sizeof v);
    return strcmp(v, "true") == 0 || strcmp(v, "1") == 0;
}

/* Read every setting, at start and on VISIO_EVENT_CONFIG_CHANGED. */
static void load_settings(void) {
    char v[16];
    read_setting("endpoint", cfg.endpoint, sizeof cfg.endpoint);
    read_setting("bucket", cfg.bucket, sizeof cfg.bucket);
    read_setting("region", cfg.region, sizeof cfg.region);
    read_setting("access_key", cfg.access_key, sizeof cfg.access_key);
    /* A secret setting: the plugin reads it like any other, but no client
     * can read it back from the device. */
    read_setting("secret_key", cfg.secret_key, sizeof cfg.secret_key);
    read_setting("prefix", cfg.prefix, sizeof cfg.prefix);
    read_setting("transport", v, sizeof v);
    cfg.http_first = strcmp(v, "http-first") == 0; /* anything else is https */
    cfg.path_style = setting_true("path_style");
    cfg.delete_sessions = setting_true("delete_uploaded_sessions");
    read_setting("parallel", v, sizeof v);
    cfg.parallel = atoi(v);
    if (cfg.parallel < 1) cfg.parallel = 1;
    if (cfg.parallel > MAX_SLOTS) cfg.parallel = MAX_SLOTS;

    /* Split the endpoint into its scheme and host[:port]: skip "https://" or
     * "http://", then take everything up to the first '/'. */
    const char *rest = cfg.endpoint;
    cfg.https = strncmp(rest, "https://", 8) == 0;
    if (cfg.https) rest += 8;
    else if (strncmp(rest, "http://", 7) == 0) rest += 7;
    size_t n = strcspn(rest, "/");
    if (n >= sizeof cfg.host) n = sizeof cfg.host - 1;
    memcpy(cfg.host, rest, n);
    cfg.host[n] = '\0';
}

/* Read /data/learned; missing or unreadable means nothing learned yet. */
static void load_learned(void) {
    FILE *f = fopen(LEARNED, "r");
    int https = 0, signed_payload = 0;
    if (f) {
        if (fscanf(f, "https=%d signed=%d", &https, &signed_payload) != 2) https = signed_payload = 0;
        fclose(f);
    }
    fell_back_to_https = https;
    sign_payload = signed_payload;
}

/* Write /data/learned after learning something. If the write fails (the
 * /data quota is full) the plugin only learns it again after a restart. */
static void save_learned(void) {
    FILE *f = fopen(LEARNED, "w");
    if (!f) return;
    fprintf(f, "https=%d signed=%d\n", fell_back_to_https, sign_payload);
    fclose(f);
}

/* ---- parts ----------------------------------------------------------------------- */

/* A part's progress; see "The life of one part" above. */
enum { PART_PENDING, PART_SENDING, PART_DONE };

/* One file on the card. "Part" covers every file of a session, the .mcap
 * parts and session.json alike. */
struct part {
    char path[PATH_CAP]; /* "<session>/<file>" under /recordings */
    uint64_t size;       /* from stat() when found: the whole file is sent */
    uint8_t state;
    bool failed; /* waits for the next rescan before another try */
};

static struct part parts[MAX_PARTS];
static int part_count;
/* Totals since the plugin started, for UploaderStatus. */
static uint64_t bytes_done;
static unsigned parts_done;
static uint32_t last_rate_kib_s;
static char last_error[128]; /* empty after a success */

/* The index of the part at `path`, or -1. A linear search: a few hundred
 * entries at most, and it runs only on scans and ledger reads. */
static int find_part(const char *path) {
    for (int i = 0; i < part_count; i++)
        if (strcmp(parts[i].path, path) == 0) return i;
    return -1;
}

/* Track /recordings/<session>/<file> as pending, unless it is already
 * tracked, the table is full, or it is not a regular file. */
static void add_part(const char *session, const char *file) {
    char path[PATH_CAP], full[PATH_CAP + 16];
    struct stat st;
    if (snprintf(path, sizeof path, "%s/%s", session, file) >= (int)sizeof path) return;
    snprintf(full, sizeof full, "/recordings/%s", path);
    if (find_part(path) >= 0 || part_count == MAX_PARTS) return;
    /* stat() on /recordings is answered from the device's index of the
     * card, without touching the card (docs/plugin/recordings.md). */
    if (stat(full, &st) != 0 || !S_ISREG(st.st_mode)) return;
    struct part *p = &parts[part_count++];
    strcpy(p->path, path);
    p->size = (uint64_t)st.st_size;
    p->state = PART_PENDING;
}

/* Every regular file in one session's directory. */
static void scan_session(const char *session) {
    char dir[PATH_CAP + 16];
    snprintf(dir, sizeof dir, "/recordings/%s", session);
    DIR *d = opendir(dir);
    if (!d) return;
    struct dirent *e;
    while ((e = readdir(d)) != NULL)
        if (e->d_type == DT_REG) add_part(session, e->d_name);
    closedir(d);
}

/* Look for new parts: /recordings holds one directory per session
 * (docs/plugin/recordings.md shows the layout). Parts already tracked are
 * left as they are, so scanning again is cheap and safe. */
static void scan(void) {
    DIR *d = opendir("/recordings");
    if (!d) return; /* no card */
    struct dirent *e;
    while ((e = readdir(d)) != NULL)
        if (e->d_type == DT_DIR && e->d_name[0] != '.') scan_session(e->d_name);
    closedir(d);
}

/* Parts the ledger lists were sent before a restart. Each ledger line
 * starts with the part's path; only that first word is used. */
static void apply_ledger(void) {
    FILE *f = fopen(LEDGER, "r");
    if (!f) return; /* nothing sent yet */
    char line[PATH_CAP + 128];
    while (fgets(line, sizeof line, f)) {
        line[strcspn(line, " \n")] = '\0';
        int i = find_part(line);
        if (i >= 0) parts[i].state = PART_DONE;
    }
    fclose(f);
}

/* ---- the store's checksum ------------------------------------------------------- */

/* Which checksum the store reports, so which digest to ask the runtime for.
 * Indexes SUM_HEADER and SUM_DIGEST. */
enum { SUM_MD5, SUM_CRC64, SUM_CRC32C };

/* The store, recognised by the endpoint's host: Aliyun OSS reports a CRC-64,
 * Google Cloud Storage a CRC32C, and S3 and most S3-compatible stores (and
 * receiver.py) an MD5 ETag. */
static int store_sum(void) {
    if (strstr(cfg.host, "aliyuncs.com")) return SUM_CRC64;
    if (strstr(cfg.host, "googleapis.com")) return SUM_CRC32C;
    return SUM_MD5;
}

/* The response header carrying each store's checksum (compared without
 * regard to case: HTTP header names are case-insensitive), and the
 * DigestAlgorithm the runtime computes to compare it with. */
static const char *const SUM_HEADER[] = {"etag", "x-oss-hash-crc64ecma", "x-goog-hash"};
static const uint32_t SUM_DIGEST[] = {VISIO_DIGEST_MD5, VISIO_DIGEST_CRC64_ECMA,
                                      VISIO_DIGEST_CRC32C};

/* Standard base64 with '=' padding, as x-goog-hash prints its CRC32C. `out`
 * needs 4 characters per 3 input bytes, plus the NUL. */
static void base64(const uint8_t *in, size_t len, char *out) {
    static const char a[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    size_t o = 0;
    for (size_t i = 0; i < len; i += 3) {
        /* Three bytes (zero past the end) make 24 bits, four 6-bit letters. */
        uint32_t v = (uint32_t)in[i] << 16 | (i + 1 < len ? in[i + 1] << 8 : 0) |
                     (i + 2 < len ? in[i + 2] : 0);
        out[o++] = a[v >> 18 & 63];
        out[o++] = a[v >> 12 & 63];
        out[o++] = i + 1 < len ? a[v >> 6 & 63] : '=';
        out[o++] = i + 2 < len ? a[v & 63] : '=';
    }
    out[o] = '\0';
}

/* Compare the store's checksum header (`header`, its value as received) with
 * the digest the runtime computed while sending (`digest`, big-endian bytes,
 * `len` long).
 *
 * 1 = the store's value matches the digest, 0 = it does not, -1 = the store
 * gave none (a multipart ETag, a receiver without checksums). */
static int checksum_matches(const char *header, const uint8_t *digest, uint32_t len) {
    char want[64];
    if (!header[0]) return -1;
    switch (store_sum()) {
        case SUM_CRC64: {
            /* OSS prints the CRC-64 as an unsigned decimal number. */
            uint64_t v = 0;
            for (uint32_t i = 0; i < len; i++) v = v << 8 | digest[i];
            snprintf(want, sizeof want, "%llu", (unsigned long long)v);
            return strcmp(header, want) == 0;
        }
        case SUM_CRC32C: {
            /* x-goog-hash lists several, "crc32c=<base64>,md5=<base64>"; find
             * the crc32c one and compare its base64. */
            char b64[16], *at = strstr(header, "crc32c=");
            if (!at) return -1;
            base64(digest, len, b64);
            return strncmp(at + 7, b64, strlen(b64)) == 0;
        }
        default: {
            /* An ETag is quoted: '"' + 32 hex digits + '"', 34 characters.
             * Anything else (a multipart upload's "<hex>-<n>", a receiver's
             * own tag) is not an MD5, so there is nothing to check. */
            char hex[33];
            if (len != 16 || strlen(header) != 34) return -1; /* "<32 hex>" only */
            visio_hex(digest, len, hex);
            return strncasecmp(header + 1, hex, 32) == 0;
        }
    }
}

/* ---- SigV4 -------------------------------------------------------------------------- */

/* AWS Signature Version 4, the authentication every S3-compatible store
 * accepts. Only what one PUT with no query string needs is implemented: the
 * signed headers are host, x-amz-content-sha256 and x-amz-date. The steps
 * are AWS's ("Create a signed AWS API request" in AWS's IAM documentation):
 *   1. a canonical request: method, path, query, headers, payload hash
 *   2. a string to sign: algorithm, date, scope, SHA-256 of step 1
 *   3. a signing key: HMAC-SHA256 chained over date, region, "s3" and
 *      "aws4_request", starting from "AWS4" + the secret key
 *   4. the signature: HMAC-SHA256 of step 2 with that key, in hex
 * visio-schema's python/tests/plugin/test_plugin_examples.py checks the
 * result against an independent implementation. */

/* Percent-encode `in` the way SigV4's canonical path wants it: RFC 3986
 * unreserved characters as they are, everything else as %XX in upper-case
 * hex. The same encoding goes in the URL, so what is signed is what is
 * sent. `out` needs up to 3 bytes per input byte.
 *
 * RFC 3986 unreserved characters stay; '/' too when `keep_slash`. */
static void uri_encode(const char *in, char *out, size_t cap, bool keep_slash) {
    static const char hex[] = "0123456789ABCDEF";
    size_t o = 0;
    for (; *in && o + 4 < cap; in++) {
        unsigned char c = (unsigned char)*in;
        bool plain = (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') ||
                     c == '-' || c == '_' || c == '.' || c == '~' || (keep_slash && c == '/');
        if (plain) {
            out[o++] = (char)c;
            continue;
        }
        out[o++] = '%';
        out[o++] = hex[c >> 4];
        out[o++] = hex[c & 15];
    }
    out[o] = '\0';
}

/* HMAC-SHA256 of a string message. `out` may be `key` itself: the SDK's
 * HMAC reads the key before it writes the result, which step 3's chain
 * relies on. */
static void hmac(const uint8_t *key, size_t key_len, const char *msg, uint8_t out[32]) {
    visio_hmac_sha256(key, key_len, msg, strlen(msg), out);
}

/* The Authorization header for a PUT of `uri` on `host`.
 *
 * `amz_date` is the request time, "YYYYMMDDTHHMMSSZ" in UTC, also sent as
 * x-amz-date; `payload_hash` the body's SHA-256 in hex, or
 * "UNSIGNED-PAYLOAD", also sent as x-amz-content-sha256. Both are in the
 * signature, so the request must carry exactly these values. */
static void sigv4(const char *host, const char *uri, const char *amz_date,
                  const char *payload_hash, char *out, size_t cap) {
    char canonical[1024], scope[96], to_sign[512], day[9];
    uint8_t digest[32], k[32];
    char hex[65], key[160];
    memcpy(day, amz_date, 8); /* "YYYYMMDD" */
    day[8] = '\0';
    /* 1. The canonical request, one item per line: method, canonical path,
     * query string (empty), each signed header as "name:value", an empty
     * line, the signed header names, the payload hash. */
    snprintf(canonical, sizeof canonical,
             "PUT\n%s\n\nhost:%s\nx-amz-content-sha256:%s\nx-amz-date:%s\n\n"
             "host;x-amz-content-sha256;x-amz-date\n%s",
             uri, host, payload_hash, amz_date, payload_hash);
    visio_sha256(canonical, strlen(canonical), digest);
    visio_hex(digest, 32, hex);
    /* 2. The string to sign; the scope says which day, region and service
     * the signing key below is good for. */
    snprintf(scope, sizeof scope, "%s/%s/s3/aws4_request", day, cfg.region);
    snprintf(to_sign, sizeof to_sign, "AWS4-HMAC-SHA256\n%s\n%s\n%s", amz_date, scope, hex);
    /* 3. The signing key. */
    snprintf(key, sizeof key, "AWS4%s", cfg.secret_key);
    hmac((const uint8_t *)key, strlen(key), day, k);
    hmac(k, 32, cfg.region, k);
    hmac(k, 32, "s3", k);
    hmac(k, 32, "aws4_request", k);
    /* 4. The signature, and the header that carries it with the key id. */
    hmac(k, 32, to_sign, digest);
    visio_hex(digest, 32, hex);
    snprintf(out, cap,
             "AWS4-HMAC-SHA256 Credential=%s/%s, "
             "SignedHeaders=host;x-amz-content-sha256;x-amz-date, Signature=%s",
             cfg.access_key, scope, hex);
}

/* ---- transfers ----------------------------------------------------------------------- */

/* One transfer in flight. */
struct slot {
    int32_t request; /* the PUT's or the digest's id; -1 = free */
    int part;        /* index into parts[] */
    int fd;          /* the part, open read-only until the transfer ends */
    bool hashing;    /* a SHA-256 for a signed payload, before the PUT */
    bool https;      /* whether this PUT went over https */
    bool abandoned;  /* a digest outlived a cancel: drop its answer */
    char payload_hash[65]; /* the SHA-256 in hex for a signed PUT; empty = unsigned */
    int64_t started_ns;    /* for the transfer rate */
    uint32_t status;       /* the HTTP status, from HTTP_HEAD or HTTP_DONE */
    char store_sum[64];    /* the store's checksum header, as received */
    char error_body[256];  /* the start of an error response's body */
    uint32_t error_len;
};

static struct slot slots[MAX_SLOTS];
static bool recording;       /* any member recording, from the CaptureStates */
/* One CaptureState topic: its handle, and the capture time of its latest
 * message if that said recording, 0 if it said anything else. */
struct member {
    int32_t handle;
    int64_t recording_ns;
};
static struct member members[MAX_TOPICS]; /* the first member_count are in use */
static int member_count;
static int32_t status_out = -1; /* the uploader/status output's handle */

/* Transfers in flight. */
static int busy_slots(void) {
    int n = 0;
    for (int i = 0; i < MAX_SLOTS; i++) n += slots[i].request >= 0;
    return n;
}

/* The slot a request event belongs to, by its request id; NULL if none
 * (an answer to a request already cancelled). */
static struct slot *slot_for(int32_t request) {
    for (int i = 0; i < MAX_SLOTS; i++)
        if (slots[i].request == request) return &slots[i];
    return NULL;
}

/* Now, on the device's monotonic (capture) clock, in ns: for durations. */
static int64_t now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000000000LL + ts.tv_nsec;
}

enum { STATE_IDLE, STATE_UPLOADING, STATE_PAUSED, STATE_ERROR }; /* UploaderStatus.State */

/* Publish an UploaderStatus (status.proto) on /<device>/plugin/uploader/status,
 * where the phone app, Foxglove or a recording can see the uploader's
 * progress. Called after every change. */
static void publish_status(void) {
    unsigned pending = 0;
    const char *current = "";
    for (int i = 0; i < part_count; i++) pending += parts[i].state != PART_DONE;
    for (int i = 0; i < MAX_SLOTS; i++)
        if (slots[i].request >= 0) current = parts[slots[i].part].path;
    /* The state, in order of precedence: sending; paused by a recording with
     * parts waiting; parts waiting after an error; otherwise idle. */
    int state = STATE_IDLE;
    if (busy_slots()) state = STATE_UPLOADING;
    else if (recording && pending) state = STATE_PAUSED;
    else if (last_error[0] && pending) state = STATE_ERROR;
    uint8_t buf[512];
    visio_pbw w;
    visio_pbw_init(&w, buf, sizeof buf);
    visio_pbw_varint(&w, 1, (uint64_t)state); /* UploaderStatus.state */
    visio_pbw_str(&w, 2, current);            /* .current */
    visio_pbw_varint(&w, 3, parts_done);      /* .parts_done */
    visio_pbw_varint(&w, 4, pending);         /* .parts_pending */
    visio_pbw_varint(&w, 5, bytes_done);      /* .bytes_done */
    visio_pbw_varint(&w, 6, last_rate_kib_s); /* .rate_kib_s */
    visio_pbw_str(&w, 7, last_error);         /* .last_error */
    /* capture_ns 0: stamped "now" by the device. */
    if (!w.overflow) visio_publish(status_out, buf, w.len, 0);
}

/* Free a slot: close its file (ending its lease on the card) and forget
 * its request. */
static void release(struct slot *s) {
    if (s->fd >= 0) close(s->fd);
    s->fd = -1;
    s->request = -1;
}

/* Send the slot's part: build the HttpRequest and start it. On return,
 * s->request is the request id, or negative if the runtime refused it. */
static void put_part(struct slot *s) {
    const struct part *p = &parts[s->part];
    /* The object key, "<prefix><session>/<file>", percent-encoded into the
     * path. `uri` keeps room for the bucket in front (path-style). */
    char key[PATH_CAP + 80], uri[3 * (PATH_CAP + 80) + 80], url[1024], host[200];
    snprintf(key, sizeof key, "%s%s", cfg.prefix, p->path);
    uri_encode(key, uri + 1, sizeof uri - 80, true);
    uri[0] = '/';
    snprintf(host, sizeof host, "%s", cfg.host);
    /* Where the bucket goes. Path-style: https://<endpoint>/<bucket>/<key>.
     * Virtual-hosted (the default, and what AWS and OSS expect):
     * https://<bucket>.<endpoint>/<key>. No bucket: https://<endpoint>/<key>. */
    if (cfg.bucket[0] && cfg.path_style) {
        char tail[sizeof uri];
        snprintf(tail, sizeof tail, "%s", uri);
        snprintf(uri, sizeof uri, "/%s%s", cfg.bucket, tail);
    } else if (cfg.bucket[0]) {
        snprintf(host, sizeof host, "%s.%s", cfg.bucket, cfg.host);
    }
    /* http-first: plain http until a refusal taught fell_back_to_https.
     * Otherwise the endpoint's own scheme. */
    s->https = cfg.http_first ? fell_back_to_https : cfg.https;
    snprintf(url, sizeof url, "%s://%s%s", s->https ? "https" : "http", host, uri);

    /* The HttpRequest (plugin/abi.proto), field by field. Static: 4 KiB is
     * too much for the plugin's stack, and requests are built one at a time. */
    static uint8_t req[4096];
    visio_pbw w;
    visio_pbw_init(&w, req, sizeof req);
    visio_pbw_str(&w, 1, "PUT");                        /* HttpRequest.method */
    visio_pbw_str(&w, 2, url);                          /* .url */
    if (cfg.bucket[0]) {
        /* A bucket: sign the request. The date is the wall clock in UTC
         * (see "Signing" above). */
        char date[17], auth[400];
        time_t t = time(NULL);
        struct tm tm;
        gmtime_r(&t, &tm);
        strftime(date, sizeof date, "%Y%m%dT%H%M%SZ", &tm);
        const char *payload = s->payload_hash[0] ? s->payload_hash : "UNSIGNED-PAYLOAD";
        sigv4(host, uri, date, payload, auth, sizeof auth);
        const char *headers[][2] = {{"x-amz-date", date},
                                    {"x-amz-content-sha256", payload},
                                    {"Authorization", auth}};
        /* Each header is an HttpHeader sub-message: name = 1, value = 2.
         * Host comes from the URL; the runtime sets Content-Length. */
        for (int i = 0; i < 3; i++) {
            uint32_t h = visio_pbw_begin(&w, 3);         /* .headers */
            visio_pbw_str(&w, 1, headers[i][0]);
            visio_pbw_str(&w, 2, headers[i][1]);
            visio_pbw_end(&w, h);
        }
    }
    /* The body: the whole file, by reference. The runtime reads it from the
     * fd while sending; the file must stay open until HTTP_DONE. */
    uint32_t body = visio_pbw_begin(&w, 4);             /* .body: one BodySegment */
    uint32_t file = visio_pbw_begin(&w, 2);             /*   .file: a FileRange */
    visio_pbw_varint(&w, 1, (uint64_t)s->fd);           /*     .fd */
    visio_pbw_varint(&w, 2, 0);                         /*     .offset */
    visio_pbw_varint(&w, 3, p->size);                   /*     .length */
    visio_pbw_end(&w, file);
    visio_pbw_end(&w, body);
    visio_pbw_varint(&w, 5, TIMEOUT_MS);                /* .timeout_ms */
    /* The digest to compute over the body as sent, returned in HttpDone. */
    visio_pbw_varint(&w, 8, SUM_DIGEST[store_sum()]);   /* .body_digests */

    /* Clear the previous response, then start the request. visio_http_request
     * returns at once with the request id; its events follow. */
    s->status = 0;
    s->store_sum[0] = '\0';
    s->error_len = 0;
    s->request = w.overflow ? VISIO_E_INVALID : visio_http_request(req, w.len);
}

/* A SHA-256 of the part, for a store that wants the payload signed.
 *
 * A DigestRequest (plugin/abi.proto) names the algorithms and the input as
 * the same segments a body uses; the runtime reads the file natively and
 * answers with VISIO_EVENT_DIGEST_DONE for the returned id. */
static void hash_part(struct slot *s) {
    uint8_t req[64];
    visio_pbw w;
    visio_pbw_init(&w, req, sizeof req);
    visio_pbw_varint(&w, 1, VISIO_DIGEST_SHA256);       /* DigestRequest.algorithms */
    uint32_t in = visio_pbw_begin(&w, 2);               /* .input: one BodySegment */
    uint32_t file = visio_pbw_begin(&w, 2);             /*   .file: a FileRange */
    visio_pbw_varint(&w, 1, (uint64_t)s->fd);           /*     .fd */
    visio_pbw_varint(&w, 2, 0);                         /*     .offset */
    visio_pbw_varint(&w, 3, parts[s->part].size);       /*     .length */
    visio_pbw_end(&w, file);
    visio_pbw_end(&w, in);
    s->hashing = true;
    s->request = visio_digest(req, w.len);
}

/* The next part to send: pending and not waiting for a rescan; -1 if none. */
static int next_pending(void) {
    for (int i = 0; i < part_count; i++)
        if (parts[i].state == PART_PENDING && !parts[i].failed) return i;
    return -1;
}

/* Start the next pending part in the free slot `s`. Returns false when
 * there is nothing to start or the runtime refused the request (stop
 * starting more for now), true otherwise. */
static bool start_one(struct slot *s) {
    int i = next_pending();
    if (i < 0) return false;
    char full[PATH_CAP + 16];
    snprintf(full, sizeof full, "/recordings/%s", parts[i].path);
    /* Opening a recording takes a lease on it from the device's storage
     * manager, held until close (docs/plugin/recordings.md). */
    s->fd = open(full, O_RDONLY);
    if (s->fd < 0 && errno == ENOENT) {
        parts[i].state = PART_DONE; /* gone from the card: nothing to send */
        return true;
    }
    if (s->fd < 0) {
        /* EBUSY: a recording, the device's own upload of the session or a
         * format holds it for now, or the device's storage maintenance has
         * not finished with the part (docs/plugin/recordings.md). Like any
         * other failure here, try again at the next rescan. */
        visio_logf(VISIO_LOG_INFO, "%s: %s, later", parts[i].path, strerror(errno));
        parts[i].failed = true;
        return true;
    }
    s->part = i;
    s->payload_hash[0] = '\0';
    s->hashing = s->abandoned = false;
    s->started_ns = now_ns();
    if (sign_payload) hash_part(s); /* the PUT follows on DIGEST_DONE */
    else put_part(s);
    if (s->request < 0) {
        /* E.g. VISIO_E_LIMIT: more requests in flight than the device
         * allows. The part stays pending and is tried on the next pump. */
        visio_logf(VISIO_LOG_WARNING, "%s: request refused (%d), later", parts[i].path, s->request);
        release(s);
        return false;
    }
    parts[i].state = PART_SENDING;
    return true;
}

/* Fill free slots with pending parts, up to `parallel` in flight, unless
 * the device is recording or no endpoint is set. Called whenever a slot
 * frees up or something changes; it always publishes the status. */
static void pump(void) {
    if (recording || !cfg.endpoint[0]) return;
    for (int i = 0; i < MAX_SLOTS && busy_slots() < cfg.parallel; i++)
        if (slots[i].request < 0 && !start_one(&slots[i])) break;
    publish_status();
}

/* ---- answers -------------------------------------------------------------------- */

/* Where each event's payload is copied; events come one at a time. 2 KiB
 * holds every answer this plugin reads in full. */
static uint8_t payload[2048];

/* Copy the current event's payload into `payload`; its length, or 0 when it
 * is larger than the buffer (it is then treated as empty). */
static int32_t read_payload(void) {
    int32_t n = visio_event_read_all(payload, sizeof payload);
    return n < 0 ? 0 : n;
}

/* VISIO_EVENT_HTTP_HEAD: the response's status line and headers, an
 * HttpResponseHead: status = 1, and each header an HttpHeader (name = 1,
 * value = 2) in field 2. Keep the status and the store's checksum header. */
static void on_http_head(struct slot *s) {
    visio_pbr r, h;
    visio_pbf f, g;
    visio_pbr_init(&r, payload, (uint32_t)read_payload());
    while (visio_pbr_next(&r, &f) == 1) {
        if (f.field == 1) s->status = (uint32_t)f.value; /* HttpResponseHead.status */
        if (f.field != 2) continue;                       /* .headers */
        /* A sub-message: read its own fields with a reader of its own. */
        char name[48] = "", value[64] = "";
        visio_pbr_init(&h, f.data, f.len);
        while (visio_pbr_next(&h, &g) == 1) {
            if (g.field == 1) visio_pbf_str(&g, name, sizeof name);
            if (g.field == 2) visio_pbf_str(&g, value, sizeof value);
        }
        if (strcasecmp(name, SUM_HEADER[store_sum()]) == 0) strcpy(s->store_sum, value);
    }
}

/* VISIO_EVENT_HTTP_BODY: the next piece of the response body, `size` bytes.
 * A successful PUT's body is of no interest and is not read at all. An
 * error's is: S3 explains a refusal in an XML body, which is how
 * unsigned_payload_refused() tells a refused UNSIGNED-PAYLOAD apart. Keep its
 * first 255 bytes, appended piece by piece. */
static void on_http_body(struct slot *s, int32_t size) {
    if (s->status < 300 || s->error_len >= sizeof s->error_body - 1) return;
    uint32_t room = sizeof s->error_body - 1 - s->error_len;
    int32_t n = visio_event_read(0, s->error_body + s->error_len, room < (uint32_t)size ? room : (uint32_t)size);
    if (n > 0) s->error_len += (uint32_t)n;
    s->error_body[s->error_len] = '\0';
}

/* Append a confirmed part to /data/ledger: its path, size, the digest the
 * runtime computed (or "-") and the store's HTTP status. Only the path is
 * read back (apply_ledger); the rest is a record for whoever reads the file.
 *
 * fflush hands the line to the device and fsync makes it durable, so a
 * power cut cannot forget a part the store has already confirmed and send
 * it again after the reboot (docs/plugin/recordings.md, the upload
 * pattern). */
static void ledger(const struct part *p, const uint8_t *digest, uint32_t len, uint32_t status) {
    char hex[65] = "-";
    if (len && len <= 32) visio_hex(digest, len, hex);
    FILE *f = fopen(LEDGER, "a");
    if (!f) {
        visio_logf(VISIO_LOG_WARNING, "ledger: %s", strerror(errno));
        return;
    }
    fprintf(f, "%s %llu %s %u\n", p->path, (unsigned long long)p->size, hex, status);
    if (fflush(f) != 0 || fsync(fileno(f)) != 0)
        visio_logf(VISIO_LOG_WARNING, "ledger: %s", strerror(errno));
    fclose(f);
}

/* rmdir the part's session once every part of it is in the store.
 *
 * rmdir of a session directory under /recordings deletes the whole session,
 * files included, with the same checks as deleting it from the phone app;
 * the device refuses it while the session is recording or uploading, or if
 * it is protected (docs/plugin/recordings.md, "Deleting a session"). */
static void maybe_delete_session(const struct part *done) {
    char session[PATH_CAP];
    size_t n = strcspn(done->path, "/");
    memcpy(session, done->path, n);
    session[n] = '\0';
    /* Every tracked part whose path starts with "<session>/" must be done. */
    for (int i = 0; i < part_count; i++) {
        bool same = strncmp(parts[i].path, session, n) == 0 && parts[i].path[n] == '/';
        if (same && parts[i].state != PART_DONE) return;
    }
    char dir[PATH_CAP + 16];
    snprintf(dir, sizeof dir, "/recordings/%s", session);
    if (rmdir(dir) == 0) visio_logf(VISIO_LOG_INFO, "%s uploaded, deleted from the card", session);
}

/* The part failed: back to pending, but not before the next rescan, so a
 * store that is down is not hammered. The reason goes to the log and to
 * UploaderStatus.last_error. */
static void retry(struct slot *s, const char *why) {
    parts[s->part].state = PART_PENDING;
    parts[s->part].failed = true;
    snprintf(last_error, sizeof last_error, "%s: %s", parts[s->part].path, why);
    visio_logf(VISIO_LOG_WARNING, "%s", last_error);
}

/* Did the store refuse the request because the payload was unsigned?
 * Stores say so in different words: S3's XAmzContentSHA256Mismatch, or an
 * error message naming UNSIGNED-PAYLOAD. */
static bool unsigned_payload_refused(const struct slot *s) {
    return (s->status == 400 || s->status == 403) &&
           (strstr(s->error_body, "ContentSHA256") || strstr(s->error_body, "UNSIGNED-PAYLOAD"));
}

/* The store took the part (2xx). Check its checksum against the digest of
 * what was sent; a mismatch means the bytes changed on the way, so send it
 * again. Otherwise the part is done: count it, ledger it, maybe delete its
 * session. */
static void finished(struct slot *s, const uint8_t *digest, uint32_t digest_len) {
    struct part *p = &parts[s->part];
    int match = checksum_matches(s->store_sum, digest, digest_len);
    if (match == 0) {
        retry(s, "the store's checksum differs from what was sent");
        return;
    }
    p->state = PART_DONE;
    parts_done++;
    bytes_done += p->size;
    /* KiB per second over the whole transfer, hashing included. */
    int64_t ms = (now_ns() - s->started_ns) / 1000000;
    last_rate_kib_s = (uint32_t)(p->size / 1024 * 1000 / (uint64_t)(ms > 0 ? ms : 1));
    last_error[0] = '\0';
    ledger(p, digest, digest_len, s->status);
    visio_logf(VISIO_LOG_INFO, "%s: %llu bytes, %s", p->path, (unsigned long long)p->size,
               match == 1 ? "checksum verified" : "no store checksum to verify");
    if (cfg.delete_sessions) maybe_delete_session(p);
}

/* VISIO_EVENT_HTTP_DONE: the request is over, always the last event for it.
 * Its HttpDone carries the error (0 = a response arrived), the error's
 * message, the status, and the body's digests: a list of Digest
 * {algorithm = 1, value = 2}, present only if the whole body was sent. */
static void on_http_done(struct slot *s) {
    int32_t error = 0;
    char message[128] = "";
    const uint8_t *digest = NULL;
    uint32_t digest_len = 0;
    visio_pbr r, d;
    visio_pbf f, g;
    visio_pbr_init(&r, payload, (uint32_t)read_payload());
    while (visio_pbr_next(&r, &f) == 1) {
        if (f.field == 1) error = (int32_t)f.value;                    /* HttpDone.error */
        if (f.field == 2) visio_pbf_str(&f, message, sizeof message);  /* .error_message */
        if (f.field == 3) s->status = (uint32_t)f.value;               /* .status */
        if (f.field != 6) continue;                                    /* .body_digests */
        visio_pbr_init(&d, f.data, f.len);
        while (visio_pbr_next(&d, &g) == 1) {
            if (g.field != 2) continue;                                /* Digest.value */
            /* Points into `payload`, valid until the next event. Only one
             * algorithm was asked for, so this is it. */
            digest = g.data;
            digest_len = g.len;
        }
    }
    /* Free the slot (closing the file) before deciding, so pump() below
     * can reuse it; decide on a copy. */
    struct slot done = *s;
    release(s);
    if (error == 0 && done.status >= 200 && done.status < 300) {
        finished(&done, digest, digest_len);
    } else if (cfg.http_first && !done.https && (error == VISIO_E_NETWORK || done.status == 403)) {
        /* http-first, and plain http was refused: no connection at all, or
         * a store that answers plain http with 403. Use https from now on,
         * remember it, and send this part again straight away. */
        fell_back_to_https = true;
        save_learned();
        parts[done.part].state = PART_PENDING;
        visio_logf(VISIO_LOG_INFO, "plain http refused (%s): https from now on",
                   error ? message : "403");
    } else if (!sign_payload && unsigned_payload_refused(&done)) {
        /* The store wants a signed payload: hash every part first from now
         * on, remember it, and send this part again straight away. */
        sign_payload = true;
        save_learned();
        parts[done.part].state = PART_PENDING;
        visio_logf(VISIO_LOG_INFO, "the store wants the payload signed: hashing parts first");
    } else if (error) {
        /* No response: offline, a timeout, a TLS or network failure, a
         * revoked file (VISIO_E_BUSY). */
        retry(&done, message);
    } else {
        /* A response, but not a success: wrong credentials, no such bucket,
         * a clock too far off for the signature... */
        char why[48];
        snprintf(why, sizeof why, "HTTP %u", done.status);
        retry(&done, why);
    }
    pump();
}

/* VISIO_EVENT_DIGEST_DONE: the part's SHA-256, for a signed PUT. Its
 * DigestDone has error = 1 and the digests, a list of Digest
 * {algorithm = 1, value = 2}, in field 3. */
static void on_digest_done(struct slot *s) {
    visio_pbr r, d;
    visio_pbf f, g;
    int32_t error = 0;
    visio_pbr_init(&r, payload, (uint32_t)read_payload());
    s->payload_hash[0] = '\0';
    while (visio_pbr_next(&r, &f) == 1) {
        if (f.field == 1) error = (int32_t)f.value;  /* DigestDone.error */
        if (f.field != 3) continue;                  /* .digests */
        visio_pbr_init(&d, f.data, f.len);
        while (visio_pbr_next(&d, &g) == 1)
            if (g.field == 2 && g.len == 32) visio_hex(g.data, 32, s->payload_hash); /* Digest.value */
    }
    s->hashing = false;
    if (s->abandoned) {
        /* A recording started while hashing (see pause_uploads): the part
         * waits for the device to be idle again. */
        parts[s->part].state = PART_PENDING;
        release(s);
        return;
    }
    if (error || !s->payload_hash[0]) {
        retry(s, "could not hash the part");
        release(s);
        pump();
        return;
    }
    /* The same slot and open file go on to the signed PUT; the slot's
     * request id becomes the PUT's. */
    put_part(s);
    if (s->request >= 0) return;
    retry(s, "request refused");
    release(s);
}

/* A recording started: cancel what is in flight, send it again once idle. */
static void pause_uploads(void) {
    int cancelled = 0;
    for (int i = 0; i < MAX_SLOTS; i++) {
        struct slot *s = &slots[i];
        if (s->request < 0) continue;
        cancelled++;
        if (s->hashing) { /* a digest cannot be cancelled: drop its answer */
            s->abandoned = true;
            continue;
        }
        /* After http_cancel no further event arrives for the request, not
         * even HTTP_DONE, so the slot is freed here. */
        visio_http_cancel(s->request);
        parts[s->part].state = PART_PENDING;
        release(s);
    }
    if (cancelled) visio_logf(VISIO_LOG_INFO, "recording: paused, %d part(s) to send again", cancelled);
}

/* Whether any member counts as recording at `now_ns` (a capture time): its
 * CaptureState said so within the last STATE_FRESH_NS. A message stamped a
 * little after `now_ns` (another member's, delivered first) gives a
 * negative age, which counts as fresh. */
static bool recording_at(int64_t now_ns) {
    for (int i = 0; i < member_count; i++)
        if (members[i].recording_ns > 0 && now_ns - members[i].recording_ns < STATE_FRESH_NS)
            return true;
    return false;
}

/* The member whose CaptureState topic `handle` names, kept from its first
 * message on; NULL once MAX_TOPICS are kept. A handle is the device's own id
 * for the topic (on a device, the bus's stream id: 16 and up), so it is
 * looked up here rather than used as an index. */
static struct member *member_for(int32_t handle) {
    for (int i = 0; i < member_count; i++)
        if (members[i].handle == handle) return &members[i];
    if (member_count == MAX_TOPICS) return NULL;
    members[member_count] = (struct member){handle, 0};
    return &members[member_count++];
}

/* VISIO_EVENT_MESSAGE: a CaptureState on topic `handle`, at `capture_ns`.
 * One arrives from each member on every change and once a second. Its
 * state is field 4, STATE_RECORDING = 1; a missing field is the enum's 0,
 * idle. Note this member's state, then act only on a change of the
 * device's as a whole. */
static void on_capture_state(int32_t handle, int64_t capture_ns) {
    struct member *m = member_for(handle);
    if (!m) return;
    visio_pbr r;
    visio_pbf f;
    m->recording_ns = 0;
    visio_pbr_init(&r, payload, (uint32_t)read_payload());
    while (visio_pbr_next(&r, &f) == 1)
        if (f.field == 4 && f.value == 1) m->recording_ns = capture_ns; /* .state: STATE_RECORDING */
    const bool was = recording;
    recording = recording_at(capture_ns);
    if (recording && !was) pause_uploads();
    if (!recording && was) {
        /* A recording just ended: its session is new on the card. */
        scan();
        pump();
    }
    publish_status();
}

/* ---- entry points ------------------------------------------------------------------ */

/* Called once at start. Returning non-zero fails the start, and
 * `visio-plugin status` shows it as the plugin's last error. */
int32_t visio_init(void) {
    for (int i = 0; i < MAX_SLOTS; i++) slots[i].request = slots[i].fd = -1;
    load_settings();
    load_learned();
    /* The status topic, /<device>/plugin/uploader/status; the name and type
     * must match the manifest's [[outputs]]. */
    status_out = visio_output_str("uploader/status",
                                  "com.gilabs.example.recording_uploader.UploaderStatus");
    if (status_out < 0) return 1;
    /* What is on the card, minus what the ledger says was already sent. */
    scan();
    apply_ledger();
    visio_logf(VISIO_LOG_INFO, "uploader: %d part(s) on the card, %s", part_count,
               cfg.endpoint[0] ? cfg.endpoint : "no endpoint set");
    /* A repeating timer: first after RESCAN_MS, then every RESCAN_MS. */
    visio_timer(RESCAN_MS, RESCAN_MS);
    /* Start sending, unless a CaptureState says otherwise. The device's
     * first CaptureState arrives within a second; if it says recording,
     * what was started here is cancelled again. */
    pump();
    return 0;
}

/* VISIO_EVENT_TIMER, every 30 s: failed parts may be tried again, and, if
 * the device is idle with nothing in flight, look for new parts. */
static void on_timer(void) {
    for (int i = 0; i < part_count; i++) parts[i].failed = false;
    if (!recording && !busy_slots()) scan();
    pump();
}

/* VISIO_EVENT_CONFIG_CHANGED: re-read the settings and forget what was
 * learned about the old store. Transfers already in flight finish with the
 * old settings; parts already done stay done. */
static void on_config_changed(void) {
    load_settings();
    fell_back_to_https = sign_payload = false;
    unlink(LEARNED);
    pump();
}

/* Called for every event. TOPIC events are ignored: the only subscription
 * is to CaptureState, so every MESSAGE is one (value: its capture time).
 * There is nothing to save on SHUTDOWN: the ledger is written as each part
 * completes. */
void visio_event(int32_t kind, int32_t handle, int32_t size, int64_t value) {
    struct slot *s = slot_for(handle); /* used only for request events */
    switch (kind) {
        case VISIO_EVENT_MESSAGE: on_capture_state(handle, value); break;
        case VISIO_EVENT_HTTP_HEAD: if (s) on_http_head(s); break;
        case VISIO_EVENT_HTTP_BODY: if (s) on_http_body(s, size); break;
        case VISIO_EVENT_HTTP_DONE: if (s) on_http_done(s); break;
        case VISIO_EVENT_DIGEST_DONE: if (s) on_digest_done(s); break;
        case VISIO_EVENT_TIMER: on_timer(); break;
        case VISIO_EVENT_CONFIG_CHANGED: on_config_changed(); break;
        default: break;
    }
}
