# Changelog

## 1.0.0 - 2026-12-03

First release of the MiniToo port of
[ditoo-clawdmeter](https://github.com/ismkdc/ditoo-clawdmeter).

- **Divoom MiniToo (160x128)**: ported from the Ditoo's 16x16 LED matrix to the
  MiniToo's screen, over its Bluetooth app channel (a native IOBluetooth
  helper on macOS). Opcodes known to lock up the device are refused.
- **Clawdmeter-style scene**: Clawd, session counts and usage meters; a
  full-screen alert when a session needs you. Static sprites are bundled; full
  Clawd animations can be generated locally from your own copy of Clawdmeter's
  firmware and are never distributed.
- **Several sessions at once**: every open Claude Code session is tracked and
  collapsed into one state (waiting > working > idle > sleep); sessions whose
  Claude Code process is gone, or silent for too long, are dropped.
- **Usage meters per model**: the 5-hour and 7-day windows plus one meter per
  model-specific weekly limit, with countdowns; the two that matter most are
  painted, with a shared reset line when they reset together.
- **`setup`**: a two-command install (`pipx install ...`, then
  `minitoo-clawdmeter setup`) that checks the requirements, builds the macOS
  helper into the config folder (also `build-helper`), finds the paired
  MiniToo, saves the config, pings it read-only and installs the Claude Code
  hooks after asking. Safe to re-run.
- **Windows (experimental, untested on hardware)**: `windows` transport over
  Python's Bluetooth sockets, paired devices from the registry, hook commands
  that cmd.exe and Git Bash both run, config in `%APPDATA%`.
- **`listen`**: passive capture of what the MiniToo sends by itself (it sends
  only a read-only query), as a diagnostic and research tool. With it, a
  capture on the real device while every physical button was pressed showed
  no identifiable button event (only the usual keepalive and one isolated
  `Lyric/GetConfig` message), so the buttons cannot be used as input (see
  Limitations in the README).

Also: the helper's Swift source moved into the package
(`minitoo_clawdmeter/minitoo_send.swift`); the local animation file is looked
for in the config folder first; `requirements.txt` is gone (Pillow is declared
in `pyproject.toml`); `tools/listen_buttons.py` is replaced by `listen`.
