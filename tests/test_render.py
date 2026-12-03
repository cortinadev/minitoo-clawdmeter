"""Tests for the 160x128 screens (render.py + animations.py).

Run with ``python3 -m pytest tests/test_render.py`` or directly with
``python3 tests/test_render.py``. Every check runs with the static fallback
sprites (what a fresh clone has) and, when the git-ignored local animation
file exists, with it too.
"""

import contextlib
import io
import json
import math
import os
import sys
import tempfile

from PIL import Image

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from minitoo_clawdmeter import animations, protocol, render  # noqa: E402

USAGE = {"session_pct": 42, "session_reset_min": 130, "week_pct": 18, "week_reset_min": 4560}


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
    if os.path.exists(animations.DEFAULT_PATH):
        out.append(("file", animations.DEFAULT_PATH))
    return out


def sample_scenes():
    attention = ["Permission needed!", "Waiting for you!", "Question for you", "Needs attention",
                 "MCP request!", None, "", "x" * 20]
    usages = [USAGE, None, {"session_pct": 100, "session_reset_min": 300, "week_pct": 100, "week_reset_min": 10080},
              {"session_pct": None, "week_pct": 54, "week_reset_min": 2880},
              {"session_pct": 7, "session_reset_min": None, "week_pct": None}]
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
         "usage": {"session_pct": None, "session_reset_min": None, "week_pct": None, "week_reset_min": None}},
        {"state": "sleep", "usage": {"session_pct": 12.6}},
        {"state": "error", "usage": {"week_reset_min": 90}},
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
        {"state": "idle", "usage": {"session_pct": float("nan"), "week_pct": float("inf")}},
        {"state": "idle", "usage": {"session_pct": -20, "session_reset_min": -5, "week_pct": 250,
                                    "week_reset_min": 10 ** 7}},
        {"state": "idle", "usage": {"session_pct": True, "week_pct": "57"}},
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
    """A usage dict with only None numbers looks exactly like no usage."""
    empty = {"session_pct": None, "session_reset_min": 30, "week_pct": None, "week_reset_min": 600}
    for _, path in modes():
        with source(path):
            a, _ = render.render_scene({"state": "idle", "counts": {"idle": 1}, "usage": empty})
            b, _ = render.render_scene({"state": "idle", "counts": {"idle": 1}, "usage": None})
            assert [f.tobytes() for f in a] == [f.tobytes() for f in b]
            c, _ = render.render_scene({"state": "idle", "counts": {"idle": 1}, "usage": USAGE})
            assert c[0].tobytes() != a[0].tobytes()


def test_deterministic():
    scene = {"state": "working", "counts": {"working": 2}, "usage": USAGE}
    for _, path in modes():
        with source(path):
            a, ms_a = render.render_scene(scene)
            b, ms_b = render.render_scene(dict(scene))
            assert ms_a == ms_b and [f.tobytes() for f in a] == [f.tobytes() for f in b]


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
    if not os.path.exists(animations.DEFAULT_PATH):
        print("SKIP file clips (no local clawd_animations.json)")
        return
    with source(animations.DEFAULT_PATH):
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
                       {"state": "working", "counts": {"working": 1}, "usage": {
                           "session_pct": 100, "session_reset_min": 285, "week_pct": 100, "week_reset_min": 8460}}]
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
