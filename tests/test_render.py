"""Tests for the 160x128 screens (render.py + animations.py).

Run with ``python3 -m pytest tests/test_render.py`` or directly with
``python3 tests/test_render.py``. Every check runs with the static fallback
sprites (what a fresh install has) and, when a local animation file exists
(config folder, or the git-ignored one inside a clone), with it too.
"""

import contextlib
import io
import json
import math
import os
import sys
import tempfile
from unittest import mock

from PIL import Image

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from minitoo_clawdmeter import animations, font, protocol, render, sync  # noqa: E402


def meters(*items):
    """("7D", 44, 3240), ... -> the scene's usage list."""
    return [{"label": label, "pct": pct, "reset_min": reset} for label, pct, reset in items]


def together(usage):
    """``usage`` with every meter marked as resetting together, as
    sync.quantize_usage marks the painted pair (render only obeys the mark)."""
    return [dict(m, shared_reset=True) for m in usage]


# Weekly + per-model meter resetting together (one shared countdown), and two
# windows with their own countdowns.
USAGE = together(meters(("7D", 44, 3240), ("FABLE", 52, 3240)))
USAGE_OWN_RESETS = meters(("5H", 42, 130), ("7D", 18, 4560))


@contextlib.contextmanager
def source(path):
    """Temporarily point the animation loader at ``path`` ("" = none)."""
    animations.use_file(path)
    try:
        yield
    finally:
        animations.use_file()


def modes():
    """(name, path) pairs to test: always the fallback, the file if present."""
    out = [("static", "")]
    local = animations.local_file()
    if local:
        out.append(("file", local))
    return out


def sample_scenes():
    attention = ["Permission needed!", "Waiting for you!", "Question for you", "Needs attention",
                 "MCP request!", None, "", "x" * 20]
    usages = [USAGE, USAGE_OWN_RESETS, None,
              meters(("5H", 100, 300), ("7D", 100, 10080)),
              together(meters(("7D", 100, 10080), ("FABLE", 100, 10080))),
              meters(("7D", 54, 2880)),
              meters(("FABLE", 7, None)),
              meters(("5H", 91, 25), ("7D", 44, 3240), ("FABLE", 52, 3240))]
    counts = [{"working": 1, "waiting": 0, "idle": 0}, {"working": 3, "waiting": 2, "idle": 12}, None]
    for state in render.STATES:
        for usage in usages:
            for count in counts:
                for att in (attention if state == "waiting" else [None]):
                    yield {"state": state, "counts": count, "attention": att, "usage": usage}


def check_frames(frames, ms):
    assert isinstance(frames, list) and 1 <= len(frames) <= 255
    assert isinstance(ms, int) and 0 < ms <= 0xFFFF
    for frame in frames:
        assert isinstance(frame, Image.Image)
        assert frame.mode == "RGB"
        assert frame.size == (protocol.WIDTH, protocol.HEIGHT) == (160, 128)


# ---------------------------------------------------------------------------
# contract
# ---------------------------------------------------------------------------
def test_states_constant():
    assert render.STATES == ["working", "waiting", "idle", "sleep", "error"]


def test_every_state_renders_valid_frames():
    for _, path in modes():
        with source(path):
            for state in render.STATES:
                scene = {"state": state, "counts": {"working": 1, "waiting": 1, "idle": 1},
                         "attention": "Permission needed!", "usage": USAGE}
                check_frames(*render.render_scene(scene))


def test_minimal_scene():
    for _, path in modes():
        with source(path):
            for state in render.STATES:
                check_frames(*render.render_scene({"state": state}))


def test_none_and_missing_values():
    scenes = [
        {"state": "working", "counts": None, "attention": None, "usage": None, "animation": None},
        {"state": "waiting", "counts": {}, "attention": None, "usage": {}},
        {"state": "idle", "counts": {"working": None, "waiting": None, "idle": None},
         "usage": meters(("5H", None, None), ("7D", None, None))},
        {"state": "sleep", "usage": [{"label": "7D", "pct": 12.6}]},
        {"state": "error", "usage": [{"label": "7D", "reset_min": 90}]},
        {"state": "idle", "usage": []},
    ]
    for _, path in modes():
        with source(path):
            for scene in scenes:
                check_frames(*render.render_scene(scene))


def test_garbage_values_do_not_crash():
    scenes = [
        {"state": None},
        {"state": "nonsense"},
        {"state": "WORKING", "counts": [1, 2, 3], "usage": "lots"},
        {"state": "idle", "counts": {"working": "2", "idle": -4, "waiting": 1e9}},
        {"state": "idle", "usage": meters(("5H", float("nan"), None), ("7D", float("inf"), None))},
        {"state": "idle", "usage": meters(("5H", -20, -5), ("7D", 250, 10 ** 7))},
        {"state": "idle", "usage": meters(("5H", True, None), ("7D", "57", "soon"), ("FABLE", 10, float("nan")))},
        {"state": "idle", "usage": [None, "7D", 5, {"pct": 5}, {"label": 7, "pct": 5}, {"label": "", "pct": 5},
                                    {"label": "🙂", "pct": 5}, {"label": "X" * 200, "pct": 5, "reset_min": 1}]},
        {"state": "idle", "usage": {"session_pct": 42, "week_pct": 18}},  # the old dict shape: no meters
        {"state": "idle", "usage": ({"label": "7D", "pct": 5},)},
        {"state": "waiting", "attention": 12345},
        {"state": "waiting", "attention": "¿Permiso? «sí» — ñandú ÉXITO 🙂"},
        {"state": "waiting", "attention": "A very long attention message that cannot possibly fit " * 3},
        {"state": "waiting", "attention": "Supercalifragilisticexpialidocious"},
        {"state": "working", "animation": "sometimes"},
    ]
    for _, path in modes():
        with source(path):
            for scene in scenes:
                check_frames(*render.render_scene(scene))
    check_frames(*render.render_scene(None))
    check_frames(*render.render_scene({}))


def test_all_none_usage_draws_no_meters():
    """Meters without a percentage (or without a label, or the old dict shape)
    look exactly like no usage."""
    for _, path in modes():
        with source(path):
            b, _ = render.render_scene({"state": "idle", "counts": {"idle": 1}, "usage": None})
            for empty in (meters(("5H", None, 30), ("7D", None, 600)), [{"label": "", "pct": 50}], [],
                          {"session_pct": 42, "session_reset_min": 130, "week_pct": 18, "week_reset_min": 4560}):
                a, _ = render.render_scene({"state": "idle", "counts": {"idle": 1}, "usage": empty})
                assert [f.tobytes() for f in a] == [f.tobytes() for f in b], empty
            c, _ = render.render_scene({"state": "idle", "counts": {"idle": 1}, "usage": USAGE})
            assert c[0].tobytes() != b[0].tobytes()


def test_deterministic():
    scene = {"state": "working", "counts": {"working": 2}, "usage": USAGE}
    for _, path in modes():
        with source(path):
            a, ms_a = render.render_scene(scene)
            b, ms_b = render.render_scene(dict(scene))
            assert ms_a == ms_b and [f.tobytes() for f in a] == [f.tobytes() for f in b]


# ---------------------------------------------------------------------------
# usage meters
# ---------------------------------------------------------------------------
def still(usage, state="idle"):
    frames, _ = render.render_scene({"state": state, "counts": {"idle": 1}, "usage": usage, "animation": "off"})
    return frames[0]


def drawn_text(usage, state="idle"):
    """[(x, y, text, color, scale)] of every text drawn for a still scene."""
    calls = []
    real = font.draw_text

    def record(draw, xy, text, color, scale=1, spacing=1):
        calls.append((xy[0], xy[1], text, color, scale))
        return real(draw, xy, text, color, scale, spacing)

    with mock.patch.object(render.font, "draw_text", record):
        still(usage, state)
    return calls


def test_meters_painted_in_canonical_order():
    for _, path in modes():
        with source(path):
            for given, canonical in (
                    (together(meters(("FABLE", 52, 3240), ("7D", 44, 3240))), USAGE),
                    (meters(("FABLE", 52, 3240), ("5H", 10, 30)), meters(("5H", 10, 30), ("FABLE", 52, 3240))),
                    (meters(("7D", 18, 4560), ("5H", 42, 130)), USAGE_OWN_RESETS)):
                assert still(given).tobytes() == still(canonical).tobytes(), given


def test_more_than_two_meters_keeps_the_fullest_two():
    for _, path in modes():
        with source(path):
            for given, shown in (
                    (meters(("5H", 10, 30), ("7D", 80, 3240), ("FABLE", 90, 3240)),
                     meters(("7D", 80, 3240), ("FABLE", 90, 3240))),
                    (meters(("FABLE", 90, 3240), ("7D", 10, 3240), ("5H", 95, 30)),
                     meters(("5H", 95, 30), ("FABLE", 90, 3240))),
                    (meters(("OPUS", 50, None), ("FABLE", 50, None), ("7D", 50, None), ("5H", 50, None)),
                     meters(("5H", 50, None), ("7D", 50, None)))):  # tie: canonical order wins
                assert still(given).tobytes() == still(shown).tobytes(), given
    picked = render._pick_meters([render._Meter(*m) for m in (("A", 5, None), ("B", 70, None), ("C", 60, None))])
    assert [m.label for m in picked] == ["B", "C"]  # unknown labels keep the order given


def test_one_meter_fills_the_row():
    """No empty half: a single meter's bar runs the full width."""
    for _, path in modes():
        with source(path):
            for usage in (meters(("FABLE", 52, 3240)), meters(("7D", 0, None))):
                img = still(usage)
                assert img.getpixel((150, 106)) != render.BG, usage  # right end of the full-width bar
                assert img.getpixel((8, 106)) != render.BG, usage
            two = still(USAGE)
            assert two.getpixel((80, 100)) == render.BG  # the gap between the two columns


def test_shared_reset_is_drawn_once():
    # 5 min apart: quantize_usage decides they reset together and marks them
    for usage in (USAGE, sync.quantize_usage(meters(("7D", 44, 3081), ("FABLE", 52, 3086)))):
        texts = drawn_text(usage)
        latest = render.format_reset(max(m["reset_min"] for m in usage))
        shown = [t for t in texts if t[2] == latest]
        assert len(shown) == 1, texts
        assert any(t[2] == render.SHARED_RESET_PREFIX for t in texts)
        x, y = shown[0][:2]
        assert 40 < x < 120 and y > 100  # one line under (and between) both meters
        assert {"7D", "FABLE", "44%", "52%"} <= {t[2] for t in texts}


def test_different_resets_keep_their_own():
    for usage in (USAGE_OWN_RESETS, meters(("5H", 44, 30), ("FABLE", 52, 36)),  # 6 min apart
                  meters(("7D", 44, 3240), ("FABLE", 52, None))):
        texts = drawn_text(usage)
        assert not any(t[2] == render.SHARED_RESET_PREFIX for t in texts), usage
        for meter, x0 in zip(usage, (8, 88)):
            reset = render.format_reset(meter["reset_min"])
            if reset:
                assert [(t[0], t[4]) for t in texts if t[2] == reset] == [(x0, 2)], (usage, texts)
    # equal countdowns not marked as resetting together: each column shows its own
    texts = drawn_text(meters(("7D", 44, 3240), ("FABLE", 52, 3240)))
    assert not any(t[2] == render.SHARED_RESET_PREFIX for t in texts)
    assert sorted((t[0], t[4]) for t in texts if t[2] == "2d6h") == [(8, 2), (88, 2)]
    # the two layouts really differ
    assert still(USAGE).tobytes() != still(meters(("7D", 44, 3240), ("FABLE", 52, 3600))).tobytes()


def test_single_meter_shows_its_reset():
    texts = drawn_text(meters(("FABLE", 52, 3240)))
    assert [(t[2], t[4]) for t in texts if t[2] == "2d6h"] == [("2d6h", 2)]
    assert not any(t[2] == render.SHARED_RESET_PREFIX for t in texts)


def test_shared_reset_rule():
    """render never judges "same reset" itself: it shows one countdown only
    for the pair sync.quantize_usage marked, and only if they agree."""
    m = render._Meter
    assert render._shared_reset([m("7D", 1, 3240, True), m("FABLE", 2, 3240, True)]) == "2d6h"
    assert render._shared_reset([m("7D", 1, 3240), m("FABLE", 2, 3240)]) is None          # not marked
    assert render._shared_reset([m("7D", 1, 3240, True), m("FABLE", 2, 3240)]) is None    # one marked
    assert render._shared_reset([m("7D", 1, 3081, True), m("FABLE", 2, 3086, True)]) is None  # disagree
    assert render._shared_reset([m("7D", 1, None, True), m("FABLE", 2, None, True)]) is None
    assert render._shared_reset([m("7D", 1, 3081, True)]) is None


def test_labels_fit_their_slot():
    assert render._fit_label("FABLE", 64) == "FABLE"
    assert render._fit_label("SONNET 4.5", 40) == "SONNET"      # whole words, not "SONNET 4"
    assert render._fit_label("SONNET 4.5", 20) == "SON"
    assert render._fit_label("ABCDEFGHIJKLMNOP", 64) == "ABCDEFGHIJK"  # 63 px
    for usage in (meters(("7D", 100, 9720), ("SUPERCALIFRAGILISTIC", 100, 9720)),
                  meters(("7D", 100, 9720), ("SUPERCALIFRAGILISTIC", 100, 600))):
        for x, y, text, _, scale in drawn_text(usage):
            column = 8 if x < 80 else 88
            if y < 100:  # captions and numbers stay inside their 64 px column
                assert x + font.text_width(text, scale) <= column + 64, (text, usage)
    # one meter: the label gets the room left by number and countdown, never overlapping them
    for reset_min, expected in ((600, ("SONNET 4.5", "100%", "10h")), (135, ("SONNET", "100%", "2h15")),
                                (9720, ("SONNE", "100%", "6d18h"))):
        label, pct, reset = [t for t in drawn_text(meters(("SONNET 4.5", 100, reset_min))) if t[1] >= 80]
        assert (label[2], pct[2], reset[2]) == expected
        assert label[0] + font.text_width(label[2], 1) < pct[0]
        assert pct[0] + font.text_width(pct[2], 2) < reset[0]
        assert reset[0] + font.text_width(reset[2], 2) <= 152


# ---------------------------------------------------------------------------
# animation modes
# ---------------------------------------------------------------------------
def test_animation_off_is_always_still():
    for _, path in modes():
        with source(path):
            for state in render.STATES:
                frames, ms = render.render_scene({"state": state, "usage": USAGE, "animation": "off"})
                assert len(frames) == 1, state
                assert ms == render.STATIC_MS


def test_animation_attention_only_moves_when_waiting():
    for _, path in modes():
        with source(path):
            for state in render.STATES:
                frames, _ = render.render_scene({"state": state, "usage": USAGE, "animation": "attention"})
                if state == "waiting":
                    assert len(frames) > 1
                else:
                    assert len(frames) == 1, state


def test_animation_all_is_default():
    for _, path in modes():
        with source(path):
            for state in render.STATES:
                base = {"state": state, "usage": USAGE, "counts": {"working": 1}}
                a, ms_a = render.render_scene(base)
                b, ms_b = render.render_scene(dict(base, animation="all"))
                assert len(a) == len(b) and ms_a == ms_b
            waiting, _ = render.render_scene({"state": "waiting", "usage": USAGE})
            assert len(waiting) > 1


def test_still_frame_is_first_animated_frame():
    for _, path in modes():
        with source(path):
            for state in render.STATES:
                scene = {"state": state, "usage": USAGE, "counts": {"idle": 1}}
                moving, _ = render.render_scene(scene)
                still, _ = render.render_scene(dict(scene, animation="off"))
                assert still[0].tobytes() == moving[0].tobytes(), state


# ---------------------------------------------------------------------------
# animation file handling
# ---------------------------------------------------------------------------
def test_works_without_animation_file():
    with source(""):
        assert not animations.available()
        for state in render.STATES:
            check_frames(*render.render_scene({"state": state, "usage": USAGE}))
    with source(os.path.join(tempfile.gettempdir(), "no-such-clawd-file.json")):
        assert not animations.available()
        check_frames(*render.render_scene({"state": "working"}))


def test_broken_animation_file_falls_back():
    with tempfile.TemporaryDirectory() as tmp:
        bad = os.path.join(tmp, "bad.json")
        with open(bad, "w") as fh:
            fh.write("{not json")
        with source(bad):
            assert not animations.available()
            check_frames(*render.render_scene({"state": "waiting"}))

        # Valid JSON, one broken entry and no usable animations: fallback too.
        odd = os.path.join(tmp, "odd.json")
        with open(odd, "w") as fh:
            json.dump({"version": 1, "stage": [55, 37], "animations": {
                "laptop": {"w": 2, "h": 2, "ox": 0, "oy": 0, "holds": [80], "palette": [[0, 0, 0]],
                           "frames": ["AAAAAAAA"]}}}, fh)
        with source(odd):
            assert not animations.available()
            for state in render.STATES:
                check_frames(*render.render_scene({"state": state}))


def test_local_file_lookup_order():
    """Config folder first (where tools/build_animations.py writes, visible to a
    pipx install), then next to the package (older builds inside a clone);
    MINITOO_CLAWDMETER_ANIMATIONS=off still forces the bundled sprites."""
    valid = {"version": 1, "stage": [55, 37], "animations": {"blink": {
        "w": 1, "h": 1, "ox": 0, "oy": 0, "holds": [100], "palette": [[0, 0, 0], [255, 0, 0]],
        "frames": ["AQ=="]}}}
    saved = {k: os.environ.get(k) for k in ("MINITOO_CONFIG_DIR", animations.ENV_VAR)}
    with tempfile.TemporaryDirectory() as tmp:
        cfg_dir = os.path.join(tmp, "cfg")
        package_file = os.path.join(tmp, "pkg", animations.FILE_NAME)
        os.makedirs(os.path.dirname(package_file))
        os.environ["MINITOO_CONFIG_DIR"] = cfg_dir
        os.environ.pop(animations.ENV_VAR, None)
        try:
            with mock.patch.object(animations, "PACKAGE_PATH", package_file):
                animations.use_file()
                user_file = os.path.join(cfg_dir, animations.FILE_NAME)
                assert animations.search_paths() == [user_file, package_file]
                assert animations.local_file() is None and not animations.available()
                with open(package_file, "w") as fh:
                    json.dump(valid, fh)
                assert animations.local_file() == package_file and animations.available()
                os.makedirs(cfg_dir)
                with open(user_file, "w") as fh:
                    json.dump(valid, fh)
                assert animations.local_file() == user_file
                assert animations._configured_path() == user_file  # noqa: SLF001
                os.environ[animations.ENV_VAR] = "off"
                assert animations._configured_path() is None and not animations.available()  # noqa: SLF001
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            animations.use_file()


def test_environment_variable_disables_file():
    old = os.environ.get(animations.ENV_VAR)
    os.environ[animations.ENV_VAR] = "off"
    try:
        animations.use_file()
        assert not animations.available()
        check_frames(*render.render_scene({"state": "idle"}))
    finally:
        if old is None:
            os.environ.pop(animations.ENV_VAR, None)
        else:
            os.environ[animations.ENV_VAR] = old
        animations.use_file()


def test_file_clips_when_available():
    local = animations.local_file()
    if not local:
        print("SKIP file clips (no local clawd_animations.json)")
        return
    with source(local):
        assert animations.available()
        frames, ms = render.render_scene({"state": "working", "usage": USAGE, "counts": {"working": 1}})
        assert len(frames) >= 2 and ms < 200  # the typing loop
        frames, ms = render.render_scene({"state": "waiting", "usage": USAGE})
        assert len(frames) == 2


# ---------------------------------------------------------------------------
# size budget
# ---------------------------------------------------------------------------
def test_payload_size_matches_protocol_encoding():
    scene = {"state": "working", "counts": {"working": 2}, "usage": USAGE}
    frames, ms = render.render_scene(scene)
    expected = len(protocol.encode_payload([protocol.encode_jpeg(f) for f in frames], ms))
    assert render.payload_size(scene) == expected


def test_animated_scenes_stay_under_budget():
    for name, path in modes():
        with source(path):
            worst = 0
            for scene in sample_scenes():
                frames, _ = render.render_scene(scene)
                size = render.payload_size(scene)
                if len(frames) > 1:
                    assert size <= render.BUDGET, (name, scene, size)
                    worst = max(worst, size)
                else:
                    assert size <= 8000, (name, scene, size)  # a single frame
            print(f"{name}: worst animated payload {worst} bytes")


def test_common_scenes_keep_their_animation():
    """The budget must not silently freeze the everyday screens.

    (The fallback "working" sprite is a still by design, so that one is only
    checked with the animation file.)
    """
    for name, path in modes():
        with source(path):
            working = [{"state": "working", "counts": {"working": 2, "idle": 1}, "usage": USAGE},
                       {"state": "working", "counts": {"working": 2, "idle": 1}, "usage": USAGE_OWN_RESETS},
                       {"state": "working", "counts": {"working": 1},
                        "usage": together(meters(("7D", 100, 8460), ("FABLE", 100, 8460)))},
                       {"state": "working", "counts": {"working": 1},
                        "usage": meters(("5H", 100, 285), ("7D", 100, 8460))}]
            for scene in (working if name == "file" else []) + [
                {"state": "waiting", "counts": {"waiting": 1}, "attention": "Permission needed!", "usage": USAGE},
                {"state": "waiting", "counts": {"waiting": 2}, "attention": "Question for you", "usage": USAGE},
                {"state": "idle", "counts": {"idle": 1}, "usage": USAGE},
                {"state": "sleep", "usage": USAGE},
            ]:
                frames, _ = render.render_scene(scene)
                assert len(frames) > 1, scene


def test_over_budget_scenes_are_thinned():
    old = render.BUDGET
    render.BUDGET = 1
    try:
        for _, path in modes():
            with source(path):
                frames, ms = render.render_scene({"state": "waiting", "usage": USAGE})
                assert len(frames) == 1 and ms == render.STATIC_MS
    finally:
        render.BUDGET = old


def test_thin_keeps_loop_length():
    frames = [Image.new("RGB", (160, 128), (i, i, i)) for i in range(3)]
    thinned, ms = render._thin(frames, 80)
    assert len(thinned) == 2 and ms == 120


# ---------------------------------------------------------------------------
# helpers and previews
# ---------------------------------------------------------------------------
def test_format_reset():
    cases = {None: None, 0: "0m", 5: "5m", 45: "45m", 59: "59m", 60: "1h", 120: "2h", 135: "2h15",
             300: "5h", 1080: "18h", 1439: "23h59", 1440: "1d", 4320: "3d", 4680: "3d6h", 4560: "3d4h",
             10080: "7d", -3: "0m", 44.2: "45m"}
    for minutes, text in cases.items():
        assert render.format_reset(minutes) == text, (minutes, render.format_reset(minutes))


def test_gauge_color_thresholds():
    assert render.gauge_color(0) == render.GREEN
    assert render.gauge_color(49.9) == render.GREEN
    assert render.gauge_color(50) == render.AMBER
    assert render.gauge_color(74.9) == render.AMBER
    assert render.gauge_color(75) == render.ORANGE
    assert render.gauge_color(89.9) == render.ORANGE
    assert render.gauge_color(90) == render.RED
    assert render.gauge_color(120) == render.RED


def test_save_preview_png_and_gif():
    scene = {"state": "waiting", "attention": "Permission needed!", "usage": USAGE}
    frames, ms = render.render_scene(scene)
    with tempfile.TemporaryDirectory() as tmp:
        png = render.save_preview(scene, os.path.join(tmp, "a.png"))
        assert png.endswith("a.png")
        with Image.open(png) as im:
            assert im.size == (640, 512)
        gif = render.save_preview(scene, os.path.join(tmp, "sub", "a.gif"), scale=2)
        with Image.open(gif) as im:
            assert im.size == (320, 256)
            assert getattr(im, "n_frames", 1) == len(frames)
        jpg = render.save_preview(scene, os.path.join(tmp, "b.png"), scale=1, jpeg=True)
        with Image.open(jpg) as im:
            assert im.size == (160, 128)


def test_attention_text_is_drawn_large_when_it_fits():
    for text in ("Waiting for you!", "Question for you", "MCP request!"):
        lines, scale, _ = render._fit_lines(text.upper(), 148, 56)
        assert scale == (3, 3) and len(lines) <= 2, (text, lines, scale)
    lines, scale, _ = render._fit_lines("PERMISSION NEEDED!", 148, 56)
    assert font_height(scale) >= 14 and len(lines) == 2


def font_height(scale):
    from minitoo_clawdmeter import font

    return font.text_height(scale)


def test_font_normalize():
    from minitoo_clawdmeter import font

    assert font.normalize("¡Permiso necesário!") == "!PERMISO NECESARIO!"
    assert font.normalize("  tabs\tand\nnewlines ") == "TABS AND NEWLINES"
    assert font.normalize("emoji 🙂 gone") == "EMOJI GONE"
    assert math.isclose(font.text_width("AB", 2), (5 + 1 + 5) * 2)


if __name__ == "__main__":
    tests = [(name, fn) for name, fn in sorted(globals().items()) if name.startswith("test_") and callable(fn)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"ok   {name}")
        except Exception as exc:  # noqa: BLE001 - report every failure
            failed += 1
            print(f"FAIL {name}: {type(exc).__name__}: {exc}")
    print(f"{len(tests) - failed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
