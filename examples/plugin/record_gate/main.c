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
 * A limitation of this example
 * ===========================================================================
 *
 * The worn check reads IMU topics that carry one Quaternion per message.
 * A device configured to bundle its IMU samples publishes ImuQuat messages
 * instead; this example ignores those topics, so on such a device nothing
 * ever counts as moving and every start is refused as "not worn". The
 * imu_motion example shows how to read both shapes. */
#include <math.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "visio_pb.h"     /* the SDK's minimal protobuf reader and writer */
#include "visio_plugin.h" /* the plugin ABI */

/* Topic handles are small integers; these tables are indexed by them. */
#define MAX_TOPICS 64
/* IMU topics followed for the worn check: the head's and its limbs'. */
#define MAX_SOURCES 8

/* What a topic handle refers to; KIND_NONE (0) for anything not used. */
enum kind { KIND_NONE = 0, KIND_BUTTON, KIND_CAPTURE_STATE, KIND_QUAT };

static enum kind topics[MAX_TOPICS];  /* indexed by topic handle */
static int topic_source[MAX_TOPICS]; /* quat topics: index into last_quat */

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
/* Whether the device is recording, from the latest CaptureState. */
static bool recording;
/* The request id of the StartRecording in flight, -1 when there is none, so
 * its answer can be told apart from the answers to other commands. */
static int32_t start_request = -1;
/* Where each event's payload is copied; events come one at a time. */
static uint8_t payload[2048];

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
    if (recording) {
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

/* VISIO_EVENT_TOPIC: a subscribed topic exists. Record what kind it is, by
 * its schema name (TopicInfo field 2); the topic's name does not matter
 * here, so field 1 is not read. Every IMU topic gets its own slot in
 * last_quat, up to MAX_SOURCES. */
static void on_topic(int32_t handle) {
    if (handle < 0 || handle >= MAX_TOPICS) return;
    int32_t n = visio_event_read_all(payload, sizeof payload);
    char schema[96] = "";
    visio_pbr r;
    visio_pbf f;
    visio_pbr_init(&r, payload, n > 0 ? (uint32_t)n : 0);
    while (visio_pbr_next(&r, &f) == 1)
        if (f.field == 2) visio_pbf_str(&f, schema, sizeof schema); /* TopicInfo.schema_name */
    topics[handle] = KIND_NONE;
    if (strcmp(schema, "visio_schema.v1.sensor.ButtonEvent") == 0) topics[handle] = KIND_BUTTON;
    if (strcmp(schema, "visio_schema.v1.sensor.CaptureState") == 0)
        topics[handle] = KIND_CAPTURE_STATE;
    /* One Quaternion per message only; see "A limitation" in the header. */
    if (strcmp(schema, "visio_schema.v1.ros.geometry_msgs.Quaternion") == 0 && sources < MAX_SOURCES) {
        topics[handle] = KIND_QUAT;
        topic_source[handle] = sources++;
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

/* A CaptureState: is the device recording? Its state is field 4, an enum
 * where STATE_RECORDING = 1. A missing field is the enum's 0 (idle), which
 * is why `recording` is reset before reading: protobuf leaves out fields
 * that hold their default. */
static void on_capture_state(const visio_pbr *msg) {
    visio_pbr r = *msg;
    visio_pbf f;
    recording = false;
    while (visio_pbr_next(&r, &f) == 1)
        if (f.field == 4) recording = f.value == 1; /* CaptureState.state, STATE_RECORDING */
}

/* A double field arrives as its 64 raw bits (wire type I64); reinterpret
 * them. memcpy is the portable way to do that in C. */
static double as_double(uint64_t bits) {
    double d;
    memcpy(&d, &bits, sizeof d);
    return d;
}

/* An IMU orientation on topic slot `source`. If the IMU turned faster than
 * worn_rad_s since its previous sample, note the time as last_moved_ns.
 *
 * The angle between two unit quaternions p and q is 2 * acos(|p . q|): the
 * dot product is the cosine of half the rotation between them, and the
 * absolute value picks the short way round (q and -q are the same
 * orientation). Angle over elapsed time is the average angular speed. */
static void on_quat(int source, const visio_pbr *msg, int64_t capture_ns) {
    visio_pbr r = *msg;
    visio_pbf f;
    double q[4] = {0, 0, 0, 0}; /* x, y, z, w: Quaternion fields 1..4, doubles */
    while (visio_pbr_next(&r, &f) == 1)
        if (f.field >= 1 && f.field <= 4 && f.wire == VISIO_PB_I64) q[f.field - 1] = as_double(f.value);
    /* Normalise; an all-zero quaternion is no orientation and is skipped. */
    const double norm = sqrt(q[0] * q[0] + q[1] * q[1] + q[2] * q[2] + q[3] * q[3]);
    if (norm < 1e-9) return;
    for (int i = 0; i < 4; i++) q[i] /= norm;
    double *prev = last_quat[source];
    const int64_t dt = capture_ns - last_quat_ns[source];
    /* last_quat_ns is 0 until this topic's first sample has been stored. */
    if (last_quat_ns[source] > 0 && dt > 0) {
        double dot = fabs(prev[0] * q[0] + prev[1] * q[1] + prev[2] * q[2] + prev[3] * q[3]);
        /* Rounding can push the dot product a hair above 1, where acos is
         * undefined; clamp it. */
        const double angle = 2.0 * acos(dot > 1.0 ? 1.0 : dot);
        if (angle / ((double)dt * 1e-9) > worn_rad_s) last_moved_ns = capture_ns;
    }
    memcpy(prev, q, sizeof q);
    last_quat_ns[source] = capture_ns;
}

/* VISIO_EVENT_MESSAGE: copy the payload out, then hand it to the reader for
 * its topic's kind. `capture_ns` is the message's capture time. */
static void on_message(int32_t handle, int64_t capture_ns) {
    if (handle < 0 || handle >= MAX_TOPICS || topics[handle] == KIND_NONE) return;
    int32_t n = visio_event_read_all(payload, sizeof payload);
    if (n < 0) return; /* larger than the buffer: skip it */
    visio_pbr msg;
    visio_pbr_init(&msg, payload, (uint32_t)n);
    switch (topics[handle]) {
        case KIND_BUTTON: on_button(&msg, capture_ns); break;
        case KIND_CAPTURE_STATE: on_capture_state(&msg); break;
        case KIND_QUAT: on_quat(topic_source[handle], &msg, capture_ns); break;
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
