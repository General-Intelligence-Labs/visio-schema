"""buf.gen.yaml's Python plugins emit gencode the declared protobuf floor loads.

protoc stamps a minimum runtime into every generated _pb2.py. A plugin newer
than the floor in pyproject.toml produces bindings that an in-range install
refuses at import, so the pin and the floor move together.
"""
import re

import _golden

PLUGIN = re.compile(r"remote: buf\.build/protocolbuffers/(python|pyi):v(\d+)\.\d+$", re.M)
FLOOR = re.compile(r'"protobuf>=7\.(\d+)"')


def test_plugins_are_pinned_to_the_runtime_floor():
    plugins = dict(PLUGIN.findall((_golden.REPO / "buf.gen.yaml").read_text()))
    floors = set(FLOOR.findall((_golden.REPO / "python" / "pyproject.toml").read_text()))
    assert set(plugins) == {"python", "pyi"}, "a Python plugin is not pinned to a version"
    assert len(floors) == 1, f"pyproject.toml declares several protobuf floors: {floors}"
    assert set(plugins.values()) == floors
