"""Command-line interface for minitoo-clawdmeter.

`hook` is dispatched before argparse is even imported: it runs on every
Claude Code tool call and must stay as cheap as possible. Everything heavy
(Pillow via render, the device layer, urllib via usage) is imported lazily
inside the commands that need it.
"""

from __future__ import annotations

import json
import math
import os
import sys
import time

STATES = ("working", "waiting", "idle", "sleep", "error")  # == render.STATES
ANIMATIONS = ("all", "attention", "off")
# `listen` holds the device lock: a sync waiting behind it gives up after
# sync.LOCK_WAIT_MAX_S (7 min), and the next hook event syncs again.
LISTEN_MAX_S = 1800


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _fail(message: str, code: int = 1):
    print("error: %s" % message, file=sys.stderr)
    sys.exit(code)


def _overrides(args) -> dict:
    """CLI flags that override config (None = flag not given)."""
    keys = ("transport", "mac", "channel", "brightness", "animation", "usage", "usage_ttl", "stale_hours")
    return {k: getattr(args, k) for k in keys if getattr(args, k, None) is not None}


def _load_cfg(args) -> dict:
    from . import config
    return config.load(_overrides(args))


def _device_error_types() -> tuple:
    from .sync import transport_errors
    return transport_errors()


def _missing_pillow(exc) -> bool:
    return isinstance(exc, ImportError) and (getattr(exc, "name", None) or "").split(".")[0] == "PIL"


def _pillow_message() -> str:
    return ("Pillow is not installed for %s. Install it with: %s -m pip install Pillow "
            "(or run: minitoo-clawdmeter setup, which explains the options)" % (sys.executable, sys.executable))


def _run_device(action, what: str):
    """Run a device action; turn failures into one clear line, no traceback."""
    errors = _device_error_types()
    try:
        return action()
    except KeyboardInterrupt:
        raise
    except errors as exc:  # type: ignore[misc]
        _fail("%s failed: %s" % (what, exc))
    except ImportError as exc:
        if _missing_pillow(exc):
            _fail("%s: %s" % (what, _pillow_message()))
        _fail("%s: device layer unavailable (%s)" % (what, exc))
    except Exception as exc:  # noqa: BLE001
        _fail("%s failed: %s: %s" % (what, exc.__class__.__name__, exc))


def _lock_notice():
    print("waiting for the device (a sync is in progress)...", file=sys.stderr)


def _require_mac(cfg):
    if not cfg.get("mac"):
        _fail("no device configured. Run: minitoo-clawdmeter setup "
              "(or: minitoo-clawdmeter configure --mac AA-BB-CC-DD-EE-FF)")


def _fmt_minutes(minutes) -> str:
    if minutes is None:
        return "?"
    minutes = max(0, math.ceil(minutes))  # rounded up, like the screen
    if minutes < 60:
        return "%dm" % minutes
    if minutes < 24 * 60:
        h, m = divmod(minutes, 60)
        return "%dh%02d" % (h, m) if m else "%dh" % h
    d, rest = divmod(minutes, 24 * 60)
    h = rest // 60
    return "%dd%dh" % (d, h) if h else "%dd" % d


def _fmt_usage(meters) -> str:
    """Scene meters -> "7D: 44% (resets in 2d6h), FABLE: 52% (...)"."""
    if not meters:
        return "unavailable"
    parts = []
    for meter in meters:
        pct = meter.get("pct")
        reset = meter.get("reset_min")
        parts.append("%s: %s%s" % (meter.get("label") or "?", "?" if pct is None else "%.0f%%" % pct,
                                   "" if reset is None else " (resets in %s)" % _fmt_minutes(reset)))
    return ", ".join(parts)


def _fmt_usage_cache(cache, now) -> str:
    """One line about the usage cache (status / doctor)."""
    from . import usage
    if not cache:
        return "empty (filled by the next sync)"
    meters = usage.cached_summary(cache, now, max_age=None)
    fetched = cache.get("fetched_at")
    age = ("fetched %s ago via %s" % (_fmt_age(now - fetched), cache.get("source") or "?")
           if isinstance(fetched, (int, float)) and fetched else "never fetched")
    err = "  last error: %s" % cache["error"] if cache.get("error") else ""
    return "%s (%s)%s" % (_fmt_usage(meters), age, err)


def _fmt_age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "%ds" % seconds
    if seconds < 3600:
        return "%dm" % (seconds // 60)
    return "%dh%02dm" % (seconds // 3600, (seconds % 3600) // 60)


# --------------------------------------------------------------------------
# scenes from CLI options (preview / show)
# --------------------------------------------------------------------------
def _scene_from_args(args, cfg) -> dict:
    from . import sync

    counts = {"working": 0, "waiting": 0, "idle": 0}
    if args.state in counts:
        counts[args.state] = 1
    for key in counts:
        value = getattr(args, key + "_count", None)
        if value is not None:
            counts[key] = max(0, value)

    attention = args.attention
    if attention is None and args.state == "waiting":
        attention = "Permission needed!"

    from . import usage
    meters = [dict(m) for m in (usage.get_usage(cfg) or [])] if args.live_usage else []
    manual = [{"label": usage.SESSION_LABEL, "pct": args.session_pct, "reset_min": args.session_reset},
              {"label": usage.WEEK_LABEL, "pct": args.week_pct, "reset_min": args.week_reset}]
    for given in manual + list(args.meter or []):
        # A flag replaces what it gives of the meter with the same label (from
        # --live-usage); a new meter needs a percentage.
        same = next((m for m in meters if m["label"] == given["label"]), None)
        if same is not None:
            same.update({k: v for k, v in given.items() if v is not None})
        elif given["pct"] is not None:
            meters.append(dict(given))

    return {
        "state": args.state,
        "counts": counts,
        "attention": attention if args.state == "waiting" else None,
        "usage": sync.quantize_usage(meters),
        "animation": cfg["animation"],
    }


def _brightness_to_apply(cfg, force: bool = False):
    from . import sync
    want = cfg.get("brightness")
    if want is None:
        return None
    if force or sync.read_sync_state().get("brightness") != want:
        return want
    return None


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------
def cmd_configure(args):
    from . import config
    values = _overrides(args)
    if values.get("mac"):
        try:
            values["mac"] = config.normalize_mac(values["mac"])
        except ValueError as exc:
            _fail(str(exc))
    cfg = config.save(**values)
    print("Saved config to %s:" % config.config_path())
    print(json.dumps(cfg, indent=2))


def _bluetooth_devices():
    """[(name, address, connected)] of the paired devices (platforms.py: per OS;
    `connected` is None where the OS does not say)."""
    from . import platforms
    platform = platforms.current()
    try:
        return platform.discover()
    except platforms.DiscoveryError as exc:
        _fail("%s. %s" % (exc, platform.address_hint or "Pass the address to setup or configure with --mac."))


def parse_bluetooth(data) -> list:
    """system_profiler JSON -> devices (kept here for callers of the old name)."""
    from .platforms import parse_system_profiler
    return parse_system_profiler(data)


def cmd_list_devices(args):
    from . import platforms
    devices = _bluetooth_devices()
    if not devices:
        print("No paired Bluetooth devices found.")
        hint = platforms.current().address_hint
        if hint:
            print(hint)
        return
    devices.sort(key=lambda d: (0 if platforms.is_minitoo(d[0]) else 1, not d[2], d[0].lower()))
    print("Paired Bluetooth devices:")
    match = None
    for name, mac, connected in devices:
        is_minitoo = platforms.is_minitoo(name)
        if is_minitoo and match is None:
            match = mac
        marker = "  <-- MiniToo" if is_minitoo else ""
        print("  %-32s %s  %s%s" % (name, mac, "connected" if connected else "         ", marker))
    if match:
        print("\nSet it up with:  minitoo-clawdmeter setup --mac %s" % match)
        print("(or only save it: minitoo-clawdmeter configure --mac %s)" % match)


def cmd_preview(args):
    try:
        from . import render
    except ImportError as exc:
        if _missing_pillow(exc):
            _fail(_pillow_message())
        raise
    cfg = _load_cfg(args)
    scene = _scene_from_args(args, cfg)
    out = args.output or "preview-%s.png" % args.state
    try:
        render.save_preview(scene, out, scale=args.scale)
    except Exception as exc:  # noqa: BLE001
        _fail("could not render preview: %s: %s" % (exc.__class__.__name__, exc))
    size = ""
    try:
        size = " (payload %d bytes)" % render.payload_size(scene)
    except Exception:  # noqa: BLE001 -- informative only
        pass
    print("Wrote %s%s" % (out, size))
    print("scene: %s" % json.dumps(scene, sort_keys=True))


def cmd_show(args):
    from . import sync
    cfg = _load_cfg(args)
    _require_mac(cfg)
    scene = _scene_from_args(args, cfg)

    def action():
        with sync.device_lock(on_wait=_lock_notice):
            result = sync.send_scene(scene, cfg, brightness=_brightness_to_apply(cfg))
            # Remember what is on screen so the next sync repaints the real state.
            sync.record_sent(scene, brightness=result["brightness_applied"], stats=result["stats"])
            return result

    result = _run_device(action, "show")
    stats = result.get("stats") or {}
    print("Showed %s (%s bytes in %.1fs)" % (args.state, stats.get("payload_bytes", "?"),
                                              float(stats.get("elapsed_s") or 0)))
    print("The next Claude Code event (or `minitoo-clawdmeter sync --force`) restores the live state.")


def cmd_brightness(args):
    from . import config, sync
    cfg = _load_cfg(args)
    _require_mac(cfg)
    value = max(0, min(100, args.value))

    def action():
        with sync.device_lock(on_wait=_lock_notice):
            with sync.open_device(cfg) as dev:
                dev.set_brightness(value)
            sync.record_sent(None, brightness=value)

    _run_device(action, "brightness")
    if args.no_save:
        print("Set brightness: %d (not saved; the next sync re-applies the configured value)" % value)
    else:
        config.save(brightness=value)
        print("Set brightness: %d (saved to config)" % value)


TEST_SCENES = [
    {"state": "working", "counts": {"working": 2, "waiting": 0, "idle": 1}, "attention": None,
     "usage": [{"label": "7D", "pct": 12, "reset_min": 4680}, {"label": "FABLE", "pct": 34, "reset_min": 4680}]},
    {"state": "waiting", "counts": {"working": 1, "waiting": 1, "idle": 0}, "attention": "Permission needed!",
     "usage": [{"label": "7D", "pct": 40, "reset_min": 1080}, {"label": "FABLE", "pct": 61, "reset_min": 1080}]},
    # three meters: the screen keeps the two fullest (5H and 7D here)
    {"state": "idle", "counts": {"working": 0, "waiting": 0, "idle": 2}, "attention": None,
     "usage": [{"label": "5H", "pct": 88, "reset_min": 20}, {"label": "7D", "pct": 71, "reset_min": 600},
               {"label": "FABLE", "pct": 64, "reset_min": 600}]},
    {"state": "sleep", "counts": {"working": 0, "waiting": 0, "idle": 0}, "attention": None, "usage": None},
    {"state": "error", "counts": {"working": 0, "waiting": 0, "idle": 0}, "attention": None,
     "usage": [{"label": "FABLE", "pct": 100, "reset_min": 900}]},
]


def cmd_test(args):
    from . import sync
    cfg = _load_cfg(args)
    _require_mac(cfg)

    def action():
        with sync.device_lock(on_wait=_lock_notice):
            for i, base in enumerate(TEST_SCENES):
                # Through quantize_usage like a live scene: it decides what is painted.
                scene = dict(base, usage=sync.quantize_usage(base["usage"]), animation=cfg["animation"])
                print("  %s ..." % scene["state"], end="", flush=True)
                try:
                    result = sync.send_scene(scene, cfg, brightness=_brightness_to_apply(cfg) if i == 0 else None)
                except BaseException:
                    print(" failed", flush=True)  # end the progress line before the error
                    raise
                sync.record_sent(scene, brightness=result["brightness_applied"], stats=result["stats"])
                stats = result["stats"] or {}
                print(" ok (%.1fs)" % float(stats.get("elapsed_s") or 0))
                if i + 1 < len(TEST_SCENES):
                    time.sleep(args.delay)

    _run_device(action, "test")
    if args.no_restore:
        print("Test complete.")
        return
    print("Test complete; restoring the live state...")
    result = sync.run_sync(force=True, cfg=cfg)
    if result["action"] == "failed":
        _fail("restore failed: %s" % result.get("error"))


def cmd_hook(args=None):
    from .sync import run_hook
    sys.exit(run_hook())


def cmd_sync(args):
    from . import sync
    if args.retry:
        # Started detached after a failed send; reloads the config on every attempt
        # unless flags were given.
        result = sync.run_retrier(cfg=_load_cfg(args) if _overrides(args) else None, use_alarm=True)
        print("retry: %s" % result["action"])
        return
    cfg = _load_cfg(args)
    result = sync.run_sync(force=args.force, cfg=cfg, use_alarm=True, schedule_retry=True)
    action = result["action"]
    if action == "queued-elsewhere":
        print("Another sync is already queued; it will pick up the latest state.")
    elif action == "unchanged":
        print("Screen already up to date (%s)." % result["scene"]["state"])
    elif action == "brightness":
        print("Applied brightness %s." % result["brightness"])
    elif action == "sent":
        scene = result["scene"]
        stats = result.get("stats") or {}
        rounds = result.get("rounds") or 1
        print("Sent %s %s, usage %s (%s bytes in %.1fs%s)" % (
            scene["state"], scene["counts"], _fmt_usage(scene["usage"]),
            stats.get("payload_bytes", "?"), float(stats.get("elapsed_s") or 0),
            ", %d sends: the state changed meanwhile" % rounds if rounds > 1 else ""))
    else:
        retry = " (will retry in the background)" if result.get("retry") else ""
        _fail("sync failed: %s%s" % (result.get("error"), retry))


def cmd_status(args):
    from . import config, hooks, state, sync, usage
    cfg = _load_cfg(args)
    now = time.time()
    live, stale = state.load_sessions(cfg, now=now, cleanup=False)
    agg = state.aggregate(live)

    if args.json:
        print(json.dumps({
            "config": cfg, "sessions": live, "stale_sessions": stale, "aggregate": agg,
            "usage_cache": usage.read_cache(), "sync_state": sync.read_sync_state(),
            "hooks": hooks.installed_events(),
        }, indent=2, default=str))
        return

    print("Config   : %s%s" % (config.config_path(), "" if config.file_exists() else
                                " (not created yet; run: minitoo-clawdmeter setup)"))
    print("Device   : %s (%s)  brightness=%s  animation=%s" % (
        cfg.get("mac") or "NOT CONFIGURED (run: minitoo-clawdmeter setup)", cfg["transport"],
        cfg.get("brightness"), cfg["animation"]))
    print("Usage    : %s, ttl %ss, stale sessions after %sh" % (
        "on" if cfg["usage"] else "off", int(cfg["usage_ttl"]), cfg["stale_hours"]))

    print("\nSessions (%d live%s):" % (len(live), ", %d stale" % len(stale) if stale else ""))
    for sess in live + stale:
        tag = (" DEAD (Claude Code process gone)" if sess.get("dead") else " STALE") if sess in stale else ""
        extra = ' "%s"' % sess["attention"] if sess.get("attention") else ""
        print("  %-8s %-9s %6s ago  %s%s%s" % (
            str(sess.get("session_id", ""))[:8], sess.get("state"), _fmt_age(now - sess["ts"]),
            sess.get("cwd") or "?", extra, tag))
    counts = agg["counts"]
    print("Aggregate: %s (working %d, waiting %d, idle %d)%s" % (
        agg["state"], counts["working"], counts["waiting"], counts["idle"],
        ' "%s"' % agg["attention"] if agg["attention"] else ""))

    cache = usage.read_cache()
    if not cfg["usage"]:
        print("\nUsage cache: disabled")
    else:
        print("\nUsage cache: %s" % _fmt_usage_cache(cache, now))

    st = sync.read_sync_state()
    if st.get("signature"):
        print("\nLast sent: %s ago" % _fmt_age(now - float(st.get("sent_at") or now)))
        print("  signature: %s" % st["signature"])
    else:
        print("\nLast sent: nothing sent yet")
    if st.get("brightness") is not None:
        print("  brightness applied: %s" % st["brightness"])
    if st.get("error"):
        print("  last failure %s ago: %s" % (_fmt_age(now - float(st.get("failed_at") or now)), st["error"]))
        if os.path.exists(config.data_path(sync.RETRY_LOCK)) and not sync.lock_free(sync.RETRY_LOCK):
            print("  a background retry is pending")
    # Same scene a sync would build now, but without deleting stale sessions.
    current = state.scene_core(agg, cfg)
    current["usage"] = sync.quantize_usage(usage.cached_summary(cache, now) if cfg["usage"] else None)
    in_sync = sync.signature(current) == st.get("signature")
    print("  screen %s" % ("matches the current state" if in_sync else "differs from the current state (next sync will send)"))

    events = hooks.installed_events()
    missing = [e for e in hooks.EVENTS if e not in events]
    print("\nHooks    : %s" % ("installed" if not missing else
                               "missing %s (run: minitoo-clawdmeter setup, or install-hooks)" % ", ".join(missing)))
    print("Log      : %s" % config.data_path(sync.LOG_NAME))


def _check(label, ok, detail="", level=None):
    level = level or ("OK" if ok else "FAIL")
    print("  [%-4s] %s%s" % (level, label, (": " + detail) if detail else ""))
    return level


def _transport_checks(transport: str) -> list:
    """Doctor lines for a transport that cannot work on this OS (platforms.py),
    or that needs Bluetooth sockets this Python lacks (prints nothing for
    macos on macOS)."""
    from . import platforms
    platform = platforms.current()
    results = []
    problem = platform.transport_problem(transport)
    if problem:
        results.append(_check("transport for this OS", False, "%s does not work on %s; use --transport %s" % (
            transport, platform.label, " / ".join(platform.transports or ())), "WARN"))
    if transport in platforms.SOCKET_TRANSPORTS:
        have = platforms.bluetooth_sockets()
        results.append(_check("Bluetooth sockets", have, "socket.AF_BLUETOOTH + BTPROTO_RFCOMM" if have else
                              "this Python (%s) has no socket.AF_BLUETOOTH / BTPROTO_RFCOMM" % sys.executable))
    return results


def cmd_doctor(args):
    from . import config, hooks, sync
    results = []
    cfg = _load_cfg(args)

    print("Config")
    path = config.config_path()
    if not config.file_exists():
        results.append(_check("config file", False, "%s missing (run: minitoo-clawdmeter setup)" % path, "WARN"))
    else:
        try:
            with open(path, encoding="utf-8") as fh:
                json.load(fh)
            results.append(_check("config file", True, path))
        except (OSError, ValueError) as exc:
            results.append(_check("config file", False, "%s unreadable: %s" % (path, exc)))
    results.append(_check("transport", cfg["transport"] in config.TRANSPORTS, cfg["transport"]))
    results += _transport_checks(cfg["transport"])
    results.append(_check("device MAC", bool(cfg.get("mac")),
                          cfg.get("mac") or "not set (run: minitoo-clawdmeter setup)"))
    print("  [info] animation=%s brightness=%s usage=%s ttl=%ss stale=%sh" % (
        cfg["animation"], cfg.get("brightness"), cfg["usage"], int(cfg["usage_ttl"]), cfg["stale_hours"]))

    print("Software")
    try:
        import PIL
        results.append(_check("Pillow", True, PIL.__version__))
    except ImportError:
        results.append(_check("Pillow", False, "not installed for %s (run: minitoo-clawdmeter setup)"
                              % sys.executable))
    from . import native
    if native.needs_helper(cfg["transport"]):
        st = native.status()
        helper = st["path"]
        if st["state"] == "missing":
            results.append(_check("native helper", False, "%s missing (run: minitoo-clawdmeter setup)" % helper))
        elif st["state"] == "broken":
            results.append(_check("native helper", False, "%s is %s (run: minitoo-clawdmeter setup)"
                                  % (helper, st["detail"])))
        elif st["state"] == "stale":
            results.append(_check("native helper", False, "%s is %s (rebuild it: minitoo-clawdmeter setup)"
                                  % (helper, st["detail"]), "WARN"))
        else:
            results.append(_check("native helper", True, helper + (
                " (old location; `minitoo-clawdmeter build-helper --force` puts it in %s)" % native.user_helper_path()
                if st["legacy"] else "")))

    print("Claude Code")
    events = hooks.installed_events()
    missing = [e for e in hooks.EVENTS if e not in events]
    if not missing:
        results.append(_check("hooks", True, "%s (%s)" % (", ".join(events), hooks.settings_path())))
        try:
            if not hooks.is_current():
                results.append(_check("hook command", False, "the hooks do not run this copy (%s); to point "
                                      "them here run: minitoo-clawdmeter setup" % hooks.hook_command(), "WARN"))
        except hooks.SettingsError as exc:  # Windows: a path no hook command can hold
            results.append(_check("hook command", False, str(exc), "WARN"))
    else:
        results.append(_check("hooks", False, "missing %s in %s (run: minitoo-clawdmeter setup)" % (
            ", ".join(missing), hooks.settings_path()), "WARN"))
    if cfg["usage"]:
        from . import usage
        has_token = bool(usage.get_token())
        results.append(_check("OAuth token for usage", has_token, "found" if has_token else
                              "not found (usage bars will be empty)", None if has_token else "WARN"))
        # What the last refresh got (no network here; `watch-usage --once` refreshes).
        cache = usage.read_cache()
        if cache and not cache.get("meters") and cache.get("error"):
            results.append(_check("usage data", False, cache["error"], "WARN"))
        else:
            print("  [info] usage: %s" % _fmt_usage_cache(cache, time.time()))
    else:
        print("  [info] usage display disabled")

    print("Device")
    if args.no_ping:
        print("  [skip] ping (--no-ping)")
    elif not cfg.get("mac"):
        results.append(_check("ping", False, "no MAC configured"))
    else:
        def ping():
            with sync.device_lock(on_wait=_lock_notice):
                start = time.time()
                with sync.open_device(cfg) as dev:
                    volume = dev.get_volume()
                return volume, time.time() - start
        try:
            volume, elapsed = ping()
            if volume is None:
                results.append(_check("ping (get_volume)", False, "no answer in %.1fs" % elapsed, "WARN"))
            else:
                results.append(_check("ping (get_volume)", True, "volume=%s in %.1fs" % (volume, elapsed)))
        except KeyboardInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001 -- report, do not trace
            results.append(_check("ping (get_volume)", False, "%s: %s" % (exc.__class__.__name__, exc)))

    fails = results.count("FAIL")
    warns = results.count("WARN")
    print("\n%s" % ("All good." if not fails and not warns else "%d problem(s), %d warning(s)." % (fails, warns)))
    if fails:
        sys.exit(1)


def cmd_watch_usage(args):
    from . import sync
    cfg = _load_cfg(args)
    interval = args.interval if args.interval is not None else max(30, int(cfg["usage_ttl"]))
    if not cfg["usage"]:
        _fail("usage display is disabled in config (configure --usage)")
    print("Refreshing usage and syncing every %ss (Ctrl-C to stop)..." % interval)
    try:
        while True:
            result = sync.run_sync(cfg=_load_cfg(args), use_alarm=True)  # reload: config may change
            scene = result.get("scene") or {}
            line = "  %s  %s  -> %s" % (time.strftime("%H:%M:%S"), _fmt_usage(scene.get("usage")), result["action"])
            if result.get("error"):
                line += " (%s)" % result["error"]
            print(line, flush=True)
            if args.once:
                break
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\nstopped.")


def cmd_setup(args):
    from . import wizard
    sys.exit(wizard.run(args))


def cmd_build_helper(args):
    from . import native
    if not native.supported():
        _fail("the native helper is only used on macOS (the macos transport)")
    st = native.status()
    if st["state"] == "ok" and not args.force:
        print("Helper up to date: %s" % st["path"])
        return
    print("Building %s (%s); this can take a minute..." % (
        native.user_helper_path(), "forced" if args.force and st["state"] == "ok" else st["detail"]))
    try:
        built = native.build()
    except native.BuildError as exc:
        if exc.output:
            print(exc.output, file=sys.stderr)
        _fail("%s\n%s" % (exc, "\n".join(exc.fix)))
    print("Built %s" % built["path"])


def _helper_outdated() -> bool:
    """The macOS helper runs but was built from another version of its source
    (an older build lacks the capture mode `listen` relies on)."""
    from . import native
    return native.status()["state"] == "stale"


def cmd_listen(args):
    from . import events, native, sync
    from .transport import TransportError, make_transport
    cfg = _load_cfg(args)
    _require_mac(cfg)
    try:
        # One connection per run_job: drops and failed opens come back to
        # events.listen(), which records them and reconnects.
        transport = make_transport(cfg["transport"], cfg["mac"], cfg.get("channel") or 1, process_retries=1)
        transport.connect()
    except TransportError as exc:
        _fail(str(exc))
    if native.needs_helper(cfg["transport"]) and _helper_outdated():
        print("warning: the native helper is out of date; rebuild it with `minitoo-clawdmeter "
              "build-helper` to also see unframed bytes and link drops", file=sys.stderr)
    out = None
    if args.output:
        try:
            out = open(args.output, "w", encoding="utf-8")
        except OSError as exc:
            _fail("cannot write %s: %s" % (args.output, exc))
    fmt = "jsonl" if args.output and args.output.lower().endswith((".jsonl", ".json")) else "text"
    print("Listening for about %ss (Ctrl-C to stop). Only the read-only volume query (0x09) is sent, "
          "once per connection; display updates wait until this ends." % ("%g" % args.seconds))
    print("'*' marks what is new or unexpected; repeated keepalives are %s." % (
        "shown" if args.all else "hidden (--all shows them)"))
    capture = events.Capture(echo=lambda line: print(line, flush=True), out=out, fmt=fmt,
                             show_all=args.all, mac=cfg["mac"], seconds=args.seconds)
    try:
        with sync.device_lock(on_wait=_lock_notice):
            with events.capture_env():
                events.listen(transport, capture, args.seconds)
    except KeyboardInterrupt:
        capture.link("stopped", "interrupted (Ctrl-C)", notable=False)
    finally:
        summary = capture.finish()
        if out is not None:
            out.close()
    print("")
    for line in events.format_summary(summary):
        print(line)
    if args.output:
        print("Capture saved to %s" % args.output)


def cmd_install_hooks(args):
    from .hooks import SettingsError, install_hooks
    try:
        install_hooks(remove=False, path=args.settings)
    except (SettingsError, OSError) as exc:
        _fail(str(exc))


def cmd_uninstall_hooks(args):
    from .hooks import SettingsError, install_hooks
    try:
        install_hooks(remove=True, path=args.settings)
    except (SettingsError, OSError) as exc:
        _fail(str(exc))


# --------------------------------------------------------------------------
# parser
# --------------------------------------------------------------------------
def build_parser():
    import argparse

    from . import config, meters

    def pct(value):
        number = float(value)
        if not 0 <= number <= 100:
            raise argparse.ArgumentTypeError("must be 0-100")
        return number

    def reset(value):
        """Minutes until a reset: a whole number, 0 to config.MAX_RESET_MIN
        (further away counts as unknown everywhere, and would not fit)."""
        minutes = int(value)
        if not 0 <= minutes <= config.MAX_RESET_MIN:
            raise argparse.ArgumentTypeError("minutes must be 0-%d (31 days)" % config.MAX_RESET_MIN)
        return minutes

    def meter(value):
        """LABEL:PCT[:RESET_MIN] -> scene meter, e.g. FABLE:52:3000."""
        parts = value.split(":")
        if len(parts) not in (2, 3) or not parts[0].strip():
            raise argparse.ArgumentTypeError("expected LABEL:PCT or LABEL:PCT:RESET_MIN, e.g. FABLE:52:3000")
        label = meters.label(parts[0])
        if not label:
            raise argparse.ArgumentTypeError("LABEL %r has nothing the screen can draw (use letters, digits "
                                             "or basic punctuation)" % parts[0].strip())
        minutes = reset(parts[2]) if len(parts) == 3 and parts[2].strip() else None
        return {"label": label, "pct": pct(parts[1]), "reset_min": minutes}

    dev = argparse.ArgumentParser(add_help=False)
    g = dev.add_argument_group("device overrides (flag > MINITOO_* env > config file)")
    g.add_argument("--transport", choices=list(config.TRANSPORTS),
                   help="default: %s on this system" % config.default_transport())
    g.add_argument("--mac", help="Bluetooth MAC, e.g. AA-BB-CC-DD-EE-FF (or AABBCCDDEEFF)")
    g.add_argument("--channel", type=int, help="RFCOMM channel (1 on the MiniToo)")

    app = argparse.ArgumentParser(add_help=False)
    g = app.add_argument_group("display overrides (flag > MINITOO_* env > config file)")
    g.add_argument("--brightness", type=int, help="0-100, sent only when it changes")
    g.add_argument("--animation", choices=ANIMATIONS, help="animate all states, only attention, or none")
    g.add_argument("--usage", dest="usage", action="store_true", default=None,
                   help="show the usage meters (5H, 7D, per model)")
    g.add_argument("--no-usage", dest="usage", action="store_false", help="hide usage, never call the API")
    g.add_argument("--usage-ttl", type=float, help="seconds a fetched usage value is reused (default 300)")
    g.add_argument("--stale-hours", type=float, help="sessions idle this long are dropped (default 12)")

    scene = argparse.ArgumentParser(add_help=False)
    scene.add_argument("state", choices=STATES)
    g = scene.add_argument_group("scene")
    g.add_argument("--working", dest="working_count", type=int, metavar="N", help="sessions working")
    g.add_argument("--waiting", dest="waiting_count", type=int, metavar="N", help="sessions waiting")
    g.add_argument("--idle", dest="idle_count", type=int, metavar="N", help="sessions idle")
    g.add_argument("--attention", metavar="TEXT", help="message when state is waiting")
    g.add_argument("--session-pct", type=pct, metavar="PCT", help="5-hour (5H) usage 0-100")
    max_min = config.MAX_RESET_MIN
    g.add_argument("--session-reset", type=reset, metavar="MIN",
                   help="minutes until the 5-hour reset (0-%d)" % max_min)
    g.add_argument("--week-pct", type=pct, metavar="PCT", help="7-day (7D) usage 0-100")
    g.add_argument("--week-reset", type=reset, metavar="MIN", help="minutes until the 7-day reset (0-%d)" % max_min)
    g.add_argument("--meter", type=meter, action="append", metavar="LABEL:PCT[:MIN]",
                   help="any meter, e.g. a per-model one: FABLE:52:3000 (repeatable; 2 shown at most; "
                        "MIN 0-%d)" % max_min)
    g.add_argument("--live-usage", action="store_true", help="start from the real (cached) usage")

    # The user settings file, written so that it reads right on every system
    # (%USERPROFILE%\.claude\settings.json on Windows, not ~/.claude/...).
    settings_file = os.path.join(".claude", "settings.json")
    settings_default = "the MINITOO_CLAUDE_SETTINGS variable, else %s in your home folder" % settings_file

    p = argparse.ArgumentParser(prog="minitoo-clawdmeter",
                                description="Claude Code sessions and usage on a Divoom MiniToo",
                                epilog="New here? Run: minitoo-clawdmeter setup")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    c = sub.add_parser(
        "setup", parents=[dev],
        help="guided setup: check requirements, build the helper, find the MiniToo, save the config, "
             "ping it and (after asking) install the Claude Code hooks",
        description="Guided, re-runnable setup. Each step says what to do if it fails; running it again "
                    "only changes what is not right yet.")
    g = c.add_mutually_exclusive_group()
    g.add_argument("-y", "--yes", action="store_true",
                   help="install the Claude Code hooks without asking (non-interactive use)")
    g.add_argument("--no-hooks", action="store_true", help="do not touch the Claude Code settings")
    c.add_argument("--no-ping", action="store_true", help="do not talk to the device")
    c.add_argument("--rebuild", action="store_true", help="rebuild the native helper even if it is up to date")
    c.add_argument("--settings", metavar="PATH",
                   help="Claude Code settings file (default: %s)" % settings_default)
    c.set_defaults(func=cmd_setup)

    c = sub.add_parser("build-helper", help="build the macOS Bluetooth helper if it is missing or out of date "
                                            "(setup does this too)")
    c.add_argument("--force", action="store_true", help="rebuild even if it is up to date")
    c.set_defaults(func=cmd_build_helper)

    c = sub.add_parser("configure", parents=[dev, app], help="save settings to the config file")
    c.set_defaults(func=cmd_configure)

    sub.add_parser("list-devices", help="list paired Bluetooth devices (find the MiniToo MAC; setup does it "
                                        "for you)").set_defaults(func=cmd_list_devices)

    c = sub.add_parser("preview", parents=[scene, app], help="render a scene to .png/.gif (no device)")
    c.add_argument("--scale", type=int, default=4)
    c.add_argument("-o", "--output", help="output file (.png or .gif); default preview-<state>.png")
    c.set_defaults(func=cmd_preview)

    c = sub.add_parser("show", parents=[scene, dev, app], help="send a manual scene to the device")
    c.set_defaults(func=cmd_show)

    c = sub.add_parser("brightness", parents=[dev], help="set brightness 0-100 (and save it)")
    c.add_argument("value", type=int)
    c.add_argument("--no-save", action="store_true", help="do not store it in the config")
    c.set_defaults(func=cmd_brightness)

    c = sub.add_parser("test", parents=[dev, app], help="cycle through every state on the device")
    c.add_argument("--delay", type=float, default=2.0, help="seconds between states")
    c.add_argument("--no-restore", action="store_true", help="leave the last test scene on screen")
    c.set_defaults(func=cmd_test)

    sub.add_parser("hook", help="handle a Claude Code hook event on stdin (used by the hooks)").set_defaults(
        func=cmd_hook)

    c = sub.add_parser("sync", parents=[dev, app], help="send the current state if the screen is out of date")
    c.add_argument("--force", action="store_true", help="send even if nothing changed")
    c.add_argument("--retry", action="store_true", help=argparse.SUPPRESS)  # internal: the background retrier
    c.set_defaults(func=cmd_sync)

    c = sub.add_parser("status", parents=[app], help="sessions, aggregate, cached usage, last sent (no device)")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=cmd_status)

    c = sub.add_parser("doctor", parents=[dev, app], help="check config, helper, hooks and ping the device")
    c.add_argument("--no-ping", action="store_true", help="do not talk to the device")
    c.set_defaults(func=cmd_doctor)

    c = sub.add_parser("watch-usage", parents=[dev, app], help="refresh usage periodically and sync")
    c.add_argument("--interval", type=int, help="seconds between refreshes (default: usage_ttl)")
    c.add_argument("--once", action="store_true")
    c.set_defaults(func=cmd_watch_usage)

    def listen_seconds(value):
        number = float(value)
        if not 1 <= number <= LISTEN_MAX_S:
            raise argparse.ArgumentTypeError("must be 1-%d seconds" % LISTEN_MAX_S)
        return number

    c = sub.add_parser("listen", parents=[dev],
                       help="diagnostic tool: log the traffic the MiniToo sends by itself (sends only the "
                            "read-only volume query)")
    c.add_argument("--seconds", type=listen_seconds, default=60.0,
                   help="how long to listen (default 60, max %d); display updates wait meanwhile" % LISTEN_MAX_S)
    c.add_argument("--all", action="store_true", help="also print repeated keepalives and periodic messages")
    c.add_argument("-o", "--output", metavar="FILE",
                   help="save every frame, keepalives included (.jsonl/.json = JSON lines, else text); "
                        "the MAC is masked")
    c.set_defaults(func=cmd_listen)

    for name, func, verb in (("install-hooks", cmd_install_hooks, "add our hooks to"),
                             ("uninstall-hooks", cmd_uninstall_hooks, "remove our hooks from")):
        c = sub.add_parser(name, help="%s Claude Code's user settings (%s in your home folder)"
                           % (verb, settings_file))
        c.add_argument("--settings", metavar="PATH", help="settings file to edit (default: %s)" % settings_default)
        c.set_defaults(func=func)

    return p


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["hook"]:
        cmd_hook()  # fast path: no argparse, exits 0
    args = build_parser().parse_args(argv)
    try:
        args.func(args)
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
