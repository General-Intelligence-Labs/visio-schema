"""The three examples (examples/plugin/): each builds and passes its own
scenarios on every profile, plus what a scenario cannot say."""
from __future__ import annotations

import errno
import hashlib
import hmac
import shutil
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from google.protobuf import descriptor_pool, json_format, message_factory
from google.protobuf.descriptor_pb2 import FileDescriptorSet

from visio_schema import read_mcap
from visio_schema.plugin import cli, wasm
from visio_schema.plugin.build import compile_plugin, custom_descriptors
from visio_schema.plugin.manifest import load_project
from visio_schema.plugin.profiles import load_profiles
from visio_schema.plugin.runner import HttpStub, Runner

EXAMPLES = Path(__file__).resolve().parents[3] / "examples" / "plugin"
EGO = load_profiles(["rv1106-ego"])[0]


@pytest.fixture
def example(tmp_path, wasi_sdk):
    """A copy of an example, so its build/ stays out of the source tree."""
    def copy(name: str) -> Path:
        return Path(shutil.copytree(EXAMPLES / name, tmp_path / name))
    return copy


@pytest.mark.parametrize("name", ["imu_motion", "record_gate", "recording_uploader"])
def test_example_builds_and_passes(example, name, capsys) -> None:
    root = example(name)
    assert cli.main(["build", str(root)]) == 0, capsys.readouterr()
    assert list((root / "build").glob("*.vplugin"))


def _compiled(root: Path, wasi_sdk):
    project = load_project(root)
    return project, compile_plugin(project, wasi_sdk).read_bytes()


def test_motion_events_decode_from_the_package_descriptors(example, wasi_sdk) -> None:
    project, module = _compiled(example("imu_motion"), wasi_sdk)
    fds = FileDescriptorSet.FromString(custom_descriptors(project))
    pool = descriptor_pool.DescriptorPool()
    for f in fds.file:
        pool.Add(f)
    motion_event = message_factory.GetMessageClass(
        pool.FindMessageTypeByName("com.gilabs.example.imu_motion.MotionEvent"))

    fixture = project.root / "tests" / "fixtures" / "turn.mcap"
    with Runner(module, project.manifest, EGO) as r:
        assert r.start(), r.host.last_error
        first = None
        for msg, ch in read_mcap(str(fixture)):
            at = msg.timestamp.ToNanoseconds() - (first := first or msg.timestamp.ToNanoseconds())
            r.at(r.start_ns + at, lambda m=msg, c=ch, t=r.start_ns + at:
                 r.deliver(c.topic, c.schema_name, m.payload, t))
        r.run_until(r.start_ns + 5 * 10**9)
        events = [json_format.MessageToDict(motion_event.FromString(p.payload))
                  for p in r.published if p.topic == "/head/plugin/motion"]
    assert [(e["source"], e.get("moving", False)) for e in events] == [("head", True),
                                                                      ("head", False)]
    assert events[0]["speedRadS"] > 0.5


# ---- the uploader ---------------------------------------------------------------------

_S3 = {"endpoint": "https://s3.us-east-1.amazonaws.com", "bucket": "rigs",
       "region": "us-east-1", "access_key": "AKIDEXAMPLE",
       "secret_key": "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY", "prefix": "fleet/"}


def _uploader(root: Path, module, project, settings, **kw) -> Runner:
    return Runner(module, project.manifest, EGO, settings=settings,
                  recordings=root / "tests" / "fixtures" / "recordings", **kw)


def _expected_sigv4(method: str, url: str, headers: dict, secret: str, region: str) -> str:
    """AWS's SigV4 for a request signing host, x-amz-content-sha256 and x-amz-date."""
    u = urlsplit(url)
    date = headers["x-amz-date"]
    payload = headers["x-amz-content-sha256"]
    signed = "host;x-amz-content-sha256;x-amz-date"
    canonical = (f"{method}\n{u.path}\n\nhost:{u.netloc}\nx-amz-content-sha256:{payload}\n"
                 f"x-amz-date:{date}\n\n{signed}\n{payload}")
    scope = f"{date[:8]}/{region}/s3/aws4_request"
    to_sign = (f"AWS4-HMAC-SHA256\n{date}\n{scope}\n"
               + hashlib.sha256(canonical.encode()).hexdigest())
    key = f"AWS4{secret}".encode()
    for part in (date[:8], region, "s3", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    return hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()


def test_uploader_sigv4_is_aws_sigv4(example, wasi_sdk) -> None:
    root = example("recording_uploader")
    project, module = _compiled(root, wasi_sdk)
    with _uploader(root, module, project, _S3, http=[HttpStub(status=200)]) as r:
        assert r.start(), r.host.last_error
        r.run_until(r.clock_ns + 10**9)
        calls = r.http_calls
    assert len(calls) == 3
    for call in calls:
        assert call.url.startswith("https://rigs.s3.us-east-1.amazonaws.com/fleet/session_0000")
        assert call.headers["x-amz-content-sha256"] == "UNSIGNED-PAYLOAD"
        want = _expected_sigv4("PUT", call.url, call.headers, _S3["secret_key"], "us-east-1")
        auth = call.headers["Authorization"]
        assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
        assert auth.endswith(f"Signature={want}")


def test_uploader_signs_the_payload_when_the_store_asks(example, wasi_sdk) -> None:
    root = example("recording_uploader")
    project, module = _compiled(root, wasi_sdk)
    refuse = HttpStub(status=403, body=b"<Code>XAmzContentSHA256Mismatch</Code>", times=1)
    with _uploader(root, module, project, _S3, http=[refuse, HttpStub(status=200)]) as r:
        assert r.start(), r.host.last_error
        r.run_until(r.clock_ns + 10**9)
        calls = r.http_calls
    first, *signed = calls
    assert first.headers["x-amz-content-sha256"] == "UNSIGNED-PAYLOAD"
    assert len(signed) == 3
    for call in signed:
        assert call.headers["x-amz-content-sha256"] == call.body_sha256
        want = _expected_sigv4("PUT", call.url, call.headers, _S3["secret_key"], "us-east-1")
        assert call.headers["Authorization"].endswith(f"Signature={want}")


def test_uploader_sends_whole_files_and_resumes_from_its_ledger(example, wasi_sdk,
                                                                tmp_path) -> None:
    root = example("recording_uploader")
    project, module = _compiled(root, wasi_sdk)
    settings = {"endpoint": "http://192.168.1.10:8000"}
    workdir = tmp_path / "device"
    with _uploader(root, module, project, settings, http=[HttpStub(status=200)],
                   workdir=workdir) as r:
        assert r.start(), r.host.last_error
        r.run_until(r.clock_ns + 10**9)
        sent = {urlsplit(c.url).path.lstrip("/"): c for c in r.http_calls}
        r.shutdown()
    for rel, call in sent.items():
        local = (root / "tests" / "fixtures" / "recordings" / rel).read_bytes()
        assert call.body == local
    ledger = (workdir / "data" / "ledger").read_text().splitlines()
    assert sorted(line.split()[0] for line in ledger) == sorted(sent)

    with _uploader(root, module, project, settings, http=[HttpStub(status=200)],
                   workdir=workdir) as r:
        assert r.start(), r.host.last_error
        r.run_until(r.clock_ns + 10**9)
        assert r.http_calls == []
        assert any("3 part(s) on the card" in line for _, line in r.logs)


def test_uploader_retries_a_part_the_device_holds(example, wasi_sdk) -> None:
    """EBUSY on open (a recording, the device's own upload or a format holds
    the session) is not "gone from the card": the part waits for the next
    30 s rescan and is sent then."""
    root = example("recording_uploader")
    project, module = _compiled(root, wasi_sdk)
    settings = {"endpoint": "http://192.168.1.10:8000"}
    with _uploader(root, module, project, settings, http=[HttpStub(status=200)]) as r:
        held_until = r.clock_ns + 10 * 10**9
        real_open = r.open_recording

        def open_recording(path: str):
            if "session_00001" in path and r.clock_ns < held_until:
                return errno.EBUSY, -1
            return real_open(path)

        r.open_recording = open_recording
        assert r.start(), r.host.last_error
        r.run_until(r.clock_ns + 10**9)
        before = [urlsplit(c.url).path for c in r.http_calls]
        r.run_until(r.start_ns + 32 * 10**9)
        after = [urlsplit(c.url).path for c in r.http_calls]
        logs = [line for _, line in r.logs]
    assert before == ["/session_00002/part_0000.mcap"]
    assert after == [*before, "/session_00001/part_0000.mcap", "/session_00001/session.json"]
    assert any("session_00001/part_0000.mcap" in line and "later" in line for line in logs)


def test_uploader_syncs_its_ledger(example, wasi_sdk) -> None:
    """The ledger is what makes the upload resumable, so each line is made
    durable (recordings.md's upload pattern): the module calls fsync."""
    _, module = _compiled(example("recording_uploader"), wasi_sdk)
    assert ("wasi_snapshot_preview1", "fd_sync", "func") in wasm.parse(module).imports
