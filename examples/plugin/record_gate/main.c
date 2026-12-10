/* record_gate - the recording switch, decided by the plugin.
 *
 * ===========================================================================
 * What this plugin does
 * ===========================================================================
 *
 * Normally the device's recording switch (and its start/stop buttons) starts
 * and stops a recording by itself. This plugin takes that decision over:
 *
 *   - The user asks to record (the start button id): record only if the
 *     device is being worn, which here means an IMU moved within the last
 *     few seconds. A device lying on a table does not record; instead the
 *     plugin plays its "not_worn" sound and logs why.
 *   - The user asks to stop (the stop button id): stop, whatever the state.
 *   - The device refuses a start (a required limb is missing, the card is
 *     full...): play the "refused" sound and log the device's reason.
 *
 * The button ids and both thresholds are settings (plugin.toml).
 *
 * ===========================================================================
 * How taking over the switch works
 * ===========================================================================
 *
 * plugin.toml sets record_switch = true. While this plugin runs, the switch,
 * the recording buttons and the limb presses the head maps to them do only
 * what they always also do: publish a ButtonEvent on /<device>/button (the
 * start id when the switch closes or a start button is pressed, the stop id
 * when it opens or a stop button is pressed). The device itself starts and
 * stops nothing. The plugin reads those ButtonEvents and decides, sending the
 * device the same StartRecording or StopRecording command the phone app
 * would send. While the plugin is not running (disabled, starting, backing
 * off after a crash, failed) the switch works as it does without a plugin;
 * there is no other fallback.
 * docs/plugin/streams.md ("The recording switch") has the details.
 *
 * ===========================================================================
 * How a plugin runs
 * ===========================================================================
 *
 * The device's runtime calls visio_init() once, then visio_event() once per
 * event, one at a time; nothing blocks and there are no threads (the
 * imu_motion example's header explains this in more detail). The events
 * used here:
 *
 *   VISIO_EVENT_TOPIC           a subscribed topic exists: its handle, and a
 *                               TopicInfo payload with its name and schema
 *   VISIO_EVENT_MESSAGE         a message on it; value = capture time, ns
 *   VISIO_EVENT_COMMAND_RESULT  the device's answer to a command this plugin
 *                               sent; handle = the request id it returned
 *   VISIO_EVENT_CONFIG_CHANGED  a setting changed: re-read /config
 *
 * The plugin subscribes to three topic patterns (plugin.toml): every
 * ButtonEvent topic, every CaptureState topic (to know whether the device
 * is already recording) and every IMU orientation (to know whether it is
 * worn).
 *
 * ===========================================================================
 * Reading and writing protobuf without nanopb
 * ===========================================================================
 *
 * The messages here are small and only a field or two of each matters, so
 * this plugin does not use nanopb at all (plugin.toml sets nanopb = false,
 * which also keeps the module small). It uses the SDK's visio_pb.h instead:
 *
 *   reading   visio_pbr_init(&r, bytes, len), then visio_pbr_next(&r, &f)
 *             returns each field in turn: f.field is its number in the .proto,
 *             f.value its integer (or a double's raw bits), f.data/f.len its
 *             bytes for strings and sub-messages.
 *   writing   visio_pbw_init(&w, buf, cap), then visio_pbw_varint/str/...
 *             append fields; visio_pbw_begin/end wrap a sub-message.
 *
 * Field numbers come from visio-schema's .proto files; each use below names
 * the field it reads.
 *
 * ===========================================================================
 * Two shapes of IMU message
 * ===========================================================================
 *
 * An IMU's orientation topic carries either one Quaternion per message, or
 * an ImuQuat bundle of several samples per message, depending on how the
 * device is configured. The topic's schema name (in its TopicInfo) says
 * which, so on_topic decides per topic and never from the topic's spelling.
 * The worn check needs one orientation every few tens of milliseconds, not
 * every sample, so a bundle counts as its last sample: one orientation per
 * message, whichever the shape.
 *
 * ===========================================================================
 * Whose CaptureState
 * ===========================================================================
 *
 * On a rig's head the CaptureState pattern also matches each limb's
 * /<limb>/capture_state, and a topic's name does not say which device is
 * the head. The plugin does not need to know: the device counts as
 * recording while any CaptureState topic has said so within the last
 * STATE_FRESH_NS. Each is published on every change and at least once a
 * second, so a member that stops recording, or leaves the rig, stops
 * counting within that time, and a limb that reports idle while the head
 * records cannot hide the head's recording. */
#include <math.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "visio_pb.h"     /* the SDK's minimal protobuf reader and writer */
#include "visio_plugin.h" /* the plugin ABI */

/* The most subscribed topics kept (see topic_for); one past that is ignored. */
#define MAX_TOPICS 64
/* IMU topics followed for the worn check: the head's and its limbs'. */
#define MAX_SOURCES 8
/* How long a CaptureState saying "recording" counts: three of the device's
 * once-a-second publications (see "Whose CaptureState" above). */
#define STATE_FRESH_NS 3000000000LL

/* What a topic handle refers to; KIND_NONE (0) for anything not used.
 * KIND_QUAT carries one Quaternion per message, KIND_QUAT_BUNDLE an ImuQuat
 * bundle of several. */
enum kind { KIND_NONE = 0, KIND_BUTTON, KIND_CAPTURE_STATE, KIND_QUAT, KIND_QUAT_BUNDLE };

/* One subscribed topic: its handle and what it is. */
struct topic {
    int32_t handle;
    enum kind kind;
    int source;           /* IMU topics: index into last_quat */
    /* CaptureState topics: the capture time of its latest message if that
     * said recording, 0 if it said anything else (or none has arrived). */
    int64_t recording_ns;
};
static struct topic topics[MAX_TOPICS]; /* the first topic_count are in use */
static int topic_count;

/* The settings (see load_settings). */
static char start_id[32], stop_id[32];
static double worn_window_s, worn_rad_s;

/* Each IMU topic's previous orientation (x, y, z, w) and its capture time,
 * to measure how far it turned between two samples. */
static double last_quat[MAX_SOURCES][4];
static int64_t last_quat_ns[MAX_SOURCES];
static int sources;               /* IMU topics seen so far */
/* When any IMU last moved faster than worn_rad_s, on the capture clock;
 * -1 = never since the plugin started. */
static int64_t last_moved_ns = -1;
/* The request id of the StartRecording in flight, -1 when there is none, so
 * its answer can be told apart from the answers to other commands. */
static int32_t start_request = -1;
/* Where each event's payload is copied; events come one at a time. An
 * ImuQuat sample takes about 46 bytes, so 4 KiB holds a bundle of some 80:
 * more than a 33 ms bundle period gives at any IMU rate the boards use. A
 * larger payload is skipped (on_message). */
static uint8_t payload[4096];

/* ---- settings -------------------------------------------------------------- */

/* A setting's text. The runtime keeps one file per setting under /config,
 * named by its key and holding its value; an empty or missing file falls
 * back to `fallback` (the same default as plugin.toml). */
static void setting(const char *key, char *out, size_t cap, const char *fallback) {
    char path[64];
    snprintf(path, sizeof path, "/config/%s", key);
    FILE *f = fopen(path, "r");
    size_t n = f ? fread(out, 1, cap - 1, f) : 0;
    if (f) fclose(f);
    out[n] = '\0';
    if (n == 0) snprintf(out, cap, "%s", fallback);
}

/* Read all four settings: at start, and on VISIO_EVENT_CONFIG_CHANGED, so a
 * change made in the phone app applies to the next button press. */
static void load_settings(void) {
    char text[32];
    setting("start_id", start_id, sizeof start_id, "recording_start");
    setting("stop_id", stop_id, sizeof stop_id, "recording_stop");
    setting("worn_window_s", text, sizeof text, "5");
    worn_window_s = atof(text);
    setting("worn_rad_s", text, sizeof text, "0.1");
    worn_rad_s = atof(text);
}

/* ---- recording state ------------------------------------------------------- */

/* Whether the device counts as recording at `now_ns` (a capture time): some
 * CaptureState topic said so within the last STATE_FRESH_NS. A message
 * stamped a little after `now_ns` (another member's, delivered first) gives
 * a negative age, which counts as fresh. */
static bool recording_at(int64_t now_ns) {
    for (int i = 0; i < topic_count; i++)
        if (topics[i].recording_ns > 0 && now_ns - topics[i].recording_ns < STATE_FRESH_NS)
            return true;
    return false;
}

/* ---- commands --------------------------------------------------------------- */

/* Send the device a control.Command whose body is the empty message at
 * `body_field`, and return the request id (negative: refused at once).
 *
 * Command's body is a oneof: each command is a field of its own, and
 * StartRecording (field 10) and StopRecording (field 11) are empty messages.
 * So the whole encoded Command is just "field N, length 0": begin and
 * immediately end a sub-message. target_device is left empty, which means
 * this device (the head, on a rig). visio_command sends it with the phone
 * app's rights and returns at once; the device's answer arrives later as
 * VISIO_EVENT_COMMAND_RESULT with the same request id. */
static int32_t command(uint32_t body_field) {
    uint8_t buf[16];
    visio_pbw w;
    visio_pbw_init(&w, buf, sizeof buf);
    visio_pbw_end(&w, visio_pbw_begin(&w, body_field));
    return visio_command(buf, w.len);
}

/* control.Command's body fields used here (control/command.proto). */
enum { COMMAND_START_RECORDING = 10, COMMAND_STOP_RECORDING = 11 };

/* The start button was pressed at `capture_ns`. */
static void on_start(int64_t capture_ns) {
    if (recording_at(capture_ns)) {
        visio_logf(VISIO_LOG_INFO, "start: already recording");
        return;
    }
    /* Worn = some IMU moved within worn_window_s before the press. Both times
     * are capture times, on the same clock, so no wall clock is involved. */
    const bool worn = last_moved_ns >= 0 &&
                      (double)(capture_ns - last_moved_ns) <= worn_window_s * 1e9;
    if (!worn) {
        visio_logf(VISIO_LOG_INFO, "start: not worn, nothing moved for %.0f s", worn_window_s);
        /* One of the package's own sounds ([sounds] in plugin.toml), played
         * by the device at its notice volume. */
        visio_play_sound_str("not_worn");
        return;
    }
    /* Remember the request id: on_command_result reacts to this one only. */
    start_request = command(COMMAND_START_RECORDING);
    if (start_request < 0) visio_logf(VISIO_LOG_WARNING, "start_recording: %d", start_request);
}

/* VISIO_EVENT_COMMAND_RESULT: the device answered the command whose request
 * id is `request`. Only the start's answer matters: a refused start gets the
 * "refused" sound and the device's reason in the log. A stop's answer is
 * ignored (there is nothing useful to do if a stop is refused).
 *
 * The payload is a control.CommandResult: ok (field 2), error_code (field 3,
 * a short machine-readable reason such as "missing_device") and
 * error_message (field 4, human-readable detail). */
static void on_command_result(int32_t request) {
    if (request != start_request) return;
    start_request = -1;
    int32_t n = visio_event_read_all(payload, sizeof payload);
    bool ok = false;
    char code[32] = "", message[128] = "";
    visio_pbr r;
    visio_pbf f;
    visio_pbr_init(&r, payload, n > 0 ? (uint32_t)n : 0);
    while (visio_pbr_next(&r, &f) == 1) {
        if (f.field == 2) ok = f.value != 0;                          /* CommandResult.ok */
        if (f.field == 3) visio_pbf_str(&f, code, sizeof code);       /* .error_code */
        if (f.field == 4) visio_pbf_str(&f, message, sizeof message); /* .error_message */
    }
    if (ok) return;
    visio_logf(VISIO_LOG_WARNING, "start refused: %s %s", code, message);
    visio_play_sound_str("refused");
}

/* ---- inputs ----------------------------------------------------------------- */

/* The topic `handle` names, or NULL if on_topic never kept it. A handle is
 * the device's own id for the topic (on a device, the bus's stream id: 16 and
 * up, and past 64 on a rig's head), so it is looked up here rather than used
 * as an index. */
static struct topic *topic_for(int32_t handle) {
    for (int i = 0; i < topic_count; i++)
        if (topics[i].handle == handle) return &topics[i];
    return NULL;
}

/* VISIO_EVENT_TOPIC: a subscribed topic exists. Record what kind it is, by
 * its schema name (TopicInfo field 2); the topic's name does not matter
 * here, so field 1 is not read. Every IMU topic gets its own slot in
 * last_quat, up to MAX_SOURCES. */
static void on_topic(int32_t handle) {
    struct topic *t = topic_for(handle);
    if (!t) {
        if (topic_count == MAX_TOPICS) return; /* full: this topic is ignored */
        t = &topics[topic_count++];
        t->handle = handle;
    }
    int32_t n = visio_event_read_all(payload, sizeof payload);
    char schema[96] = "";
    visio_pbr r;
    visio_pbf f;
    visio_pbr_init(&r, payload, n > 0 ? (uint32_t)n : 0);
    while (visio_pbr_next(&r, &f) == 1)
        if (f.field == 2) visio_pbf_str(&f, schema, sizeof schema); /* TopicInfo.schema_name */
    t->kind = KIND_NONE;
    t->recording_ns = 0;
    if (strcmp(schema, "visio_schema.v1.sensor.ButtonEvent") == 0) t->kind = KIND_BUTTON;
    if (strcmp(schema, "visio_schema.v1.sensor.CaptureState") == 0) t->kind = KIND_CAPTURE_STATE;
    /* An IMU orientation, in either shape ("Two shapes of IMU message" in
     * the header), takes the next slot in last_quat. */
    enum kind imu = KIND_NONE;
    if (strcmp(schema, "visio_schema.v1.ros.geometry_msgs.Quaternion") == 0) imu = KIND_QUAT;
    if (strcmp(schema, "visio_schema.v1.sensor.ImuQuat") == 0) imu = KIND_QUAT_BUNDLE;
    if (imu != KIND_NONE && sources < MAX_SOURCES) {
        t->kind = imu;
        t->source = sources++;
    }
}

/* A ButtonEvent: button_id (field 2) and pressed (field 3). Only presses
 * count (a release has pressed = false). The start id runs the worn check;
 * the stop id always sends StopRecording. A press of any other button is
 * ignored. */
static void on_button(const visio_pbr *msg, int64_t capture_ns) {
    visio_pbr r = *msg; /* a copy: reading advances the reader */
    visio_pbf f;
    char id[32] = "";
    bool pressed = false;
    while (visio_pbr_next(&r, &f) == 1) {
        if (f.field == 2) visio_pbf_str(&f, id, sizeof id); /* ButtonEvent.button_id */
        if (f.field == 3) pressed = f.value != 0;           /* .pressed */
    }
    if (!pressed) return;
    if (strcmp(id, start_id) == 0) on_start(capture_ns);
    if (strcmp(id, stop_id) == 0 && command(COMMAND_STOP_RECORDING) < 0)
        visio_logf(VISIO_LOG_WARNING, "stop_recording refused");
}

/* A CaptureState on topic `t`: is that member recording? Its state is
 * field 4, an enum where STATE_RECORDING = 1. A missing field is the enum's
 * 0 (idle), which is why the topic's entry is cleared before reading:
 * protobuf leaves out fields that hold their default. */
static void on_capture_state(struct topic *t, const visio_pbr *msg, int64_t capture_ns) {
    visio_pbr r = *msg;
    visio_pbf f;
    t->recording_ns = 0;
    while (visio_pbr_next(&r, &f) == 1)
        if (f.field == 4 && f.value == 1) t->recording_ns = capture_ns; /* .state, STATE_RECORDING */
}

/* A double field arrives as its 64 raw bits (wire type I64); reinterpret
 * them. memcpy is the portable way to do that in C. */
static double as_double(uint64_t bits) {
    double d;
    memcpy(&d, &bits, sizeof d);
    return d;
}

/* A Quaternion's x, y, z, w (fields 1..4, doubles) into q, normalised.
 * False for an all-zero quaternion, which is no orientation. The same
 * reader serves both shapes: ros.geometry_msgs.Quaternion and the
 * foxglove.Quaternion inside an ImuQuat sample number their fields alike. */
static bool read_quat(const uint8_t *data, uint32_t len, double q[4]) {
    visio_pbr r;
    visio_pbf f;
    q[0] = q[1] = q[2] = q[3] = 0;
    visio_pbr_init(&r, data, len);
    while (visio_pbr_next(&r, &f) == 1)
        if (f.field >= 1 && f.field <= 4 && f.wire == VISIO_PB_I64) q[f.field - 1] = as_double(f.value);
    const double norm = sqrt(q[0] * q[0] + q[1] * q[1] + q[2] * q[2] + q[3] * q[3]);
    if (norm < 1e-9) return false;
    for (int i = 0; i < 4; i++) q[i] /= norm;
    return true;
}

/* An orientation `q` of the IMU in slot `source`, at `capture_ns`. If the
 * IMU turned faster than worn_rad_s since its previous orientation, note
 * the time as last_moved_ns.
 *
 * The angle between two unit quaternions p and q is 2 * acos(|p . q|): the
 * dot product is the cosine of half the rotation between them, and the
 * absolute value picks the short way round (q and -q are the same
 * orientation). Angle over elapsed time is the average angular speed. */
static void on_orientation(int source, const double q[4], int64_t capture_ns) {
    double *prev = last_quat[source];
    const int64_t dt = capture_ns - last_quat_ns[source];
    /* last_quat_ns is 0 until this IMU's first orientation has been stored. */
    if (last_quat_ns[source] > 0 && dt > 0) {
        double dot = fabs(prev[0] * q[0] + prev[1] * q[1] + prev[2] * q[2] + prev[3] * q[3]);
        /* Rounding can push the dot product a hair above 1, where acos is
         * undefined; clamp it. */
        const double angle = 2.0 * acos(dot > 1.0 ? 1.0 : dot);
        if (angle / ((double)dt * 1e-9) > worn_rad_s) last_moved_ns = capture_ns;
    }
    memcpy(prev, q, 4 * sizeof *q);
    last_quat_ns[source] = capture_ns;
}

/* A message of one Quaternion: the message is the quaternion. */
static void on_quat(int source, const uint8_t *data, uint32_t len, int64_t capture_ns) {
    double q[4];
    if (read_quat(data, len, q)) on_orientation(source, q, capture_ns);
}

/* An ImuQuat bundle: samples (field 2), each an ImuQuatSample with
 * t_offset_ns (field 1, from the bundle's first sample, whose time is the
 * message's capture time) and orientation (field 2, a foxglove.Quaternion).
 * Only the last sample is used ("Two shapes of IMU message" above). */
static void on_quat_bundle(int source, const uint8_t *data, uint32_t len, int64_t capture_ns) {
    visio_pbr r, sr;
    visio_pbf f, g;
    double q[4], last[4];
    int64_t last_ns = -1;
    visio_pbr_init(&r, data, len);
    while (visio_pbr_next(&r, &f) == 1) {
        if (f.field != 2 || f.wire != VISIO_PB_LEN) continue; /* ImuQuat.samples */
        uint64_t offset_ns = 0;
        bool have = false;
        visio_pbr_init(&sr, f.data, f.len);
        while (visio_pbr_next(&sr, &g) == 1) {
            if (g.field == 1) offset_ns = g.value;                         /* .t_offset_ns */
            if (g.field == 2) have = read_quat(g.data, g.len, q);          /* .orientation */
        }
        if (!have) continue;
        memcpy(last, q, sizeof q);
        last_ns = capture_ns + (int64_t)offset_ns;
    }
    if (last_ns >= 0) on_orientation(source, last, last_ns);
}

/* VISIO_EVENT_MESSAGE: copy the payload out, then hand it to the reader for
 * its topic's kind. `capture_ns` is the message's capture time. */
static void on_message(int32_t handle, int64_t capture_ns) {
    struct topic *t = topic_for(handle);
    if (!t || t->kind == KIND_NONE) return;
    int32_t n = visio_event_read_all(payload, sizeof payload);
    if (n < 0) return; /* larger than the buffer: skip it */
    visio_pbr msg;
    visio_pbr_init(&msg, payload, (uint32_t)n);
    switch (t->kind) {
        case KIND_BUTTON: on_button(&msg, capture_ns); break;
        case KIND_CAPTURE_STATE: on_capture_state(t, &msg, capture_ns); break;
        case KIND_QUAT: on_quat(t->source, payload, (uint32_t)n, capture_ns); break;
        case KIND_QUAT_BUNDLE: on_quat_bundle(t->source, payload, (uint32_t)n, capture_ns); break;
        case KIND_NONE: break;
    }
}

/* ---- entry points ------------------------------------------------------------ */

/* Called once at start. Read the settings and say which buttons do what; the
 * line appears in the plugin's log (/<device>/plugin/log). Returning 0 means
 * ready; there is nothing here that can fail. */
int32_t visio_init(void) {
    load_settings();
    visio_logf(VISIO_LOG_INFO, "record_gate: %s starts, %s stops", start_id, stop_id);
    return 0;
}

/* Called for every event. Kinds not handled here (timers, HTTP, shutdown...)
 * are ignored; this plugin keeps no state that must be saved at shutdown. */
void visio_event(int32_t kind, int32_t handle, int32_t size, int64_t value) {
    (void)size; /* visio_event_read_all finds the payload's size itself */
    switch (kind) {
        case VISIO_EVENT_TOPIC: on_topic(handle); break;
        case VISIO_EVENT_MESSAGE: on_message(handle, value); break; /* value: capture ns */
        case VISIO_EVENT_COMMAND_RESULT: on_command_result(handle); break; /* handle: request id */
        case VISIO_EVENT_CONFIG_CHANGED: load_settings(); break;
        default: break;
    }
}
