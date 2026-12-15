"""Plugins compiled with wasi-sdk, run on the device's host core: the scaffold
end to end, the ABI's refusals, and hostile plugins failing for the right
reason. Skips without wasi-sdk or the built core (see conftest.py)."""
from __future__ import annotations

import pytest

from visio_schema.plugin import build, cli
from visio_schema.plugin import host as hostlib
from visio_schema.plugin.profiles import load_profiles
from visio_schema.plugin.runner import Runner
from visio_schema.plugin.scenario import run_scenario

_NOOP_EVENT = "void visio_event(int32_t k, int32_t h, int32_t s, int64_t v) {}\n"


def _run(project, module, profile, *, until_ms: int = 100) -> Runner:
    r = Runner(module, project.manifest, profile)
    r.start()
    r.run_until(r.clock_ns + until_ms * 1_000_000)
    return r


def _values(runner: Runner) -> dict[str, str]:
    """``name=value`` lines the plugin printed."""
    return dict(line.split("=", 1) for _, line in runner.logs if "=" in line)


# ---- the scaffold, end to end --------------------------------------------------------------

def test_scaffold_builds_and_passes(tmp_path, wasi_sdk, capsys) -> None:
    root = tmp_path / "counter"
    assert cli.main(["new", str(root)]) == 0
    assert cli.main(["build", str(root)]) == 0, capsys.readouterr()
    out = capsys.readouterr().out
    assert "ok   rv1106-ego    press" in out and "ok   rv1126b-head  press" in out
    (pkg,) = (root / "build").glob("*.vplugin")
    assert cli.main(["inspect", str(pkg)]) == 0
    assert "rv1106-ego: accepted" in capsys.readouterr().out


def test_failed_expectation_fails_the_build_and_writes_no_package(tmp_path, wasi_sdk,
                                                                  capsys) -> None:
    root = tmp_path / "counter"
    cli.main(["new", str(root)])
    test = root / "tests" / "press.toml"
    test.write_text(test.read_text().replace("pressed (1)", "pressed (2)"))
    assert cli.main(["build", str(root)]) == 1
    assert "no log line contains 'recording_start pressed (2)'" in capsys.readouterr().out
    assert not list((root / "build").glob("*.vplugin"))


def test_a_refused_plugin_fails_before_its_tests(tmp_path, wasi_sdk, capsys) -> None:
    root = tmp_path / "counter"
    cli.main(["new", str(root)])
    toml = root / "plugin.toml"
    toml.write_text(toml.read_text().replace("memory_kb = 256", "memory_kb = 4096"))
    assert cli.main(["build", str(root)]) == 1
    err = capsys.readouterr().err
    assert "rv1106-ego: resources.memory_kb 4096 KiB is over its 1024 KiB" in err
    assert "rv1126b-head" not in err


# ---- what the ABI refuses, without a trap -----------------------------------------------------

_PROBE = r"""
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <unistd.h>
#include "visio_plugin.h"

#define SHOW(name, expr) printf("%s=%ld\n", name, (long)(expr))

int32_t visio_init(void) {
    SHOW("log_bad_pointer", visio_log(VISIO_LOG_INFO, (const char *)0xFFFFFF00u, 512));
    SHOW("log_bad_level", visio_log(9, "x", 1));
    SHOW("read_outside_event", visio_event_read(0, (void *)16, 4));
    SHOW("output_undeclared", visio_output_str("nope", "foxglove.Log"));
    SHOW("output_bad_name", visio_output_str("Bad Name", "foxglove.Log"));
    SHOW("output_ok", visio_output_str("motion", "foxglove.Log") >= 0);
    SHOW("http_without_network", visio_http_request("", 0));
    SHOW("sound_unknown", visio_play_sound_str("nope"));
    SHOW("timer_cancel_unknown", visio_timer_cancel(12345));

    SHOW("escape", open("/data/../config/x", O_RDONLY) < 0 && errno == ENOTCAPABLE);
    SHOW("absolute", open("/etc/passwd", O_RDONLY) < 0);
    SHOW("config_write", open("/config/new", O_WRONLY | O_CREAT, 0644) < 0 && errno == EROFS);
    SHOW("recordings_write",
         open("/recordings/x", O_WRONLY | O_CREAT, 0644) < 0 && errno == EROFS);

    static char block[4096];
    int fd = open("/data/big", O_WRONLY | O_CREAT | O_TRUNC, 0644);
    long total = 0;
    ssize_t n;
    while ((n = write(fd, block, sizeof block)) > 0) total += n;
    SHOW("quota_bytes", total);
    SHOW("quota_enospc", n < 0 && errno == ENOSPC);
    close(fd);

    fprintf(stderr, "to stderr\n");
    return 0;
}
""" + _NOOP_EVENT


def test_the_abi_refuses_without_trapping(make_plugin, ego) -> None:
    project, module = make_plugin(_PROBE, storage_kb=64, tables="""
[[outputs]]
topic = "motion"
schema_name = "foxglove.Log"
""")
    r = _run(project, module, ego)
    assert r.running, r.host.last_error
    v = _values(r)
    assert v["log_bad_pointer"] == v["log_bad_level"] == v["read_outside_event"] == "-3"
    assert v["output_undeclared"] == "-1" and v["output_bad_name"] == "-3"
    assert v["output_ok"] == "1"
    assert v["http_without_network"] == "-1"
    assert v["sound_unknown"] == v["timer_cancel_unknown"] == "-3"
    for check in ("escape", "absolute", "config_write", "recordings_write", "quota_enospc"):
        assert v[check] == "1", check
    # The quota less the file's own entry (docs/plugin/environment.md).
    assert int(v["quota_bytes"]) == 64 * 1024 - 4096
    assert r.counters()["traps"] == 0
    levels = {line: level for level, line in r.logs}
    assert levels["to stderr"] == 3 and levels["output_ok=1"] == 2


_FEATURE_PROBE = r"""
#include <stdio.h>
#include "visio_plugin.h"
#include "visio_pb.h"

static int32_t request(const char *feature) {
    uint8_t buf[128];
    visio_pbw w;
    visio_pbw_init(&w, buf, sizeof buf);
    visio_pbw_str(&w, 1, "GET");
    visio_pbw_str(&w, 2, "http://10.23.50.1/a");
    if (feature) visio_pbw_str(&w, 7, feature);
    return visio_http_request(buf, w.len);
}

int32_t visio_init(void) {
    printf("plain=%d\n", request(0) > 0);
    printf("unknown_feature=%d\n", request("http3"));
    return 0;
}
""" + _NOOP_EVENT


def test_a_request_needing_an_unknown_feature_is_unsupported(make_plugin, ego) -> None:
    project, module = make_plugin(_FEATURE_PROBE, top="network = true")
    r = _run(project, module, ego)
    assert r.running, r.host.last_error
    v = _values(r)
    assert v["plain"] == "1"
    assert v["unknown_feature"] == "-6"
    assert [c.url for c in r.http_calls] == ["http://10.23.50.1/a"]


_ALLOWANCE_PROBE = r"""
#include <stdio.h>
#include "visio_plugin.h"

static int32_t out;
static uint8_t big[65537];

static void burst(const char *tag) {
    static uint8_t msg[100];
    long sent = 0;
    int32_t rc;
    while ((rc = visio_publish(out, msg, sizeof msg, 0)) == 0) sent++;
    printf("%s_published=%ld\n%s_publish_rc=%d\n", tag, sent, tag, rc);
}

int32_t visio_init(void) {
    static const uint8_t get_state[] = {0x0a, 0x01, 'x'}; /* target_device "x" */
    long commands = 0;
    int32_t rc;
    out = visio_output_str("motion", "foxglove.Log");
    printf("too_big=%d\n", visio_publish(out, big, sizeof big, 0));
    burst("first");
    while ((rc = visio_command(get_state, sizeof get_state)) > 0) commands++;
    printf("commands=%ld\ncommand_rc=%d\n", commands, rc);
    visio_timer(1000, 0);
    return 0;
}

void visio_event(int32_t k, int32_t h, int32_t s, int64_t v) {
    if (k == VISIO_EVENT_TIMER) burst("later");
}
"""


def test_publish_and_command_stop_at_the_boards_allowance(make_plugin, ego) -> None:
    """What a plugin sends costs the device outside the plugin's CPU budget,
    so the profile bounds it per second: past it, ERROR_LIMIT, not a queue."""
    project, module = make_plugin(_ALLOWANCE_PROBE, tables="""
[[outputs]]
topic = "motion"
schema_name = "foxglove.Log"
""")
    r = _run(project, module, ego, until_ms=1500)
    assert r.running, r.host.last_error
    v = _values(r)
    rt = ego.runtime
    assert v["too_big"] == "-2"  # larger than a whole second's bytes
    assert int(v["first_published"]) == rt["publish_messages_per_second"]
    assert v["first_publish_rc"] == v["later_publish_rc"] == v["command_rc"] == "-2"
    assert int(v["commands"]) == rt["commands_per_second"]
    assert int(v["later_published"]) == rt["publish_messages_per_second"]
    assert r.counters()["messages_published"] == 2 * rt["publish_messages_per_second"]


_BYTES_PROBE = r"""
#include <stdio.h>
#include "visio_plugin.h"

int32_t visio_init(void) {
    static uint8_t msg[1000];
    int32_t out = visio_output_str("motion", "foxglove.Log");
    long sent = 0;
    int32_t rc;
    while ((rc = visio_publish(out, msg, sizeof msg, 0)) == 0) sent++;
    printf("sent=%ld\nrc=%d\n", sent, rc);
    return 0;
}

void visio_event(int32_t k, int32_t h, int32_t s, int64_t v) {}
"""


def test_publish_stops_at_the_boards_bytes_per_second(make_plugin, ego) -> None:
    """Larger messages run out of the second's bytes before its count."""
    project, module = make_plugin(_BYTES_PROBE, tables="""
[[outputs]]
topic = "motion"
schema_name = "foxglove.Log"
""")
    r = _run(project, module, ego)
    assert r.running, r.host.last_error
    v = _values(r)
    rt = ego.runtime
    assert rt["publish_bytes_per_second"] // 1000 < rt["publish_messages_per_second"]
    assert int(v["sent"]) == rt["publish_bytes_per_second"] // 1000
    assert v["rc"] == "-2"


def test_log_lines_past_the_boards_allowance_are_dropped_and_counted(make_plugin, ego) -> None:
    """A chatty plugin loses lines, not the device's log: past the second's
    allowance a line is dropped and counted."""
    limit = ego.runtime["log_lines_per_second"]
    project, module = make_plugin(r"""
#include <stdio.h>
#include "visio_plugin.h"
int32_t visio_init(void) {
    for (int i = 0; i < %d; ++i) printf("line %%d\n", i);
    return 0;
}
void visio_event(int32_t k, int32_t h, int32_t s, int64_t v) {}
""" % (2 * limit))
    r = _run(project, module, ego)
    assert r.running, r.host.last_error
    lines = [line for _, line in r.logs if line.startswith("line ")]
    assert lines == [f"line {i}" for i in range(limit)]
    assert r.counters()["log_lines_dropped"] == limit


# ---- hostile plugins fail for the right reason ------------------------------------------------

def test_an_endless_loop_hits_the_instruction_limit(make_plugin, ego) -> None:
    project, module = make_plugin("""
#include "visio_plugin.h"
int32_t visio_init(void) { visio_timer(10, 0); return 0; }
void visio_event(int32_t k, int32_t h, int32_t s, int64_t v) {
    if (k == VISIO_EVENT_TIMER) { volatile unsigned x = 0; for (;;) x++; }
}
""")
    r = _run(project, module, ego)
    assert not r.running
    c = r.counters()
    assert c["traps"] == 1
    assert c["max_instructions_per_call"] == ego.runtime["instructions_per_call"]
    assert "instruction limit" in r.host.last_error


def test_memory_stops_at_the_manifest_ceiling(make_plugin, ego) -> None:
    project, module = make_plugin(r"""
#include <stdio.h>
#include <stdlib.h>
#include "visio_plugin.h"
static void *volatile sink;  /* or clang drops the unused allocations */
int32_t visio_init(void) {
    long kb = 0;
    while ((sink = malloc(16 * 1024))) kb += 16;
    printf("allocated=%ld\n", kb);
    return 0;
}
""" + _NOOP_EVENT, memory_kb=512)
    r = _run(project, module, ego)
    assert r.running, (r.host.last_error, r.logs)
    assert 256 < int(_values(r)["allocated"]) < 512
    assert r.counters()["peak_memory_kb"] == 512


def test_a_trap_stops_only_the_plugin(make_plugin, ego) -> None:
    project, module = make_plugin("""
#include "visio_plugin.h"
int32_t visio_init(void) { visio_timer(10, 0); return 0; }
void visio_event(int32_t k, int32_t h, int32_t s, int64_t v) {
    if (k == VISIO_EVENT_TIMER) *(volatile int *)0x7FFFFFF0 = 1;
}
""")
    r = _run(project, module, ego)
    assert not r.running and r.counters()["traps"] == 1
    assert "out of bounds" in r.host.last_error


def test_exit_in_init_fails_the_start(make_plugin, ego) -> None:
    project, module = make_plugin("""
#include <stdlib.h>
#include "visio_plugin.h"
int32_t visio_init(void) { exit(3); }
""" + _NOOP_EVENT)
    r = Runner(module, project.manifest, ego)
    assert not r.start()
    assert "exited with code 3" in r.host.last_error


def test_init_failure_is_reported(make_plugin, ego) -> None:
    project, module = make_plugin('#include "visio_plugin.h"\n'
                                  "int32_t visio_init(void) { return 7; }\n" + _NOOP_EVENT)
    result = run_scenario(None, module, project.manifest, ego)
    assert not result.passed
    assert any("visio_init" in f and "7" in f for f in result.failures), result.failures


def test_every_profile_runs_the_abis_the_core_runs(host_lib) -> None:
    for profile in load_profiles():
        assert list(profile.limits.abi_versions) == hostlib.abi_versions(), profile.name


def test_the_host_refuses_incomplete_limits(host_lib) -> None:
    from visio_schema.v1.plugin import manifest_pb2

    limits = {f: 1 for f in hostlib.LIMIT_FIELDS if f != "max_timers"}
    with pytest.raises(ValueError, match="host limits missing: max_timers"):
        hostlib.Host(None, manifest_pb2.PluginManifest(id="x"), limits, "/nonexistent",
                     "/nonexistent")


# ---- the package rules' C API: answers longer than a first guess, and errors ---------------

def _many_bad_outputs(n: int):
    from visio_schema.v1.plugin import manifest_pb2

    m = manifest_pb2.PluginManifest(id="com.example.many", name="Many", version="1.0.0")
    m.resources.memory_kb = 256
    for i in range(n):
        m.outputs.add(topic=f"Bad/{i:03}", schema_name="foxglove.Log")
    sentences = [f"output 'Bad/{i:03}': segments of [a-z0-9_] or '*', at most 64 characters"
                 for i in range(n)]
    return m, sentences


def test_a_problem_list_past_the_first_buffer_comes_back_whole(host_lib) -> None:
    from visio_schema.plugin.package import pack

    m, sentences = _many_bad_outputs(150)
    assert sum(len(f"{hostlib.INVALID_PACKAGE}\t{s}\n") for s in sentences) > 4096
    assert hostlib.manifest_problems(m.SerializeToString()) == sentences
    assert hostlib.package_problems(pack(m, b"\0asm\x01\0\0\0", {})) == [
        (hostlib.INVALID_PACKAGE, s) for s in sentences]


def test_the_c_apis_errors_raise_with_its_text(host_lib) -> None:
    from visio_schema.plugin.package import pack

    m, _ = _many_bad_outputs(0)
    package = pack(m, b"\0asm\x01\0\0\0", {})
    with pytest.raises(ValueError, match=r"^the manifest cannot be decoded$"):
        hostlib.manifest_problems(b"\xff")
    with pytest.raises(ValueError, match=r"^the limits cannot be decoded$"):
        hostlib.package_problems(package, b"\xff")
    with pytest.raises(ValueError, match=r"^the limits cannot be decoded$"):
        hostlib.package_verdict(package, b"\xff")
    with pytest.raises(ValueError, match=r"^line 1: x$"):
        hostlib.parse_profile("x")
    with pytest.raises(ValueError, match=r"."):
        hostlib.module_imports(b"not a module")


def test_a_sound_name_is_judged_by_the_devices_sentence(host_lib) -> None:
    assert hostlib.sound_name_problems("ready_2") == []
    assert hostlib.sound_name_problems("Beep") == [
        "sound 'Beep': [a-z0-9_], at most 32 characters"]
    assert hostlib.sound_name_problems("a" * 33) != []


def test_a_foreign_import_is_refused(make_plugin, ego) -> None:
    project, module = make_plugin("""
#include "visio_plugin.h"
__attribute__((import_module("env"), import_name("evil"))) int evil(void);
int32_t visio_init(void) { return evil(); }
""" + _NOOP_EVENT)
    problems = build.module_problems(module, 256, hostlib.import_allowed)
    assert problems == ["imports the runtime does not provide: env.evil"]
    assert "env.evil" in hostlib.module_imports(module)  # as the core's loader sees it
    r = Runner(module, project.manifest, ego)
    assert not r.start() and "env.evil" in r.host.last_error


def test_an_abi_mismatch_is_refused(make_plugin, ego) -> None:
    project, module = make_plugin('#include "visio_plugin.h"\n'
                                  "int32_t visio_init(void) { return 0; }\n" + _NOOP_EVENT)
    project.manifest.abi_version = 1
    r = Runner(module, project.manifest, ego)
    assert not r.start() and "ABI" in r.host.last_error


def test_a_command_module_is_refused(make_plugin, wasi_sdk, ego) -> None:
    project, _ = make_plugin('#include "visio_plugin.h"\n'
                             "int32_t visio_init(void) { return 0; }\n" + _NOOP_EVENT)
    project.build.cflags.append("-mexec-model=command")
    (project.root / "main.c").write_text(
        (project.root / "main.c").read_text() + "int main(void) { return 0; }\n")
    module = build.compile_plugin(project, wasi_sdk).read_bytes()
    assert any("_start" in p for p in build.module_problems(module, 256,
                                                             hostlib.import_allowed))
    r = Runner(module, project.manifest, ego)
    assert not r.start() and "_start" in r.host.last_error


def test_the_cpu_budget_fails_a_scenario(make_plugin, ego) -> None:
    """2M instructions every 100 ms is 20M/s: twice the 10 % of a core the
    rv1106 profile allows at its measured 100M instructions per second."""
    project, module = make_plugin("""
#include "visio_plugin.h"
int32_t visio_init(void) { visio_timer(100, 100); return 0; }
void visio_event(int32_t k, int32_t h, int32_t s, int64_t v) {
    if (k != VISIO_EVENT_TIMER) return;
    volatile unsigned x = 0;
    for (int i = 0; i < 400000; i++) x += i;
}
""", tests={"busy": "duration_ms = 10000\n"})
    result = run_scenario(project.tests[0], module, project.manifest, ego)
    assert not result.passed
    (failure,) = result.failures
    assert "over the 10 % budget" in failure
    assert 15 < result.cpu_peak_window_percent < 40


# ---- the SDK's C helpers ---------------------------------------------------------------------

_HELPERS = r"""
#include <stdio.h>
#include <string.h>
#include "visio_pb.h"
#include "visio_plugin.h"
#include "visio_sha256.h"

static void show_sha(const char *name, const void *data, size_t len) {
    uint8_t d[32]; char hex[65];
    visio_sha256(data, len, d); visio_hex(d, 32, hex);
    printf("%s=%s\n", name, hex);
}

static void show_hmac(const char *name, const void *key, size_t klen, const char *msg) {
    uint8_t d[32]; char hex[65];
    visio_hmac_sha256(key, klen, msg, strlen(msg), d); visio_hex(d, 32, hex);
    printf("%s=%s\n", name, hex);
}

int32_t visio_init(void) {
    show_sha("sha_abc", "abc", 3);
    show_sha("sha_56", "abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq", 56);
    show_hmac("hmac_jefe", "Jefe", 4, "what do ya want for nothing?");
    uint8_t key[131];
    memset(key, 0xaa, sizeof key);
    show_hmac("hmac_long_key", key, sizeof key,
              "Test Using Larger Than Block-Size Key - Hash Key First");

    /* An HttpRequest with a header longer than 127 bytes: its length widens. */
    static char value[200];
    memset(value, 'v', sizeof value - 1);
    uint8_t buf[512];
    visio_pbw w;
    visio_pbw_init(&w, buf, sizeof buf);
    visio_pbw_str(&w, 1, "PUT");
    visio_pbw_str(&w, 2, "https://example.com/a");
    uint32_t h = visio_pbw_begin(&w, 3);
    visio_pbw_str(&w, 1, "X-Long");
    visio_pbw_str(&w, 2, value);
    visio_pbw_end(&w, h);
    visio_pbw_varint(&w, 5, 30000);
    visio_publish(visio_output_str("req", "visio_schema.v1.plugin.HttpRequest"), buf, w.len, 0);

    visio_pbw small;
    visio_pbw_init(&small, buf, 4);
    visio_pbw_str(&small, 1, "too long");
    printf("overflow=%d\n", small.overflow);
    return 0;
}

void visio_event(int32_t kind, int32_t handle, int32_t size, int64_t value) {
    if (kind != VISIO_EVENT_MESSAGE) return;
    uint8_t buf[256];
    int32_t n = visio_event_read_all(buf, sizeof buf);
    visio_pbr r;
    visio_pbf f;
    visio_pbr_init(&r, buf, (uint32_t)n);
    int rc;
    while ((rc = visio_pbr_next(&r, &f)) == 1) {
        if (f.field == 1) printf("done_error=%lld\n", (long long)(int32_t)f.value);
        if (f.field == 2) {
            char s[64];
            visio_pbf_str(&f, s, sizeof s);
            printf("done_message=%s\n", s);
        }
        if (f.field == 3) printf("done_status=%llu\n", (unsigned long long)f.value);
        if (f.field == 6) printf("done_digest_len=%u\n", f.len);
    }
    printf("done_rc=%d\n", rc);
}
"""


def test_sdk_helpers(make_plugin, ego) -> None:
    from visio_schema.v1.plugin import abi_pb2

    project, module = make_plugin(_HELPERS, tables="""
[[subscribe]]
topic = "/test/in"

[[outputs]]
topic = "req"
schema_name = "visio_schema.v1.plugin.HttpRequest"
""")
    r = _run(project, module, ego)
    assert r.running, r.host.last_error
    done = abi_pb2.HttpDone(error=abi_pb2.ERROR_NETWORK, error_message="tls: refused",
                            status=503)
    done.body_digests.add(algorithm=abi_pb2.DIGEST_MD5, value=b"\1" * 16)
    r.deliver("/test/in", "visio_schema.v1.plugin.HttpDone", done.SerializeToString(),
              r.clock_ns)
    r.pump()
    v = _values(r)
    assert v["sha_abc"] == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    assert v["sha_56"] == "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1"
    # RFC 4231 cases 2 and 6.
    assert v["hmac_jefe"] == "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843"
    assert v["hmac_long_key"] == ("60e431591ee0b67f0d8a26aacbf5b77f"
                                  "8e0bc6213728c5140546040f0ee37f54")
    assert v["overflow"] == "1"
    (pub,) = r.published
    req = abi_pb2.HttpRequest.FromString(pub.payload)
    assert (req.method, req.url, req.timeout_ms) == ("PUT", "https://example.com/a", 30000)
    assert [(h.name, h.value) for h in req.headers] == [("X-Long", "v" * 199)]
    assert (v["done_error"], v["done_message"], v["done_status"]) == ("-8", "tls: refused", "503")
    assert (v["done_digest_len"], v["done_rc"]) == ("20", "0")
