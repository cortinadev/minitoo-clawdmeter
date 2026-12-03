# minitoo-clawdmeter

Claude Code status on a **Divoom MiniToo** (160x128 TFT): Clawd plus the
combined state of every Claude Code session open on your computer, and your
5-hour and 7-day usage meters. When a session needs you, a big alert takes
over the screen.

![All screens, rendered with the bundled static sprites](previews/states.png)

*Unofficial. Not affiliated with or endorsed by Anthropic or Divoom.* A fork of
[ismkdc/ditoo-clawdmeter](https://github.com/ismkdc/ditoo-clawdmeter), ported
from the Divoom Ditoo (16x16 LED matrix) to the MiniToo. See
[Credits and licensing](#credits-and-licensing), including an important note
about Clawd.

## What to expect

This is a status board, not a real-time display. Measured on a MiniToo
(firmware 2.4.0) with macOS:

- **Each update takes about 4 s.** Roughly 2 s of that is opening the Bluetooth
  channel (the first attempt always times out and is retried).
- **Whatever was sent stays on screen, looping, until the next send.** Observed
  for more than half an hour.
- **The MiniToo can stay connected as a speaker.** You do not need to disconnect
  the audio.
- **Only one client can talk to it at a time.** While an update is being sent,
  the Divoom app cannot connect.
- Usage numbers come from a tiny API request (see [Usage](#usage-meters)).

## How it works

```
Claude Code hooks -> minitoo-clawdmeter hook   fast: records this session's state
                          |  (only if the screen should change)
                          v
                  minitoo-clawdmeter sync      detached; lock + signature of the
                          |                    last thing sent; sends only on change
                          v
        render.py (Pillow) -> protocol.py -> tools/minitoo_send.swift (RFCOMM)
```

The hook never touches Bluetooth or the network, so it does not slow Claude
Code down. Sync runs separately, takes a device lock, and skips the send when
the scene is identical to what the screen already shows.

## Requirements

- A Divoom MiniToo, paired with your computer (it can also be in use as a
  speaker).
- **macOS** with Xcode Command Line Tools (`xcode-select --install`) to
  compile the Bluetooth helper. This is the only tested transport.
- Python 3.9+ and [Pillow](https://pypi.org/project/Pillow/).
- [Claude Code](https://claude.com/claude-code), logged in.
- Linux has an untested `rfcomm` transport (BlueZ socket); see
  [Limitations](#limitations).

## Install

```bash
git clone https://github.com/cortinadev/minitoo-clawdmeter.git
cd minitoo-clawdmeter
pip3 install -r requirements.txt     # Pillow
tools/build_native.sh                # compiles minitoo_clawdmeter/bin/minitoo_send
```

Run it from the checkout with `./minitoo-clawdmeter` (no install step), or
`pip install .` to get a `minitoo-clawdmeter` command. The hooks pin the
absolute path of the checkout and of the Python interpreter that ran
`install-hooks`, so keep the folder where it is, and install Pillow for that
same interpreter.

## Connect and configure

1. Pair the MiniToo in System Settings > Bluetooth.
2. Find its MAC address:
   ```bash
   ./minitoo-clawdmeter list-devices
   ```
   The MiniToo is flagged and the matching `configure` command is printed.
3. Save it:
   ```bash
   ./minitoo-clawdmeter configure --mac AA-BB-CC-DD-EE-FF
   ```
4. Check everything (config, helper, hooks, OAuth token, and a read-only ping
   to the device):
   ```bash
   ./minitoo-clawdmeter doctor
   ```
   `doctor --no-ping` skips the device.
5. Optionally cycle through every screen on the device: `./minitoo-clawdmeter test`.

macOS may ask to allow Bluetooth access for your terminal the first time.

## Hook it into Claude Code

```bash
./minitoo-clawdmeter install-hooks
```

This adds one command to each of `SessionStart`, `UserPromptSubmit`,
`PostToolUse`, `Notification`, `Stop` and `SessionEnd` in
`~/.claude/settings.json`. Other hooks and settings are kept, a timestamped
backup is written first, and running it again changes nothing. Remove them with
`uninstall-hooks`. Use `--settings PATH` (or `MINITOO_CLAUDE_SETTINGS`) to edit
another settings file.

Restart running Claude Code sessions (or open `/hooks`) so they pick up the
change.

## What you see

Several sessions are collapsed into one state, in this priority:
**waiting > working > idle > sleep**.

| State | When | Screen |
|---|---|---|
| waiting | any session needs you (permission prompt, question) | Amber banner with the message ("Permission needed!", "Question for you", "Needs attention") filling the top half, Clawd pointing below it, session counts. No usage meters: the alert owns the screen. |
| working | a session is running (prompt submitted, tool used) | Clawd at a laptop, session counts, usage meters |
| idle | sessions are open but none is working | Clawd at rest, session counts, usage meters |
| sleep | no sessions open | Clawd asleep, usage meters |

Session counts are a coloured square plus a number per state, in a column on
the right (up to 99). A session that has not reported for `stale_hours` (default
12) is treated as dead; so is one whose Claude Code process has exited, when the
hook could identify that process (checked at the next event of any session).
The "waiting for your input" notification Claude Code sends about a minute
after every stop is deliberately treated as idle, not waiting.

An `error` screen (red Clawd with "!") exists for previews and `test`, but the
hooks never produce it.

### Usage meters

Two meters, **5H** and **7D**: percentage, a bar coloured by level (green below
50%, amber below 75%, orange below 90%, red above), and the time until reset
(e.g. `45m`, `2h15`, `3d6h`). Reset times are rounded up, so the screen never
promises a reset sooner than the real one.

- The numbers come from one minimal request (`max_tokens=1`, Haiku) to the
  Anthropic API, authenticated with your Claude Code login (read from
  `~/.claude/.credentials.json` or the macOS Keychain; the token is only held in
  memory). The rate-limit headers of the response carry the usage. It is a real
  completion, so it has a **small cost per query**.
- Results are cached (`usage_ttl`, default 5 min, minimum 1 min). Failed
  attempts also respect the cache window. Data older than 2 hours is not shown.
- **Some accounts return no 5-hour window data.** Then only the weekly meter
  is shown, full width.
- With no usage data at all, Clawd moves down and a status word is shown instead.
- Turn it all off with `configure --no-usage`: the API is never called.

### Animations

`animation` controls movement: `all` (every state animates, the default),
`attention` (only the waiting alert animates) or `off` (still frames).

This repository ships **only a few static Clawd sprites** (what the image at
the top shows), lightly animated by the renderer. Full Clawd animations are not
distributed, because Clawd is Anthropic's copyrighted artwork and Clawdmeter,
where the animation data lives, has no licence (see
[Credits](#credits-and-licensing)). You can generate them locally from your own
copy of Clawdmeter's firmware:

```bash
# splash_animations.h is firmware/src/splash_animations.h in a Clawdmeter checkout
python3 tools/build_animations.py /path/to/splash_animations.h
```

This writes `minitoo_clawdmeter/clawd_animations.json`, which git ignores, and
the renderer uses it automatically when present. Do not commit or redistribute
it. `python3 previews/make_previews.py` regenerates `previews/states.png` and,
if the local file exists, a git-ignored `previews/local/` folder.

## Commands

Run `./minitoo-clawdmeter COMMAND --help` for every flag.

| Command | Purpose |
|---|---|
| `list-devices` | List paired Bluetooth devices and highlight the MiniToo (macOS, via `system_profiler`) |
| `configure` | Save settings to the config file |
| `doctor` | Check config, helper, hooks, token and ping the device (`--no-ping` to skip it) |
| `status` | Sessions, aggregate state, cached usage and last sent screen; no device access (`--json`) |
| `install-hooks` / `uninstall-hooks` | Add or remove the Claude Code hooks |
| `sync` | Send the current state if the screen is out of date (`--force` to send anyway) |
| `watch-usage` | Refresh usage and sync every `--interval` seconds (default `usage_ttl`); `--once` for a single pass |
| `preview STATE` | Render a scene to `.png` or `.gif` without a device |
| `show STATE` | Send a manual scene to the device |
| `test` | Cycle every state on the device, then restore the live one (`--no-restore`, `--delay`) |
| `brightness 0-100` | Set brightness and save it (`--no-save` to only send it) |
| `hook` | Reads a Claude Code hook event on stdin; used by the hooks, not by you |

`STATE` is `working`, `waiting`, `idle`, `sleep` or `error`. Scene flags for
`preview` and `show`: `--working N --waiting N --idle N`, `--attention TEXT`,
`--session-pct`, `--session-reset MIN`, `--week-pct`, `--week-reset MIN`,
`--live-usage`. Examples:

```bash
./minitoo-clawdmeter preview waiting --attention "Permission needed!" -o waiting.png
./minitoo-clawdmeter preview working --working 2 --idle 1 \
    --session-pct 61 --session-reset 45 --week-pct 40 --week-reset 1080 -o working.gif
./minitoo-clawdmeter status
```

## Configuration

Precedence: defaults < config file < `MINITOO_*` environment < command-line
flags. The file is `~/.config/minitoo-clawdmeter/config.json` (sessions, the
usage cache, locks and the log live in the same folder; move it all with
`MINITOO_CONFIG_DIR`).

| Key | Env | Default | Meaning |
|---|---|---|---|
| `transport` | `MINITOO_TRANSPORT` | `macos` | `macos` (native helper) or `rfcomm` (Linux, untested) |
| `mac` | `MINITOO_MAC` | none | Bluetooth MAC of the MiniToo, e.g. `AA-BB-CC-DD-EE-FF` |
| `channel` | `MINITOO_CHANNEL` | `1` | RFCOMM channel (1 on the MiniToo) |
| `brightness` | `MINITOO_BRIGHTNESS` | none | 0-100; when set, sent only when it changes. Untested on hardware |
| `animation` | `MINITOO_ANIMATION` | `all` | `all`, `attention` or `off` |
| `usage` | `MINITOO_USAGE` | `true` | Show 5H/7D meters; `false` never calls the API |
| `usage_ttl` | `MINITOO_USAGE_TTL` | `300` | Seconds a fetched usage value is reused (minimum 60) |
| `stale_hours` | `MINITOO_STALE_HOURS` | `12` | Sessions silent this long are dropped |

## Troubleshooting

- **Start with `./minitoo-clawdmeter doctor`.** It reports a missing MAC,
  helper, hooks, Pillow or token.
- **`native helper ... missing`**: run `tools/build_native.sh`. Rebuild after
  updating if `doctor` says the helper is older than its source.
- **The screen does not update after `install-hooks`**: restart Claude Code
  sessions. Check `./minitoo-clawdmeter status` to see whether sessions are
  being recorded and when the last send happened or failed.
- **Updates never happen and the log mentions Pillow**: the hooks use the Python
  that ran `install-hooks`. Install Pillow for it, or re-run `install-hooks`
  with the right interpreter.
- **Sends fail or time out**: make sure the MiniToo is on and in range, and
  that the Divoom app (or another tool) is not connected: it accepts only one
  client. After a failed send a background process retries after pauses of
  30 s, 2 min and 10 min (only one at a time; it stops as soon as a send
  succeeds). Hook events also retry, but not the same scene within a minute.
  Log: `~/.config/minitoo-clawdmeter/minitoo-clawdmeter.log`.
- **No usage bars**: `doctor` shows whether an OAuth token was found. Without it,
  or offline, the meters are simply empty. Some accounts only report the
  weekly window.
- **Force a refresh**: `./minitoo-clawdmeter sync --force`.

## Limitations

- About 4 s per update; not a real-time display.
- One Bluetooth client at a time; the Divoom app cannot connect during a send.
- Tested only on macOS with a MiniToo on firmware 2.4.0.
- **Not tested**: the Linux `rfcomm` transport (covered only by unit tests with
  a fake socket), the `brightness` command on real hardware, and the MiniToo's
  buttons (`tools/listen_buttons.py` is an experiment for mapping them).
- Usage depends on an undocumented behaviour (rate-limit headers on API
  responses) and on what your account type reports; it can stop working.
- The device protocol is documented in the header of
  `minitoo_clawdmeter/protocol.py`. Some opcodes lock up the MiniToo until it
  is power-cycled by hand; the code refuses to send them.

## Tests

```bash
python3 -m unittest discover -s tests
python3 tests/test_render.py
```

They do not need a device.

## Credits and licensing

The code is MIT licensed (see `LICENSE`). This is an unofficial community
project, unrelated to Anthropic and Divoom; "Claude", "Clawd", "Divoom" and
"MiniToo" belong to their owners.

- **[ismkdc/ditoo-clawdmeter](https://github.com/ismkdc/ditoo-clawdmeter)**
  (MIT): this project is a fork of it, ported from the Ditoo to the MiniToo.
- **[hass-divoom](https://github.com/d03n3rfr1tz3/hass-divoom)** by Dirk
  Sarodnick (MIT): parts of the protocol code derive from it (see `LICENSE`).
- **[Clawdmeter](https://github.com/HermannBjorgvin/Clawdmeter)** by Hermann
  Bjorgvin: the inspiration, and the source of the Clawd art. **Clawdmeter has
  no licence**, and its README states that Clawd is a copyrighted asset of
  Anthropic. For that reason this repository does not distribute Clawd
  animations; the few static sprites included were inherited from the original
  ditoo-clawdmeter project and come from that art. If you are the rights
  holder and want them removed, open an issue. Local animation generation
  (`tools/build_animations.py`) only reads a copy you already have.
- **[alvinunreal/divoom-minitoo-osx](https://github.com/alvinunreal/divoom-minitoo-osx)**
  and **[bugzmanov/divoom-minitoo](https://github.com/bugzmanov/divoom-minitoo)**:
  published reverse engineering of the MiniToo protocol. Only the facts about
  the protocol were used, not their code; the implementation here was written
  and verified independently on real hardware.
