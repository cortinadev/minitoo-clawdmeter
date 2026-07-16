# ditoo-clawdmeter

Shows Claude Code's live usage on a **Divoom Ditoo**'s 16x16 pixel display,
with a friendly mascot in the middle of a color-coded usage ring. Inspired by
[Clawdmeter](https://github.com/HermannBjorgvin/Clawdmeter).

![preview](previews/redesign.png)

No API key needed beyond your existing Claude Code login. Hooks into Claude
Code so the display updates automatically as you work.

---

## What it shows

| Event | On screen |
|---|---|
| You submit a prompt | **working**: mascot at a laptop |
| Claude finishes and stops | **usage ring**: mascot plus your real 5-hour usage percentage, colored green, yellow, orange, or red |
| Session ends | **sleep**: mascot with eyes closed |

---

## Prerequisites

- **macOS** (the native transport uses IOBluetooth; on Linux there's a
  BlueZ-based path instead, see below).
- **Xcode Command Line Tools**, for `swiftc` (compiles the native Bluetooth
  helper). Install with:
  ```bash
  xcode-select --install
  ```
- **Python 3.9+** with `pip3`.
- **Homebrew** (recommended), to install `blueutil`:
  ```bash
  brew install blueutil
  ```
  `blueutil` is only needed for the `list-devices` command, which finds the
  Ditoo's Bluetooth MAC address for you. You can skip it and find the MAC
  manually in System Settings > Bluetooth if you prefer.
- A **Divoom Ditoo**, paired over Bluetooth.

---

## Install

```bash
git clone <this repo>
cd ditoo-clawdmeter

# Install the one Python dependency:
pip3 install -r requirements.txt

# Build the native macOS Bluetooth helper:
tools/build_native.sh
```

`tools/build_native.sh` runs `swiftc` and drops the compiled binary at
`ditoo_clawdmeter/bin/ditoo_send`. If this step fails with a message about a
missing compiler, run `xcode-select --install` first and try again.

Two ways to run the CLI from here:

- **No install**: use the launcher script directly, `./ditoo-clawdmeter <command>`.
- **Installed on PATH**: `pip3 install -e .`, then use `ditoo-clawdmeter <command>` from anywhere.

The rest of this guide uses `./ditoo-clawdmeter`; swap in `ditoo-clawdmeter`
if you installed it on your PATH.

Try the visuals before touching any hardware:

```bash
./ditoo-clawdmeter preview gauge --percent 82 --state working -o test.png
./ditoo-clawdmeter preview waiting -o test.png
```

Each command writes a PNG you can open to see what the 16x16 frame looks
like, scaled up.

---

## Connecting to the Ditoo (macOS)

1. **Pause any music** playing through the Ditoo. Active audio streaming can
   block or delay the Bluetooth channel the display uses; see Troubleshooting
   below if connections seem flaky.
2. **Pair the Ditoo** in System Settings > Bluetooth, if you haven't already.
3. **Find its MAC address:**
   ```bash
   ./ditoo-clawdmeter list-devices
   ```
   This lists your paired Bluetooth devices and flags the one with "ditoo" in
   its name. Copy the MAC address shown (format `11-75-58-f3-0b-65`).
4. **Configure the device:**
   ```bash
   ./ditoo-clawdmeter configure --transport macos --mac 11-75-58-f3-0b-65 --brightness 80
   ```
   Replace the MAC with the one from step 3. This writes
   `~/.config/ditoo-clawdmeter/config.json`, so you only need to do this once.
5. **Test the connection:**
   ```bash
   ./ditoo-clawdmeter test
   ```
   This cycles through every status and usage gauge on the physical screen.
   If you see the mascot animate through its states, you're set up correctly.

### Linux / Raspberry Pi

BlueZ doesn't take over the Ditoo's audio profile the way macOS does, so a
direct RFCOMM connection tends to be more reliable there:

```bash
./ditoo-clawdmeter configure --transport rfcomm --mac AA:BB:CC:DD:EE:FF --channel 1
```

If channel 1 doesn't work, try 2 or 3; the exact channel can vary by
firmware/pairing state.

---

## Claude Code hooks

```bash
./ditoo-clawdmeter install-hooks       # writes into ~/.claude/settings.json
./ditoo-clawdmeter uninstall-hooks     # removes them, leaves other hooks alone
```

This wires `UserPromptSubmit`, `Notification`, `Stop`, `SessionStart`, and
`SessionEnd`. **Start a new Claude Code session** after installing: hooks are
read when a session starts, not reloaded into a session that's already
running.

`Stop` and `SessionStart` fetch your real usage percentage (via a minimal
`/v1/messages` call, reading the `anthropic-ratelimit-unified-5h-utilization`
response header) and show it as the usage ring. If the API is unreachable,
it silently falls back to a plain idle mascot instead of erroring.

---

## Buttons and lever (experimental, partial)

Some of the Ditoo's physical controls report their state over Bluetooth,
others don't (checked by direct observation):

| Control | Reports over Bluetooth? |
|---|---|
| Volume **+ / -** | yes, reports the new volume level |
| **Brightness** button | yes, reports a view/state dump |
| **Lever** (pull down) | yes, reliably |
| **M** button | no, local only |
| **Arrow** buttons | no, local only |

Listen for them:

```bash
python3 tools/listen_buttons.py <MAC>
```

Logs each readable event with a timestamp to the console and to
`~/.config/ditoo-clawdmeter/buttons.log`. Currently logging only, not wired
to any action.

---

## Command reference

```
list-devices                 list paired Bluetooth devices (find the Ditoo's MAC)
configure [--transport --mac --channel --brightness]
preview <state|gauge> [--percent N] [--state S] [-o out.png]
show <state>                 push a status frame (working/waiting/idle/sleep/error/off)
gauge <percent> [--state S]  push the usage ring
brightness <0-100>
test                         cycle through every state/gauge on the device
hook [--default STATE]       reads a Claude Code hook event on stdin
watch-usage [--interval N] [--once]
install-hooks / uninstall-hooks
```

Config precedence: CLI flag, then environment variable
(`DITOO_TRANSPORT`, `DITOO_MAC`, `DITOO_CHANNEL`, `DITOO_BRIGHTNESS`), then
`~/.config/ditoo-clawdmeter/config.json`.

---

## Troubleshooting

**`tools/build_native.sh` fails with a compiler error.**
Install Xcode Command Line Tools: `xcode-select --install`. Then re-run the
build script.

**`list-devices` says "blueutil not found".**
Install it with `brew install blueutil`, or skip the command and find the
Ditoo's MAC manually in System Settings > Bluetooth (click the device, the
address is shown in its details).

**A command times out or fails to connect.**
This is almost always the Ditoo's audio profile being active. Pause any
music or audio playing through it and try again. Commands already retry a
few times on their own; if it still fails after that, wait a couple of
seconds and re-run.

**Hooks are installed but nothing happens in Claude Code.**
Make sure you started a **new** Claude Code session after running
`install-hooks`; hooks already running in an open session won't pick up the
change. Also confirm music isn't playing through the Ditoo (see above).

**The mascot looks like a blank blob or is missing legs.**
This only happens with custom/manual resizes below the tested minimum size.
The shipped renders (`render.py`) are already tuned to avoid this; if you're
modifying `_mini_clawd`'s target size, keep it at 14px or larger.

**`ModuleNotFoundError: No module named 'PIL'` when a hook fires.**
`install-hooks` pins the exact Python interpreter it was run with into the
hook command, so this shouldn't happen if you ran it with the same Python
you used for `pip3 install -r requirements.txt`. If you've since deleted or
moved that Python (for example, a virtualenv you later removed), re-run
`install-hooks` with a Python that has Pillow installed.

---

## Tests

```bash
python3 tests/test_protocol.py
```

---

## Limitations

- 16x16 is small: only 1 to 3 digit numbers read clearly, no room for a
  multi-metric dashboard. The design intentionally shows one clear signal.
- Active audio playback on the Ditoo can block or delay the Bluetooth
  connection; pause music before use.
- Mascot renders below 14px can lose eye/leg detail under nearest-neighbour
  downscaling; see `_mini_clawd` in `render.py`.
- Don't use the `/dev/cu.Ditoo-audio-*` serial port. It's audio-only and
  never reaches the display.

## Credits

Inspired by [Clawdmeter](https://github.com/HermannBjorgvin/Clawdmeter).
