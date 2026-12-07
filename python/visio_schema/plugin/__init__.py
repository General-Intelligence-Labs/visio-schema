"""visio_schema.plugin — the plugin SDK: build, check, test and install plugins.

A plugin is a WebAssembly module a user installs on a Visio head or standalone
ego (docs/plugin/). This package is the host side of it:

* ``manifest`` — ``plugin.toml`` to ``PluginManifest``, and its rules
* ``profiles`` — each board class's limits (``sdk/limits/*.toml``)
* ``toolchain`` / ``build`` — wasi-sdk, and compiling a plugin
* ``wasm`` — what a module imports, exports and asks of memory
* ``package`` — the ``.vplugin`` file
* ``host`` / ``runner`` / ``scenario`` — the device's own host core, run on
  this machine with emulated backends, and the test scenarios that drive it
* ``device`` — installing and managing a plugin over the bus
* ``cli`` — the ``visio-plugin`` command

Internal: none of it is part of the pinned facade.
"""
