# UMI jaw encoder calibration

A magnetic encoder in the UMI gripper reads the jaw angle. The UMI turns that
angle into a **jaw width**, from 1.0 (fully open) to 0.0 (fully closed), using
two end positions stored on it. Recalibrate when the width is wrong, for
example when it no longer reaches 0.0 with the jaws closed or 1.0 with them
open, or after a repair.

You record the fully-open and fully-closed positions twice each. The script
checks every reading, stores the result on the UMI, and after a restart it
checks that the UMI reports the new width correctly. It takes about five
minutes. It changes nothing on the UMI except its encoder calibration.

**You need:**

- the UMI, unplugged from the headset;
- a USB cable for the UMI's USB-C port;
- a computer running **macOS, or Linux on x86-64** (Windows is not supported).

Calibrate one UMI at a time.

## Run it yourself

1. Install [uv](https://docs.astral.sh/uv/), which fetches everything else the
   script needs:

   ```bash
   curl -LsSf https://astral.sh/uv/install.sh | sh
   ```

   Open a new terminal afterwards so the `uv` command is found.

2. Download the script:

   ```bash
   curl -LO https://raw.githubusercontent.com/General-Intelligence-Labs/visio-schema/umi-encoder-calibration/tools/umi-encoder-calibration/umi_encoder_calibration.py
   ```

3. Unplug the UMI from the headset and plug its USB-C port into a USB port on
   your computer itself (not a hub). Wait 30 seconds for the UMI to start.

4. Run the script and follow what it says:

   ```bash
   uv run umi_encoder_calibration.py
   ```

   It asks you to hold the jaws fully **OPEN**, then fully **CLOSED**, then both
   again, pressing Enter each time. It then stores the calibration and asks you
   to unplug the UMI and plug it back in, because the UMI loads its calibration
   when it starts. Finally it asks for OPEN and CLOSED once more to check the
   result.

Without uv you need Python 3.10 to 3.13:

```bash
python3 -m venv umi-venv
umi-venv/bin/pip install visio-schema==0.9.1
umi-venv/bin/python umi_encoder_calibration.py
```

## For AI agents

You are helping a person recalibrate their UMI. Read this whole section first.

**The person moves the gripper; you run the script.** You cannot see or touch
the UMI, so the script works in short steps. Each step prints a few lines and
ends with exactly one line starting with `NEXT:`. Do what that line says, and
nothing else:

- When it says *Ask the person: "…"*, give the person that instruction word for
  word. Wait until they reply that they are holding the jaws that way, then run
  the command it names. Never run a `capture` or `verify` step before the
  person has confirmed. When the step has finished, tell them they can let go.
- When it says *Run: …*, run it. Run commands exactly as printed.
- When it says *Stop here*, stop. Tell the person the `PROBLEM:` line and
  suggest they contact GI Labs support.

Exit status 0 means the step succeeded. 1 means it did not: the `PROBLEM:` line
says why, and the `NEXT:` line says how to continue. Do not edit the script,
change its limits, skip steps, or run `write` before a `NEXT:` line asks for it.
Do not run the script without a step: that is the guided mode, which needs a
person at a terminal.

**Setup.** Work in a new empty folder. If `uv --version` fails, install uv with
`curl -LsSf https://astral.sh/uv/install.sh | sh` and use the full path it
prints (usually `~/.local/bin/uv`). Then download the script:

```bash
curl -LO https://raw.githubusercontent.com/General-Intelligence-Labs/visio-schema/umi-encoder-calibration/tools/umi-encoder-calibration/umi_encoder_calibration.py
```

Ask the person to unplug the UMI from the headset, plug its USB-C port into
this computer with a USB cable, and wait 30 seconds. Then run:

```bash
uv run umi_encoder_calibration.py status
```

From there, follow the `NEXT:` lines. The whole sequence is:

```
status → start → capture open → capture closed → capture open → capture closed
       → write → (person unplugs and replugs the UMI) → verify open → verify closed → done
```

A step can send you back to an earlier one, for example when the jaws moved
while a position was being recorded. That is expected; keep following `NEXT:`.
If you lose track — a cable came out, or a new session picks this up — run
`status`: it shows where the calibration of the plugged-in UMI stands and its
`NEXT:` line continues from there.
When `NEXT:` says the UMI is calibrated and checked, tell the person it is done
and give them the `Before:` and `Written` lines that `write` printed.

## Troubleshooting

| Message | What to do |
|---|---|
| No UMI found | Plug the UMI's USB-C port straight into the computer, not through the headset or a hub, and wait 30 s. Try another USB port, and a cable known to carry data. See *The computer does not see the UMI* below. |
| This is the headset | The computer is connected to the headset, not to a UMI. Unplug the UMI from the headset and plug the UMI itself into the computer. |
| … is connected, but it is not a UMI | Another GI Labs device is plugged in. Plug in the UMI. |
| The jaws moved while the position was being recorded | Hold the jaws firmly against the end and keep them still until told to let go. |
| CLOSED reads the same as OPEN | Either the jaws were not squeezed closed, or they were not fully open the first time. The recording starts over from OPEN. |
| The two OPEN (or CLOSED) positions do not match | One of the holds was not at the end. The recording starts over; push the jaws all the way each time. |
| The UMI has not restarted since the calibration was stored | Unplug it, wait 5 s, plug it back in, wait 30 s, and check again. |
| The encoder cannot detect its magnet | A hardware fault. Contact GI Labs support. |
| The UMI refused the calibration | Contact GI Labs support with the full message. |

**The computer does not see the UMI.** The UMI connects as a USB network
adapter and gives the computer an address of the form `10.x.y.1`; the UMI
itself is at `10.x.y.2`.

- *Linux:* `ip -4 addr` should list a new interface (named like `enx…` or
  `usb0`) with an address `10.x.y.1`. If the interface is there without an
  address, set it to obtain an address automatically (DHCP) in your network
  settings.
- *macOS:* in System Settings → Network, the new USB adapter should show as
  connected with an address `10.x.y.1`. If not, set its IPv4 configuration to
  *Using DHCP*.

If the UMI is reachable at some other address, pass it with
`--host ADDRESS`, before the step: `uv run umi_encoder_calibration.py --host 10.1.2.2 status`.

## How it works

The script connects to the UMI over its USB network link (TCP port 50001) and
speaks the [Visio protocol](../../docs/protocol/) using the published
[`visio-schema`](https://pypi.org/project/visio-schema/) package. It reads the
raw encoder stream (`/<unit>/encoder/0/raw`), and writes the result with a
`SetCalibration` command (`sensor_kind: ENCODER`). The UMI stores it and
reports it back on `/<unit>/encoder/0/info`. The UMI applies a stored encoder
calibration when it starts, which is why the check runs after a restart: it
compares the jaw width the UMI reports on `/<unit>/joint_states` with the width
the new calibration predicts. The UMI also restarts whenever it is unplugged,
so plugging it back into the headset applies the new calibration in any case.

Between steps, the calibration in progress is kept in a small file in the
system's temporary folder: recorded positions for up to 30 minutes, a written
calibration until it has been checked. `start` discards it.

Tests: `pip install visio-schema==0.9.1 pytest && pytest test_umi_encoder_calibration.py`.
They run every step against a simulated UMI; no hardware is needed.
