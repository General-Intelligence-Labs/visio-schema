"""Regenerate the two notices: 16 kHz mono 16-bit PCM, as a device plays them.

    python make_sounds.py        # writes not_worn.wav and refused.wav here

A plugin's sounds are ordinary WAV files listed under [sounds] in
plugin.toml, and the build refuses any that is not 16 kHz, mono, signed
16-bit PCM (docs/plugin/package.md, "Sounds"). These two are synthesised
tones so the example needs no recording; a spoken prompt works just as well.
Convert any recording with:

    ffmpeg -i in.wav -ar 16000 -ac 1 -c:a pcm_s16le out.wav

Only the standard library is used.
"""
from __future__ import annotations

import math
import struct
import wave
from pathlib import Path

# Samples per second: the device's sound format.
RATE = 16000


def _tones(*notes: tuple[float, float]) -> bytes:
    """(frequency Hz, seconds) each, with a 5 ms fade at both ends.

    Returns raw PCM: one little-endian signed 16-bit sample after another.
    A frequency of 0 is silence, for a gap between two tones. The fades
    ramp each tone's loudness up from 0 and back down to 0, because a tone
    that starts or stops abruptly is heard as a click. The peak amplitude
    is 12000 of a possible 32767; the device's notice volume scales it.
    """
    out = bytearray()
    for hz, seconds in notes:
        n = int(RATE * seconds)  # this note's length in samples
        fade = int(RATE * 0.005)  # 5 ms, in samples
        for i in range(n):
            # 0 at the first and last sample, rising linearly to 1 over the
            # first and last 5 ms; silent throughout for a gap.
            gain = min(1.0, i / fade, (n - 1 - i) / fade) if hz else 0.0
            out += struct.pack("<h", int(12000 * gain * math.sin(2 * math.pi * hz * i / RATE)))
    return bytes(out)


def _write(name: str, pcm: bytes) -> None:
    """Write `pcm` as a WAV beside this script: 1 channel, 2 bytes a sample."""
    with wave.open(str(Path(__file__).with_name(name)), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)


if __name__ == "__main__":
    # not_worn: two short tones, the second lower ("uh-oh"), with an 80 ms
    # gap. refused: one long low tone. The names are the ones main.c passes
    # to visio_play_sound_str and plugin.toml lists under [sounds].
    _write("not_worn.wav", _tones((880, 0.15), (0, 0.08), (660, 0.15)))  # falling pair
    _write("refused.wav", _tones((220, 0.3)))                           # one low tone
