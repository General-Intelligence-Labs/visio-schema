# The `.vplugin` package

A `.vplugin` file is one serialized `visio_schema.v1.plugin.PluginPackage`
([`plugin/manifest.proto`](../../proto/visio_schema/v1/plugin/manifest.proto)).
`visio-plugin build` writes it to `build/<id>-<version>.vplugin` once every
check and test passes; `visio-plugin inspect` shows one.

| # | Field | |
|---|---|---|
| 1 | `format` | 1 |
| 2 | `manifest` | The `PluginManifest` ([`manifest.md`](manifest.md)) |
| 3 | `module` | The WebAssembly module |
| 4 | `descriptors` | A serialized `FileDescriptorSet` with the plugin's own output types and what they import; empty when every output uses a visio-schema or foxglove type |
| 5 | `signature` | Reserved for package signing; ignored today |
| 6 | `sounds` | `{name, wav}`, sorted by name |

The whole package is at most the board's `max_package_bytes`, and never more
than 2 MiB. The build serializes it deterministically: the same inputs give the
same bytes.

## What a device checks at install

The same checks `visio-plugin build` runs, so a package that built is not
refused for these. They have one implementation (`cpp/src/plugin/package/`),
which the device runs and the SDK runs through `libvisio_plugin_host`; a client
that checks a package before sending it is held to the same verdicts by
`tests/golden/plugin_package_vectors.txt`.

- the format, and the manifest's rules;
- `abi_version` is one the device runs, and it knows every `required_features`;
- the package, `memory_kb`, `storage_kb`, the output count, the sounds and the
  settings fit its `PluginLimits`;
- the module: a reactor, exporting `visio_abi_version`, `visio_init` and
  `visio_event`, importing nothing the runtime does not provide, its starting
  memory within `memory_kb`;
- every sound is a WAV of the format below;
- `descriptors` decode as a whole, and every output's schema is a
  visio-schema or foxglove type, or is in them.

## Custom schemas

An output whose type is the plugin's own is declared in a `.proto` listed in
`[build] protos`. Its descriptor goes into the package, and from there into the
device's announce of that topic, exactly as the device's own topics carry
theirs, so a recording holding it stays self-describing: Foxglove, the
`visio_schema` reader and any protobuf tool decode it. Name the package
reverse-DNS (`com.example.motion`) so it cannot collide with another plugin's.

The `imu_motion` example publishes `com.gilabs.example.imu_motion.MotionEvent`
this way.

## Sounds

A plugin's sounds are WAVs of **16 kHz mono signed 16-bit PCM**, the format of
the device's own voice notices. All of them together are at most the board's
`max_sound_bytes` (256 KiB is 8 s). A device prepares them once at install and
plays them on its notice player, at the notice volume, with `play_sound`; muted,
it plays nothing. A device without a speaker installs them too and answers
`ERROR_UNSUPPORTED`.

```bash
ffmpeg -i in.wav -ar 16000 -ac 1 -c:a pcm_s16le out.wav
```
