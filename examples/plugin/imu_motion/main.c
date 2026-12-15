/* imu_motion - angular rate and still/moving events from every IMU on the rig.
 *
 * ===========================================================================
 * What this plugin does
 * ===========================================================================
 *
 * It reads every fused IMU orientation on the device (each topic ending
 * imu/<n>/quat, at most 50 Hz per topic, as plugin.toml subscribes) and
 * publishes two kinds of topic under /<device>/plugin/:
 *
 *   <source>/angular_rate   visio_schema.v1.geometry.Twist: how fast the IMU
 *                           turns, in rad/s about its own x, y and z axes, at
 *                           most 25 Hz per IMU
 *   motion                  com.gilabs.example.imu_motion.MotionEvent, a
 *                           message type of this plugin's own (motion.proto),
 *                           once each time an IMU starts or stops moving
 *
 * <source> is the IMU topic's first segment: "head" for /head/imu/0/quat,
 * "gripper_l" for /gripper_l/imu/0/quat. On a head with limbs attached, the
 * limbs' topics arrive on the head's bus under their own roots, so one plugin
 * on the head sees every IMU of the rig and publishes one rate topic per IMU.
 *
 * Everything published carries the capture time of the IMU sample it was
 * computed from, so in the recording it lines up with that sample exactly.
 * /data/counters.json keeps a running count of the day's movements, and the
 * two thresholds that decide "moving" and "still" are settings a user can
 * change from the phone app.
 *
 * ===========================================================================
 * How a plugin runs (read this first if you have never written one)
 * ===========================================================================
 *
 * A plugin is a WebAssembly module, compiled from this file by
 * `visio-plugin build`. The device's plugin runtime drives it:
 *
 *   1. It calls visio_init() once (bottom of this file). /config, /data and
 *      /recordings are already open; returning 0 means "I am ready".
 *   2. From then on it calls visio_event(kind, handle, size, value) once per
 *      event, one event at a time, never two at once. There are no threads,
 *      no main loop and no blocking calls: the plugin reacts to events and
 *      returns quickly. `kind` says what happened (a new topic, a message, a
 *      changed setting, shutdown...), `handle` says which topic or request it
 *      is about, `size` is the payload's length, and `value` is a number whose
 *      meaning depends on the kind (for a message: its capture time in ns).
 *   3. An event's payload (the topic's name, the encoded message...) is not
 *      passed as an argument. The plugin copies it out with
 *      visio_event_read_all() while it handles that event.
 *
 * The events this plugin uses, in the order they arrive:
 *
 *   VISIO_EVENT_TOPIC            a topic matching the subscription exists.
 *                                handle = a number naming the topic from now
 *                                on (the device's own id for it: look it up,
 *                                do not index an array with it); payload =
 *                                TopicInfo (its name and schema). Always
 *                                before its first message.
 *   VISIO_EVENT_MESSAGE          one message on that topic. handle = the same
 *                                integer; payload = the encoded protobuf;
 *                                value = capture time, ns.
 *   VISIO_EVENT_CONFIG_CHANGED   a client changed a setting: re-read /config.
 *   VISIO_EVENT_SHUTDOWN         the runtime is about to stop the plugin:
 *                                save what must survive.
 *
 * ===========================================================================
 * How the motion is worked out
 * ===========================================================================
 *
 * An IMU topic carries orientations (unit quaternions), not rates. The rate
 * is the rotation between two consecutive orientations divided by the time
 * between them (angular_velocity() below). That raw rate is noisy, so the
 * plugin keeps an exponential moving average of its magnitude (the "speed")
 * and compares that with two thresholds:
 *
 *   speed rises above moving_rad_s   -> the IMU starts moving (one movement)
 *   speed falls below still_rad_s    -> the IMU is still again
 *
 * The two thresholds differ on purpose (0.5 and 0.2 rad/s by default). With a
 * single threshold, a speed hovering around it would flip moving/still on
 * every sample; with a gap between them, it takes a real change to flip.
 *
 * ===========================================================================
 * Two shapes of IMU message
 * ===========================================================================
 *
 * A quat topic carries either one Quaternion per message, or an ImuQuat
 * bundle of several samples per message (fewer, larger messages), depending
 * on how the device is configured. The topic's schema name says which, so
 * the plugin decides per topic, from TopicInfo, how to decode it, and never
 * from the topic's spelling (docs/plugin/streams.md). */
#include <ctype.h>
#include <math.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

/* nanopb's encoder and decoder. `visio-plugin build` compiles nanopb into the
 * module, along with the bindings of every .pb.h included below. */
#include <pb_decode.h>
#include <pb_encode.h>

#include "motion.pb.h"  /* generated from motion.proto in this directory */
#include "visio_pb.h"   /* the SDK's tiny protobuf reader, for TopicInfo */
#include "visio_plugin.h" /* the plugin ABI: visio_init, visio_event, imports */
/* visio-schema's own message types, generated by the build: */
#include "visio_schema/v1/geometry/twist.pb.h"                 /* the rate output */
#include "visio_schema/v1/ros/geometry_msgs/quaternion.pb.h"   /* one orientation */
#include "visio_schema/v1/sensor/imu_quat.pb.h"                /* a bundle of them */

/* The most subscribed topics kept (see topic_for); one past that is ignored. */
#define MAX_TOPICS 64
/* At most this many IMU sources (head, limbs...). A rig has a handful. */
#define MAX_SOURCES 8
/* The longest source name kept. It matches the max_size of Twist.frame_id
 * and MotionEvent.source (motion.options), so a name always fits both. */
#define NAME_CAP 32
/* The rate output is thinned to at most one message per 40 ms (25 Hz) per
 * source: the IMU arrives at up to 50 Hz, and 25 Hz of rates is plenty to
 * plot or record, at half the bytes. */
#define RATE_PERIOD_NS 40000000LL
/* Two samples further apart than this (a dropped stretch, a paused stream)
 * are not differenced: a rotation spread over a long gap would read as a
 * slow, wrong rate. The next pair of close samples starts afresh. */
#define MAX_GAP_NS 250000000LL
/* The moving average's weight for each new sample. At 50 Hz, 0.2 lets the
 * speed follow a real turn within a few samples (~40 ms to cross 0.5 rad/s on
 * a 2 rad/s turn) while one noisy sample moves it by only a fifth. */
#define EMA_ALPHA 0.2

/* The two schemas an IMU orientation topic can have (see the header). */
#define SCHEMA_QUAT "visio_schema.v1.ros.geometry_msgs.Quaternion"
#define SCHEMA_QUAT_BUNDLE "visio_schema.v1.sensor.ImuQuat"

/* What a topic handle refers to: nothing we use, one Quaternion per message,
 * or an ImuQuat bundle. KIND_NONE is 0 so a fresh table means "unknown". */
enum kind { KIND_NONE = 0, KIND_QUAT, KIND_BUNDLE };

/* One IMU source ("head", "gripper_l"...) and everything known about it. */
struct source {
    char name[NAME_CAP];   /* "head": the topic's first segment */
    int32_t rate_out;      /* the handle of its <name>/angular_rate output */
    bool have_prev;        /* prev/prev_ns hold a sample */
    double prev[4];        /* the previous orientation: x, y, z, w */
    int64_t prev_ns;       /* its capture time */
    double speed;          /* the smoothed angular speed, rad/s */
    bool moving;           /* the still/moving state, with hysteresis */
    int64_t moving_since_ns; /* when the current movement started */
    int64_t last_rate_ns;  /* when its last rate message went out */
};

/* One subscribed topic: its handle, how to decode it and which source it
 * feeds. */
struct topic {
    int32_t handle;
    enum kind kind;
    int source; /* index into sources[], or -1 */
};

/* All state lives in globals. A plugin is one instance handling one event at
 * a time, so there is nothing to share or lock. */
static struct topic topics[MAX_TOPICS];   /* the first topic_count are in use */
static int topic_count;
static struct source sources[MAX_SOURCES];
static int source_count;
static int32_t motion_out = -1;           /* the "motion" output's handle */
/* The settings, with the manifest's defaults until /config is read. */
static double moving_rad_s = 0.5, still_rad_s = 0.2;

/* The day's counters, kept in /data/counters.json so they survive a restart
 * of the plugin (or of the device). They restart at 0 on a new UTC day. */
static struct {
    char day[11]; /* YYYY-MM-DD, UTC */
    unsigned movements;
    unsigned long long moving_ms;
} today;

/* ---- settings and /data -------------------------------------------------- */

/* A numeric setting. The runtime keeps one file per setting under /config,
 * named by its key and holding its value as text ("0.5"); a setting nobody
 * changed holds the manifest's default. /config is read-only to the plugin.
 * `fallback` covers a file that is missing or not a number. */
static double setting(const char *key, double fallback) {
    char path[64], text[32] = {0};
    snprintf(path, sizeof path, "/config/%s", key);
    FILE *f = fopen(path, "r");  /* ordinary C stdio: the runtime is WASI */
    if (!f) return fallback;
    size_t n = fread(text, 1, sizeof text - 1, f);
    fclose(f);
    text[n] = '\0';
    char *end;
    double v = strtod(text, &end);
    return end == text ? fallback : v;  /* nothing parsed: not a number */
}

/* Called at start and on every VISIO_EVENT_CONFIG_CHANGED, so a threshold
 * changed from the phone takes effect on the next sample, without a restart. */
static void load_settings(void) {
    moving_rad_s = setting("moving_rad_s", 0.5);
    still_rad_s = setting("still_rad_s", 0.2);
}

/* Today's date in UTC, "2026-12-06". CLOCK_REALTIME is the device's wall
 * clock; a device without network time may be off, which only shifts the
 * day the counters roll over. */
static void utc_day(char out[11]) {
    time_t now = time(NULL);
    struct tm tm;
    gmtime_r(&now, &tm);
    strftime(out, 11, "%Y-%m-%d", &tm);
}

/* Write the counters to /data. /data is the plugin's own directory on the
 * device's flash, limited to resources.storage_kb (16 KiB here). The new
 * contents go to a temporary file which is then renamed over the old one: a
 * rename replaces a file atomically, so a crash or power loss mid-write leaves
 * either the old file or the new one, never half of each. */
static void save_counters(void) {
    FILE *f = fopen("/data/counters.json.tmp", "w");
    if (!f) return;
    fprintf(f, "{\"day\": \"%s\", \"movements\": %u, \"moving_ms\": %llu}\n", today.day,
            today.movements, today.moving_ms);
    if (fclose(f) == 0) rename("/data/counters.json.tmp", "/data/counters.json");
}

/* Read the counters back at start. A missing or unreadable file, or one from
 * an earlier day, starts today at zero. */
static void load_counters(void) {
    char day[11];
    utc_day(day);
    FILE *f = fopen("/data/counters.json", "r");
    if (f) {
        /* The exact format save_counters writes; anything else is ignored. */
        if (fscanf(f, "{\"day\": \"%10[^\"]\", \"movements\": %u, \"moving_ms\": %llu}",
                   today.day, &today.movements, &today.moving_ms) != 3)
            memset(&today, 0, sizeof today);
        fclose(f);
    }
    if (strcmp(today.day, day) != 0) { /* a new day, or nothing read */
        memset(&today, 0, sizeof today);
        strcpy(today.day, day);
    }
}

/* ---- outputs ------------------------------------------------------------- */

/* Fill a protobuf Timestamp from nanoseconds on the device's capture clock. */
static void set_timestamp(google_protobuf_Timestamp *ts, int64_t ns) {
    ts->seconds = ns / 1000000000LL;
    ts->nanos = (int32_t)(ns % 1000000000LL);
}

/* Publish a MotionEvent: `src` just started or stopped moving.
 *
 * Publishing is two steps: encode the message into bytes (nanopb's
 * pb_encode, into a stack buffer large enough for this small message), then
 * hand the bytes to visio_publish with the output's handle. The device puts
 * them on /<device>/plugin/motion, where every client can see them and the
 * recording stores them with the device's own topics. capture_ns is the IMU
 * sample's capture time, so the event sits exactly at the crossing. */
static void publish_motion(const struct source *src, int64_t capture_ns) {
    com_gilabs_example_imu_motion_MotionEvent ev =
        com_gilabs_example_imu_motion_MotionEvent_init_zero;
    /* source is a fixed char[32] (motion.options sets max_size), so a plain
     * copy works; strncpy leaves the last byte as the zero from init_zero. */
    strncpy(ev.source, src->name, sizeof ev.source - 1);
    ev.moving = src->moving;
    ev.speed_rad_s = (float)src->speed;
    uint8_t buf[64];
    pb_ostream_t out = pb_ostream_from_buffer(buf, sizeof buf);
    if (pb_encode(&out, com_gilabs_example_imu_motion_MotionEvent_fields, &ev))
        visio_publish(motion_out, buf, (uint32_t)out.bytes_written, capture_ns);
}

/* Publish the angular rate of `src` as a Twist (only its angular part), at
 * most once per RATE_PERIOD_NS. Thinning is done on capture time, not on
 * the wall clock, so it is the same in a replay as on the device. */
static void publish_rate(struct source *src, const double omega[3], int64_t capture_ns) {
    /* No output (visio_output refused it) or too soon after the last one. */
    if (src->rate_out < 0 || capture_ns - src->last_rate_ns < RATE_PERIOD_NS) return;
    src->last_rate_ns = capture_ns;
    visio_schema_v1_geometry_Twist twist = visio_schema_v1_geometry_Twist_init_zero;
    /* In nanopb an optional sub-message is sent only when its has_ flag is
     * set: has_timestamp and has_angular say "these fields are present". */
    twist.has_timestamp = true;
    set_timestamp(&twist.timestamp, capture_ns);
    strncpy(twist.frame_id, src->name, sizeof twist.frame_id - 1); /* "head" */
    twist.has_angular = true;
    twist.angular.x = omega[0];
    twist.angular.y = omega[1];
    twist.angular.z = omega[2];
    uint8_t buf[128];
    pb_ostream_t out = pb_ostream_from_buffer(buf, sizeof buf);
    if (pb_encode(&out, visio_schema_v1_geometry_Twist_fields, &twist))
        visio_publish(src->rate_out, buf, (uint32_t)out.bytes_written, capture_ns);
}

/* ---- sources ------------------------------------------------------------- */

/* "/head/imu/0/quat" -> "head": the first path segment, lowercased, and any
 * character outside [a-z0-9_] replaced by '_'. The name becomes part of an
 * output topic ("head/angular_rate"), and output names may only use that
 * alphabet. Names are cut at NAME_CAP - 1 characters. */
static void source_name(const char *topic, char out[NAME_CAP]) {
    const char *p = topic[0] == '/' ? topic + 1 : topic;
    int n = 0;
    for (; *p && *p != '/' && n < NAME_CAP - 1; p++) {
        char c = (char)tolower((unsigned char)*p);
        out[n++] = (isalnum((unsigned char)c) || c == '_') ? c : '_';
    }
    out[n] = '\0';
}

/* The source index for a topic, creating the source the first time its name
 * is seen. Two topics with the same first segment (a board with two IMUs,
 * imu/0 and imu/1) share one source. Returns -1 when the table is full.
 *
 * Creating a source also creates its output. visio_output_str(name, schema)
 * declares an output topic at run time; the name must match one of the
 * manifest's [[outputs]] patterns, where "*" stands for one path segment:
 * "head/angular_rate" matches the manifest's "<any one segment>/angular_rate"
 * output. It returns the handle to
 * publish with, or a negative error code if the manifest does not allow the
 * name or the device's output limit is reached. */
static int source_for(const char *topic) {
    char name[NAME_CAP];
    source_name(topic, name);
    for (int i = 0; i < source_count; i++)
        if (strcmp(sources[i].name, name) == 0) return i;
    if (source_count == MAX_SOURCES) return -1;
    struct source *src = &sources[source_count];
    memset(src, 0, sizeof *src);
    strcpy(src->name, name);
    char output[NAME_CAP + 16];
    snprintf(output, sizeof output, "%s/angular_rate", name);
    src->rate_out = visio_output_str(output, "visio_schema.v1.geometry.Twist");
    /* Keep the source even without an output: its motion events still work. */
    if (src->rate_out < 0) visio_logf(VISIO_LOG_WARNING, "no output %s: %d", output, src->rate_out);
    return source_count++;
}

/* The angular velocity that takes orientation q0 to q1 in dt_s seconds,
 * expressed in q0's frame (the IMU's own axes), in rad/s.
 *
 * Quaternions are stored x, y, z, w. The rotation from q0 to q1 is
 * d = conj(q0) * q1: conj negates the vector part, hence the minus signs on
 * ax, ay, az, and the four lines below are the quaternion product. A unit
 * quaternion d = (sin(a/2) * axis, cos(a/2)) rotates by angle a about axis,
 * so |vector part| = s = sin(a/2), w = cos(a/2), a = 2 * atan2(s, w), and
 * the rate is axis * a / dt = (vector part / s) * a / dt. */
static void angular_velocity(const double q0[4], const double q1[4], double dt_s, double omega[3]) {
    const double ax = -q0[0], ay = -q0[1], az = -q0[2], aw = q0[3];
    const double bx = q1[0], by = q1[1], bz = q1[2], bw = q1[3];
    double w = aw * bw - ax * bx - ay * by - az * bz;
    double x = aw * bx + ax * bw + ay * bz - az * by;
    double y = aw * by - ax * bz + ay * bw + az * bx;
    double z = aw * bz + ax * by - ay * bx + az * bw;
    /* q and -q are the same orientation. With w < 0, d describes the long way
     * round (more than half a turn); negating it gives the short way, which is
     * the rotation that actually happened between two close samples. */
    if (w < 0) { /* shortest arc */
        w = -w;
        x = -x;
        y = -y;
        z = -z;
    }
    omega[0] = omega[1] = omega[2] = 0.0;
    const double s = sqrt(x * x + y * y + z * z);
    /* No rotation (or no time): the rate is zero, and dividing by s or dt
     * would blow up. */
    if (s < 1e-12 || dt_s <= 0) return;
    const double k = 2.0 * atan2(s, w) / (s * dt_s);
    omega[0] = x * k;
    omega[1] = y * k;
    omega[2] = z * k;
}

/* Apply the thresholds to src's smoothed speed and, on a change, publish a
 * MotionEvent, log it, and update the day's counters. Called for every
 * differenced sample; does nothing unless the state flips.
 *
 *   still  and speed > moving_rad_s   -> start: moving, one more movement
 *   moving and speed < still_rad_s    -> stop:  still, add the duration
 *
 * Between the two thresholds nothing changes (hysteresis, see the header). */
static void update_motion(struct source *src, int64_t capture_ns) {
    const bool start = !src->moving && src->speed > moving_rad_s;
    const bool stop = src->moving && src->speed < still_rad_s;
    if (!start && !stop) return;
    src->moving = start; /* true on a start, false on a stop */
    if (start) {
        src->moving_since_ns = capture_ns;
        today.movements++;
    } else {
        today.moving_ms += (unsigned long long)((capture_ns - src->moving_since_ns) / 1000000);
    }
    publish_motion(src, capture_ns);
    /* visio_logf is printf to the plugin's log topic, /<device>/plugin/log,
     * which the phone app shows live and `visio-plugin logs` prints. */
    visio_logf(VISIO_LOG_INFO, "%s %s (%.2f rad/s)", src->name, start ? "moving" : "still",
               src->speed);
    save_counters(); /* only on a change: a few writes a day, not 50 a second */
}

/* One orientation sample of `src`, from either message shape. The heart of
 * the plugin: difference it against the previous sample, smooth the speed,
 * publish the rate, and update the still/moving state. */
static void on_orientation(struct source *src, double x, double y, double z, double w,
                           int64_t capture_ns) {
    /* Normalise: the maths above assumes unit quaternions, and a sensor's
     * output may be off by rounding. An all-zero quaternion is no orientation
     * at all, so it is dropped. */
    const double norm = sqrt(x * x + y * y + z * z + w * w);
    if (norm < 1e-9) return;
    const double cur[4] = {x / norm, y / norm, z / norm, w / norm};
    const int64_t gap = capture_ns - src->prev_ns;
    /* Difference only against a recent, earlier sample (see MAX_GAP_NS). The
     * first sample of a source, or one after a gap, only becomes "previous". */
    if (src->have_prev && gap > 0 && gap < MAX_GAP_NS) {
        double omega[3];
        angular_velocity(src->prev, cur, (double)gap * 1e-9, omega);
        const double speed = sqrt(omega[0] * omega[0] + omega[1] * omega[1] + omega[2] * omega[2]);
        /* Exponential moving average: move a fifth of the way towards the
         * new value. */
        src->speed += EMA_ALPHA * (speed - src->speed);
        publish_rate(src, omega, capture_ns);
        update_motion(src, capture_ns);
    }
    memcpy(src->prev, cur, sizeof cur);
    src->prev_ns = capture_ns;
    src->have_prev = true;
}

/* ---- inputs -------------------------------------------------------------- */

/* Where each event's payload is copied. One buffer is enough: events arrive
 * one at a time and a payload is used up before visio_event returns. 4 KiB
 * holds an ImuQuat bundle with room to spare; a larger payload makes
 * visio_event_read_all return a negative code and the event is skipped. */
static uint8_t payload[4096];

/* The topic `handle` names, or NULL if on_topic never kept it. A handle is
 * the device's own id for the topic (on a device, the bus's stream id: 16 and
 * up, and past 64 on a rig's head), so it is looked up here rather than used
 * as an index. A plugin follows a handful of topics; a linear search per
 * message costs nothing next to decoding it. */
static struct topic *topic_for(int32_t handle) {
    for (int i = 0; i < topic_count; i++)
        if (topics[i].handle == handle) return &topics[i];
    return NULL;
}

/* VISIO_EVENT_TOPIC: a topic matching the manifest's subscription (any
 * IMU's imu/<n>/quat, on this device or a limb) now exists. Remember, under
 * its handle, how to decode it and which source it feeds.
 *
 * The payload is a TopicInfo { string topic = 1; string schema_name = 2; }.
 * It is read here with the SDK's visio_pb.h, which walks the fields of an
 * encoded message one at a time: visio_pbr_next fills `f` with the next
 * field's number and contents, and visio_pbf_str copies a string field out.
 * For a message this small that is simpler than generating its nanopb
 * bindings. */
static void on_topic(int32_t handle) {
    int32_t n = visio_event_read_all(payload, sizeof payload);
    if (n < 0) return;
    char topic[128] = "", schema[96] = "";
    visio_pbr r;
    visio_pbf f;
    visio_pbr_init(&r, payload, (uint32_t)n);
    while (visio_pbr_next(&r, &f) == 1) {
        if (f.field == 1) visio_pbf_str(&f, topic, sizeof topic);   /* TopicInfo.topic */
        if (f.field == 2) visio_pbf_str(&f, schema, sizeof schema); /* .schema_name */
    }
    struct topic *t = topic_for(handle);
    if (!t) {
        if (topic_count == MAX_TOPICS) return; /* full: this topic is ignored */
        t = &topics[topic_count++];
        t->handle = handle;
    }
    /* Decide by schema, never by the topic's spelling (see the header). A
     * schema this plugin does not understand leaves the topic KIND_NONE, and
     * its messages are ignored. */
    t->kind = KIND_NONE;
    if (strcmp(schema, SCHEMA_QUAT) == 0) t->kind = KIND_QUAT;
    if (strcmp(schema, SCHEMA_QUAT_BUNDLE) == 0) t->kind = KIND_BUNDLE;
    t->source = t->kind == KIND_NONE ? -1 : source_for(topic);
    if (t->source < 0) t->kind = KIND_NONE; /* no room for another source */
}

/* What decode_sample needs to know about the bundle it is decoding. */
struct bundle {
    struct source *src;
    int64_t first_ns; /* the message's capture time is the first sample's */
};

/* nanopb decodes a repeated sub-message field (ImuQuat.samples) through a
 * callback, called once per element as the decoder reaches it. This is that
 * callback: decode one ImuQuatSample and treat it as an orientation sample.
 * Each sample carries its offset from the bundle's first sample, so its own
 * capture time is the message's capture time plus t_offset_ns. Returning
 * false tells nanopb the message is malformed and stops the decode. */
static bool decode_sample(pb_istream_t *stream, const pb_field_t *field, void **arg) {
    (void)field;
    const struct bundle *b = (const struct bundle *)*arg;
    visio_schema_v1_sensor_ImuQuatSample s = visio_schema_v1_sensor_ImuQuatSample_init_zero;
    if (!pb_decode(stream, visio_schema_v1_sensor_ImuQuatSample_fields, &s)) return false;
    if (s.has_orientation)
        on_orientation(b->src, s.orientation.x, s.orientation.y, s.orientation.z,
                       s.orientation.w, b->first_ns + (int64_t)s.t_offset_ns);
    return true;
}

/* VISIO_EVENT_MESSAGE: one message on a subscribed topic. `capture_ns` is the
 * event's value, the message's capture time on the device's clock (the
 * publisher's own timestamp, already on the shared capture clock). Decode it
 * by the kind on_topic recorded and feed its orientation(s) to the source. */
static void on_message(int32_t handle, int64_t capture_ns) {
    const struct topic *t = topic_for(handle);
    if (!t || t->kind == KIND_NONE) return;
    int32_t n = visio_event_read_all(payload, sizeof payload);
    if (n < 0) return;
    struct source *src = &sources[t->source];
    pb_istream_t in = pb_istream_from_buffer(payload, (size_t)n);
    if (t->kind == KIND_QUAT) {
        /* One Quaternion { double x = 1, y = 2, z = 3, w = 4; } */
        visio_schema_v1_ros_geometry_msgs_Quaternion q =
            visio_schema_v1_ros_geometry_msgs_Quaternion_init_zero;
        if (pb_decode(&in, visio_schema_v1_ros_geometry_msgs_Quaternion_fields, &q))
            on_orientation(src, q.x, q.y, q.z, q.w, capture_ns);
        return;
    }
    /* An ImuQuat bundle: point nanopb's callback for `samples` at
     * decode_sample, with the source and the bundle's time as its argument,
     * and decode. The samples are handled inside pb_decode, in order. */
    struct bundle b = {src, capture_ns};
    visio_schema_v1_sensor_ImuQuat bundle = visio_schema_v1_sensor_ImuQuat_init_zero;
    bundle.samples.funcs.decode = decode_sample;
    bundle.samples.arg = &b;
    pb_decode(&in, visio_schema_v1_sensor_ImuQuat_fields, &bundle);
}

/* ---- entry points -------------------------------------------------------- */

/* The first call the runtime makes. Read the settings and the saved
 * counters, and declare the "motion" output (the rate outputs are declared
 * per source, as sources appear). A non-zero return fails the start: the
 * device then shows the plugin as failed rather than running half set up. */
int32_t visio_init(void) {
    load_settings();
    load_counters();
    motion_out = visio_output_str("motion", "com.gilabs.example.imu_motion.MotionEvent");
    if (motion_out < 0) return 1;
    visio_logf(VISIO_LOG_INFO, "imu_motion: %u movements so far on %s", today.movements,
               today.day);
    return 0;
}

/* Every event after visio_init. Dispatch on `kind`; a kind this plugin does
 * not handle (timers, HTTP, ...) falls through to default and is ignored, as
 * the ABI asks of kinds a plugin does not know. `size` is unused because
 * visio_event_read_all finds the payload's size itself. */
void visio_event(int32_t kind, int32_t handle, int32_t size, int64_t value) {
    (void)size;
    switch (kind) {
        case VISIO_EVENT_TOPIC: on_topic(handle); break;
        case VISIO_EVENT_MESSAGE: on_message(handle, value); break; /* value: capture ns */
        case VISIO_EVENT_CONFIG_CHANGED: load_settings(); break;
        /* The runtime is stopping the plugin (disabled, replaced, device
         * shutting down); `value` is the milliseconds left. Save the counters
         * so a movement in progress is not lost. */
        case VISIO_EVENT_SHUTDOWN: save_counters(); break;
        default: break;
    }
}
