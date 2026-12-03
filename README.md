# minitoo-clawdmeter

Claude Code status on a **Divoom MiniToo** (160x128 TFT): Clawd plus the
combined state of every Claude Code session open on your computer, and your
usage meters (5-hour session, 7-day, and per-model weekly limits). When a session
needs you, a big alert takes over the screen.

![All screens as they look with the optional Clawd animations](previews/states-animations.png)

*Unofficial. Not affiliated with or endorsed by Anthropic or Divoom.* A fork of
[ismkdc/ditoo-clawdmeter](https://github.com/ismkdc/ditoo-clawdmeter), ported
from the Divoom Ditoo (16x16 LED matrix) to the MiniToo. See
[Credits and licensing](#credits-and-licensing), including an important note
about Clawd. Changes between versions: [CHANGELOG.md](CHANGELOG.md).

## Install

Pair the MiniToo with your computer first (macOS: System Settings >
Bluetooth). Then:

```bash
pipx install git+https://github.com/cortinadev/minitoo-clawdmeter
minitoo-clawdmeter setup
```

`setup` goes through every step in order and, if one fails, says exactly what
to do:

1. checks Python, Pillow and, on macOS, the Swift compiler;
2. compiles the Bluetooth helper if it is missing or out of date (macOS only:
   Linux and Windows have nothing to build);
3. finds the paired MiniToo (if several are paired, it asks which one);
4. saves the config;
5. pings the device, read-only (macOS may ask to allow Bluetooth for your
   terminal: allow it);
6. shows the hooks it would add to `~/.claude/settings.json` and adds them only
   if you say yes (other settings are kept and a backup is made first).

Then restart running Claude Code sessions (or open `/hooks`).

Run `setup` again whenever you like, e.g. after updating: it only changes what
is not right yet. Without a terminal, choose up front:
`minitoo-clawdmeter setup --mac AA-BB-CC-DD-EE-FF --yes` (`--no-hooks` leaves
Claude Code's settings alone, `--no-ping` skips the device).

No pipx? See [Running from a clone](#running-from-a-clone). On Windows
(experimental) see [Windows](#windows-experimental-untested-on-hardware).

## Requirements

- A Divoom MiniToo, paired with your computer (it can also be in use as a
  speaker).
- **macOS** with the Xcode Command Line Tools (`xcode-select --install`), used
  once by `setup` to compile the Bluetooth helper. This is the only tested
  transport.
- Python 3.9+ and [Pillow](https://pypi.org/project/Pillow/) (a pipx install
  brings Pillow along).
- [Claude Code](https://claude.com/claude-code), logged in.
- Linux has an `rfcomm` transport (BlueZ socket) that was written but never
  tried on real hardware; see [Limitations](#limitations). Windows support is
  experimental and untested on hardware; see
  [Windows](#windows-experimental-untested-on-hardware).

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
- Usage numbers come from your account's usage endpoint, which costs no tokens
  (see [Usage](#usage-meters)).

## How it works

```
Claude Code hooks -> minitoo-clawdmeter hook   fast: records this session's state
                          |  (only if the screen should change)
                          v
                  minitoo-clawdmeter sync      detached; lock + signature of the
                          |                    last thing sent; sends only on change
                          v
        render.py (Pillow) -> protocol.py -> transport: minitoo_send (Swift helper, macOS)
                                             or an RFCOMM socket (Linux, Windows)
```

The hook never touches Bluetooth or the network, so it does not slow Claude
Code down. Sync runs separately, takes a device lock, and skips the send when
the scene is identical to what the screen already shows.

There is **no resident process**: each hook event starts a short-lived process
that exits when it is done. Because nothing runs in the background, usage is
refreshed only when an event makes a sync happen; `watch-usage` is an optional
loop that refreshes it (and syncs) on a timer, for when usage changes without
any Claude Code event.

## Installation details

### Running from a clone

```bash
git clone https://github.com/cortinadev/minitoo-clawdmeter.git && cd minitoo-clawdmeter
python3 -m pip install Pillow     # for the python3 that will run it (setup explains the options)
./minitoo-clawdmeter setup
```

Wherever this README writes `minitoo-clawdmeter`, write `./minitoo-clawdmeter`
in a clone (`python minitoo-clawdmeter` on Windows), or run `pip install .` in
it to get the command. The only dependency, Pillow, is declared in
`pyproject.toml`; there is no `requirements.txt` any more.

### Where things go

- **Config folder**: `~/.config/minitoo-clawdmeter/`
  (`%APPDATA%\minitoo-clawdmeter\` on Windows) holds the config, sessions,
  caches, the log, the compiled helper (`bin/minitoo_send`, macOS) and the
  optional local animation file; `MINITOO_CONFIG_DIR` moves all of it. The
  helper's Swift source ships inside the package, so an installed copy can
  compile it.
- **Hooks** run an absolute command that does not depend on `PATH`. Installed
  with pipx (or pip, or uv): the Python of that environment and the
  `minitoo-clawdmeter` command installed with it
  (`<env>/bin/python <env>/bin/minitoo-clawdmeter hook`, where `<env>` is
  `.../pipx/venvs/minitoo-clawdmeter` with pipx), which `pipx upgrade` and
  `pipx reinstall` keep in place. From a clone: the Python that ran
  `setup` plus the clone's launcher
  (`<python> <clone>/minitoo-clawdmeter hook`), so keep the folder where it is.
  On Windows the same two forms, quoted for cmd.exe and Git Bash. Neither form
  imports anything from the folder Claude Code runs the hook in (the open
  project), unlike `python -m minitoo_clawdmeter`. `setup` refuses to point
  the hooks at a temporary environment (`pipx run`, `uvx`).

### Update and uninstall

```bash
pipx upgrade minitoo-clawdmeter && minitoo-clawdmeter setup   # setup rebuilds the helper if needed
```

From a clone: `git pull && ./minitoo-clawdmeter setup`. To remove everything:
`minitoo-clawdmeter uninstall-hooks`, `pipx uninstall minitoo-clawdmeter`, and
delete the config folder.

### Manual installation

What `setup` does, one command at a time:

1. Install Pillow for the Python that will run the hooks:
   `python3 -m pip install Pillow` (or `pip install .` from a clone, which
   also creates the `minitoo-clawdmeter` command).
2. Build the Bluetooth helper (macOS, needs `xcode-select --install`):
   ```bash
   minitoo-clawdmeter build-helper      # or tools/build_native.sh in a clone
   ```
   It goes to `~/.config/minitoo-clawdmeter/bin/minitoo_send`, with a stamp
   of the source it was built from, so `doctor` notices when an update changes
   that source. Clones set up before `setup` existed built it into
   `minitoo_clawdmeter/bin/`; that copy keeps working until a new one is built.
3. Find the MiniToo's MAC address:
   ```bash
   minitoo-clawdmeter list-devices
   ```
   The MiniToo is flagged and the matching command is printed.
4. Save it:
   ```bash
   minitoo-clawdmeter configure --mac AA-BB-CC-DD-EE-FF
   ```
   (`AA:BB:CC:DD:EE:FF` and `AABBCCDDEEFF` are accepted too.)
5. Check everything (config, helper, hooks, OAuth token, and a read-only ping
   to the device): `minitoo-clawdmeter doctor` (`--no-ping` skips the device).
   Optionally cycle through every screen on the device: `minitoo-clawdmeter test`.
6. Hook it into Claude Code:
   ```bash
   minitoo-clawdmeter install-hooks
   ```
   This adds one command to each of `SessionStart`, `UserPromptSubmit`,
   `PostToolUse`, `Notification`, `Stop` and `SessionEnd` in
   `~/.claude/settings.json`. Other hooks and settings are kept, a timestamped
   backup is written first, and running it again changes nothing. Remove them
   with `uninstall-hooks`. Use `--settings PATH` (or `MINITOO_CLAUDE_SETTINGS`)
   to edit another settings file. Restart running Claude Code sessions (or
   open `/hooks`) so they pick up the change.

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

![Working: Clawd typing, 7D and FABLE meters sharing one reset line](previews/working-7d-fable.gif)
![Waiting: amber banner with the message, Clawd below, session counts](previews/waiting-attention.gif)
![Sleep: Clawd asleep with 7D and FABLE meters](previews/sleep.gif)
![Idle with two meters that reset at different times (5H and 7D), each with its own countdown](previews/idle-5h-7d.gif)

*Enlarged 3x, with example values and the optional Clawd animations (see [Animations](#animations)). Working and sleep show 7D plus a per-model
meter (FABLE) resetting together, hence the single `RESETS IN ...` line; the
last one shows 5H and 7D with a countdown each. The waiting screen has no
meters.*

An `error` screen (red Clawd with "!") exists for previews and `test`, but the
hooks never produce it.

### Usage meters

The usage is a list of meters, each with a label, a percentage and a reset time:

- **5H**: the 5-hour session window, when your account has one.
- **7D**: the weekly limit for all models.
- **One per model-specific weekly limit** your account reports, labelled with
  the model name in capitals (e.g. `FABLE`). Names are reduced to what the
  screen font can draw (accents stripped; emoji, CJK and control characters
  dropped); a name with nothing drawable is skipped. Limits whose labels would
  read the same (`Fable` / `Fáble`) are one meter, the fuller one; a limit
  named like `5H` or `7D` never replaces those windows. At most 8 meters are
  kept per refresh. Labels too long for their slot are cut on screen, by whole
  words.

The screen paints **at most two**: in the order 5H, 7D, then the rest; if there
are more than two, the two with the highest percentage. Each shows its
percentage, a bar coloured by level (green below 50%, amber below 75%, orange
below 90%, red above), and the time until reset (e.g. `45m`, `2h15`, `3d6h`).
Reset times are rounded up, so the screen never promises a reset sooner than
the real one. A reset more than 31 days away is treated as unknown (no
countdown). Only the painted meters' countdowns count as a change worth
re-sending the screen for.

- **Reset line.** If the two painted meters reset at the same time (at most
  5 minutes apart, judged on the exact reset times), the screen shows a single
  `RESETS IN ...` line under both; otherwise each meter shows its own reset. A
  single meter takes the full width.
- **Source.** The numbers come from the account usage endpoint
  (`/api/oauth/usage`), authenticated with your Claude Code login (read from
  `~/.claude/.credentials.json` or the macOS Keychain; the token is only held in
  memory, and a malformed one is treated as missing). It costs no tokens.
  Redirects are never followed, so the token is only sent to
  `api.anthropic.com`. It is **not officially documented**, so it is parsed
  defensively and may change.
- **Fallback.** Only if the endpoint answers badly (HTTP error or redirect,
  invalid JSON, no usage data), one minimal request (`max_tokens=1`, Haiku) is made to
  `/v1/messages` and the rate-limit headers of the response are read. That is a
  real completion, so it has a **small cost**; it only gives 5H and 7D. With no
  token, or if the host is unreachable, there is no fallback.
- Results are cached (`usage_ttl`, default 5 min, minimum 1 min). Failed
  attempts also respect the cache window. Data older than 2 hours is not shown.
  A meter whose reset time has already passed is dropped until the next refresh.
- **Some accounts have no 5-hour window.** Then 5H is simply absent (e.g. 7D and
  a model meter are shown instead).
- With no usage data at all, Clawd moves down and a status word is shown instead.
- `watch-usage` (optional) refreshes the usage and syncs on a timer; without it
  the meters update whenever a hook event triggers a sync.
- Which meters were found and from which source is listed by `status`, `doctor`
  and `watch-usage`.
- Turn it all off with `configure --no-usage`: the API is never called.

### Animations

`animation` controls movement: `all` (every state animates, the default),
`attention` (only the waiting alert animates) or `off` (still frames).

This repository ships **only a few static Clawd sprites** (what the image at
the top shows), lightly animated by the renderer. Full Clawd animations are not
distributed, because Clawd is Anthropic's copyrighted artwork and Clawdmeter,
where the animation data lives, has no licence (see
[Credits](#credits-and-licensing)). You can generate them locally from your own
copy of Clawdmeter's firmware, with the tool in this repository's `tools/`
folder (it is not part of the installed package; a clone or a download of the
repository is enough, it needs only Python):

```bash
# splash_animations.h is firmware/src/splash_animations.h in a Clawdmeter checkout
python3 tools/build_animations.py /path/to/splash_animations.h
```

This writes `clawd_animations.json` to the config folder
(`~/.config/minitoo-clawdmeter/`, `%APPDATA%\minitoo-clawdmeter\` on Windows,
or `$MINITOO_CONFIG_DIR`), where both a pipx install and a clone find it; the
renderer uses it automatically when present. A file that older versions of
the tool wrote inside a clone, `minitoo_clawdmeter/clawd_animations.json`
(git-ignored), is still used when the config folder has none (`--package`
writes there again, `-o` anywhere). Do not commit or redistribute it.
`python3 previews/make_previews.py` regenerates `previews/states.png` and, if a
local file exists, a git-ignored `previews/local/` folder.

The screenshots at the top of this README show the screen with those optional
animations, as it looks once you have generated them. A fresh install, without
the animation file, draws the bundled static sprites instead:

![All screens with the bundled static sprites](previews/states.png)

The single-scene screenshots were made with `preview`, for example:

```bash
minitoo-clawdmeter preview working \
    --working 2 --idle 1 --meter 7D:44:3240 --meter FABLE:52:3240 --scale 3 \
    -o previews/working-7d-fable.gif
```

(`MINITOO_CLAWDMETER_ANIMATIONS` points to another animation file; `off`
disables it, whatever is in the config folder.)

## Commands

Run `minitoo-clawdmeter COMMAND --help` for every flag (`./minitoo-clawdmeter`
from a clone).

| Command | Purpose |
|---|---|
| `setup` | Guided install, safe to re-run: requirements, helper, device, config, ping, hooks (after asking). `--mac`, `--yes` / `--no-hooks`, `--no-ping`, `--rebuild`, `--settings` |
| `build-helper` | Build the macOS Bluetooth helper if it is missing or out of date (`--force` to rebuild) |
| `list-devices` | List paired Bluetooth devices and highlight the MiniToo (macOS via `system_profiler`, Linux via `bluetoothctl`, Windows from the registry) |
| `configure` | Save settings to the config file |
| `doctor` | Check config, transport, helper, hooks, token, usage meters and ping the device (`--no-ping` to skip it) |
| `status` | Sessions, aggregate state, cached usage meters (and their source) and last sent screen; no device access (`--json`) |
| `install-hooks` / `uninstall-hooks` | Add or remove the Claude Code hooks |
| `sync` | Send the current state if the screen is out of date (`--force` to send anyway) |
| `watch-usage` | Refresh usage and sync every `--interval` seconds (default `usage_ttl`); prints the meters each pass; `--once` for a single pass |
| `preview STATE` | Render a scene to `.png` or `.gif` without a device |
| `show STATE` | Send a manual scene to the device |
| `test` | Cycle every state on the device, then restore the live one (`--no-restore`, `--delay`) |
| `brightness 0-100` | Set brightness and save it (`--no-save` to only send it) |
| `listen` | Log what the MiniToo sends by itself (diagnostics and protocol research); sends only the read-only volume query (`--seconds`, `--all`, `-o FILE`). See [The MiniToo's buttons](#the-minitoos-buttons-and-listen) |
| `hook` | Reads a Claude Code hook event on stdin; used by the hooks, not by you |

`STATE` is `working`, `waiting`, `idle`, `sleep` or `error`. Scene flags for
`preview` and `show`: `--working N --waiting N --idle N`, `--attention TEXT`,
`--session-pct`, `--session-reset MIN`, `--week-pct`, `--week-reset MIN`,
`--meter LABEL:PCT[:MIN]`, `--live-usage`. `--meter` is repeatable and takes any
meter, e.g. a per-model one (`--meter FABLE:52:3000`); `--session-*` and
`--week-*` are shortcuts for the `5H` and `7D` meters. `MIN` (in `--meter`,
`--session-reset` and `--week-reset`) is a whole number from 0 to 44640 (31
days); a `LABEL` with nothing the screen can draw is rejected. Flags replace
the matching meter of `--live-usage`. Examples:

```bash
minitoo-clawdmeter preview waiting --attention "Permission needed!" -o waiting.png
minitoo-clawdmeter preview working --working 2 --idle 1 \
    --session-pct 61 --session-reset 45 --week-pct 40 --week-reset 1080 -o working.gif
minitoo-clawdmeter preview idle --week-pct 44 --week-reset 3000 \
    --meter FABLE:52:3000 -o idle.png
minitoo-clawdmeter status
```

## The MiniToo's buttons and `listen`

**The physical buttons cannot be used as input.** This was checked on a real
MiniToo with a capture running while someone pressed the joystick in its four
directions, its centre (short and long press), volume up and down, and
play/pause. The individual presses produced no identifiable event: apart from
the usual keepalive every ~2 s (which did not change), the only other frame was
a single, isolated `Lyric/GetConfig` JSON message (opcode 0x01) about two
minutes after the presses, not attributable to any button. No volume
notification either. No query is known that reports which view is active.

So the buttons can take the MiniToo off the scene this project sent (to
another mode or view) and nothing here can notice. When that happens,
`minitoo-clawdmeter sync --force`, or the next state change, brings the scene
back.

`listen` remains as a diagnostic and research tool (for another firmware, or
traffic nobody has looked for yet):

```bash
minitoo-clawdmeter listen --seconds 300 -o capture.jsonl
```

It opens the app channel, sends nothing but the read-only volume query (0x09)
once per connection, and prints every frame the device sends with its time,
opcode and meaning. Repeated keepalives are hidden on screen (`--all` shows
them); anything new or unexpected is marked `*`. It reconnects if the link
drops. `-o FILE` saves everything, keepalives included (`.jsonl` / `.json`:
JSON lines; otherwise text), with the configured MAC masked. While it listens
(60 s by default, at most 1800) it holds the device lock, so screen updates
wait; a sync that waits more than 7 minutes gives up, and the next hook event
syncs again. On macOS, seeing bytes outside valid frames and link drops needs a
helper built from this version (`minitoo-clawdmeter build-helper`; `listen`
warns when it is out of date).

## Configuration

Precedence: defaults < config file < `MINITOO_*` environment < command-line
flags. The file is `~/.config/minitoo-clawdmeter/config.json`
(`%APPDATA%\minitoo-clawdmeter\config.json` on Windows; sessions, the usage
cache, locks and the log live in the same folder; move it all with
`MINITOO_CONFIG_DIR`).

| Key | Env | Default | Meaning |
|---|---|---|---|
| `transport` | `MINITOO_TRANSPORT` | `macos` (`windows` on Windows) | `macos` (native helper), `rfcomm` (Linux, untested) or `windows` (experimental, untested); `setup` picks the one for your system |
| `mac` | `MINITOO_MAC` | none | Bluetooth MAC of the MiniToo, e.g. `AA-BB-CC-DD-EE-FF` |
| `channel` | `MINITOO_CHANNEL` | `1` | RFCOMM channel (1 on the MiniToo) |
| `brightness` | `MINITOO_BRIGHTNESS` | none | 0-100; when set, sent only when it changes. Untested on hardware |
| `animation` | `MINITOO_ANIMATION` | `all` | `all`, `attention` or `off` |
| `usage` | `MINITOO_USAGE` | `true` | Show the usage meters (5H, 7D, per model); `false` never calls the API |
| `usage_ttl` | `MINITOO_USAGE_TTL` | `300` | Seconds a fetched usage value is reused (minimum 60) |
| `stale_hours` | `MINITOO_STALE_HOURS` | `12` | Sessions silent this long are dropped |

## Windows (experimental, untested on hardware)

> **Not tested on a real MiniToo.** The Windows code paths are covered only by
> unit tests that simulate Windows on macOS. Expect rough edges, and please
> report what happens (see below).

What changes on Windows:

- **No Swift helper and no Xcode**: `setup` skips that step. The `windows`
  transport (the default on Windows) opens RFCOMM channel 1 with Python's own
  Bluetooth sockets (`socket.AF_BLUETOOTH`), which the python.org builds of
  CPython 3.9+ include; `setup` and `doctor` say so when the running Python lacks
  them. It keeps the same retries and pauses as the other transports. Prefer
  the python.org installer: the Microsoft Store Python keeps `%APPDATA%` in a
  private copy and has not been considered at all.
- **Paired devices come from the registry** (`setup`, `list-devices`). If the
  MiniToo is not found there, Device Manager > Bluetooth > the MiniToo >
  Properties > Details > "Bluetooth device address" shows it; pass it with
  `--mac` (`AABBCCDDEEFF`, `AA:BB:CC:DD:EE:FF` and `AA-BB-CC-DD-EE-FF` are all
  accepted).
- Config, sessions, usage cache, locks, log and the optional animation file
  live in `%APPDATA%\minitoo-clawdmeter`. The usage token is read from
  `%USERPROFILE%\.claude\.credentials.json`.

Install: pair the MiniToo in Settings > Bluetooth & devices, then run the same
two commands as in [Install](#install) (`pipx install ...`, then
`minitoo-clawdmeter setup`). From a checkout, in PowerShell or cmd (`py` works
instead of `python`; the launcher has no extension, so it always runs through
Python):

```
python -m pip install Pillow
python minitoo-clawdmeter setup
```

The hook command `setup` (or `install-hooks`) writes looks like
`"C:/Users/NAME/AppData/Local/Programs/Python/Python312/python.exe" "C:/path/to/minitoo-clawdmeter" hook`
from a checkout, or
`"C:/.../python.exe" "C:/.../Scripts/minitoo-clawdmeter.exe" hook` when
installed with pipx or pip: quoted, with forward slashes, so both cmd.exe and
Git Bash can run it. Paths that contain `"`, `%`, `$` or a backquote are
refused; move Python or the checkout to another folder.

**Reporting problems.** Open a GitHub issue with:

- the Windows version and `python -VV`;
- the output of `minitoo-clawdmeter doctor` and `minitoo-clawdmeter status`
  (`python minitoo-clawdmeter ...` from a checkout);
- the last lines of `%APPDATA%\minitoo-clawdmeter\minitoo-clawdmeter.log`;
- if you can, the output of `python -m unittest discover -s tests` in a checkout.

Replace your MAC address (e.g. with `AA-BB-CC-DD-EE-FF`) and your user name
before posting.

## Troubleshooting

- **Start with `minitoo-clawdmeter doctor`.** It reports a missing MAC,
  helper, hooks, Pillow or token, a transport that cannot work on this system,
  and says which command fixes each one (usually `setup`, which you can always
  re-run).
- **`native helper ... missing`** or **out of date**: run
  `minitoo-clawdmeter setup` (or just `build-helper`).
- **`hook command: the hooks do not run this copy`** (`doctor`): the hooks
  point to another installation, e.g. an old clone after switching to pipx,
  or were written by an earlier version in another form.
  Run `setup` from the copy you want to keep.
- **The screen does not update after installing the hooks**: restart Claude
  Code sessions. Check `minitoo-clawdmeter status` to see whether sessions
  are being recorded and when the last send happened or failed.
- **Updates never happen and the log mentions Pillow**: the hooks use the Python
  that ran `setup` (or `install-hooks`). Install Pillow for it, or re-run
  `setup` with the right interpreter.
- **A pipx install stopped working after a Homebrew Python upgrade**: run
  `pipx reinstall-all`; the hooks keep working afterwards, as the
  environment's path does not change.
- **Sends fail or time out**: make sure the MiniToo is on and in range, and
  that the Divoom app (or another tool) is not connected: it accepts only one
  client. After a failed send a background process retries after pauses of
  30 s, 2 min and 10 min (only one at a time; it stops as soon as a send
  succeeds). Hook events also retry, but not the same scene within a minute.
  Log: `minitoo-clawdmeter.log` in the config folder.
- **No usage bars**: `doctor` shows whether an OAuth token was found. Without it,
  or offline, the meters are simply empty. `status` shows the last error and
  which source the cached meters came from. Some accounts have no 5-hour window.
- **Force a refresh**: `minitoo-clawdmeter sync --force`.
- **A button on the MiniToo took it off the Claude Code scene** (another mode
  or view): nothing here notices it (see
  [The MiniToo's buttons](#the-minitoos-buttons-and-listen)).
  `minitoo-clawdmeter sync --force`, or simply the next state change, brings
  the scene back.

## Limitations

- About 4 s per update; not a real-time display.
- One Bluetooth client at a time; the Divoom app cannot connect during a send.
- Tested only on macOS with a MiniToo on firmware 2.4.0.
- **The MiniToo's physical buttons cannot be used as input**: individual
  presses produce no identifiable event over Bluetooth (a capture while every
  button was pressed showed the usual keepalive and one isolated
  `Lyric/GetConfig` message not attributable to any button), and no query for
  the active view is known.
  A button can take it off the scene unnoticed; `minitoo-clawdmeter sync
  --force`, or the next state change, brings the scene back. `listen` stays as
  a diagnostic and research tool (see
  [The MiniToo's buttons](#the-minitoos-buttons-and-listen)).
- **Not tested**: the Linux `rfcomm` transport (covered only by unit tests with
  a fake socket), everything on Windows (covered only by unit tests that
  simulate it), and the `brightness` command on real hardware.
- Usage depends on an undocumented endpoint (`/api/oauth/usage`), with rate-limit
  headers as a fallback, and on what your account type reports; it can stop
  working. At most two meters fit on screen.
- The device protocol is documented in the header of
  `minitoo_clawdmeter/protocol.py`. Some opcodes lock up the MiniToo until it
  is power-cycled by hand; the code refuses to send them.

## Tests

From a clone:

```bash
python3 -m unittest discover -s tests
python3 tests/test_render.py
```

They do not need a device, the network, a compiler or your real Claude Code
settings.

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
