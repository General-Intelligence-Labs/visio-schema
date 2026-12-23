"""Replay tests/golden/plugin_package_vectors.txt through the SDK.

The SDK runs the device's own package rules (libvisio_plugin_host), so each
case's verdict and message must be what the corpus says a device answers, and
the limit problems it lists must be exactly the case's kinds, in order. A
regeneration check keeps the committed corpus equal to its generator.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import _golden

from visio_schema.plugin import host as hostlib

V = _golden.load("plugin_package_vectors.txt")
LIMITS = V["limits"]
CASES = sorted(k.removesuffix(".package") for k in V if k.endswith(".package"))

# The kind the corpus names an abi/limit problem by: the subject its sentence
# opens with.
_KINDS = (("ABI ", "abi"), ("required features ", "features"), ("package ", "package"),
          ("resources.memory_kb ", "memory"), ("resources.storage_kb ", "storage"),
          ("outputs ", "outputs"), ("sounds ", "sounds"), ("settings ", "settings"))


def _kind(sentence: str) -> str:
    return next((kind for prefix, kind in _KINDS if sentence.startswith(prefix)),
                f"<{sentence}>")


def test_the_committed_corpus_is_what_the_generator_writes():
    gen = _golden.load_generator("gen_plugin_package_vectors")
    assert (_golden.GOLDEN_DIR / "plugin_package_vectors.txt").read_text() == gen.render()


def test_every_case_has_its_fields():
    for case in CASES:
        for field in ("verdict", "message", "kinds"):
            assert f"{case}.{field}" in V, case


@pytest.mark.usefixtures("host_lib")
@pytest.mark.parametrize("case", CASES)
def test_the_verdict_is_what_a_device_answers(case):
    verdict = V[f"{case}.verdict"].decode()
    message = V[f"{case}.message"].decode()
    got = hostlib.package_verdict(V[f"{case}.package"], LIMITS)
    assert (got or ("ok", "")) == (verdict, message)


@pytest.mark.usefixtures("host_lib")
@pytest.mark.parametrize("case", CASES)
def test_the_limit_problems_are_the_kinds(case):
    kinds = [k for k in V[f"{case}.kinds"].decode().split(",") if k]
    problems = hostlib.package_problems(V[f"{case}.package"], LIMITS)
    assert [_kind(s) for code, s in problems if code != hostlib.INVALID_PACKAGE] == kinds
