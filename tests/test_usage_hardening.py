"""Usage meters, hardened: redirects refused, unusable tokens, controlled error
messages, the 31-day countdown cap, the meter cap, labels as drawn (dedupe,
control characters), the shared-reset decision and the CLI reset flags.

No network (sockets are disabled for the whole module; HTTPS is a fake
connection class), no device, temporary MINITOO_CONFIG_DIR.

Run with ``python3 -m unittest discover -s tests``.
"""

import http.client
import io
import json
import os
import re
import socket
import sys
import unittest
import urllib.request
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from minitoo_clawdmeter import config, meters, render, sync, usage  # noqa: E402
from test_usage_edge_cases import FAKE_TOKEN, NOW, TempDirCase, _layout_boxes, _limit, _meters  # noqa: E402

MAX_MIN = config.MAX_RESET_MIN
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _no_network(*args, **kwargs):
    raise OSError("network disabled in tests")


def setUpModule():
    global _net_patches
    _net_patches = [mock.patch.object(socket, "create_connection", _no_network),
                    mock.patch.object(socket.socket, "connect", _no_network)]
    for p in _net_patches:
        p.start()


def tearDownModule():
    for p in _net_patches:
        p.stop()


# ---------------------------------------------------------------------------
# a fake HTTPS server, below urllib: api.anthropic.com always redirects
# ---------------------------------------------------------------------------
class _Sock:
    def __init__(self, data):
        self.data = data

    def makefile(self, *args, **kwargs):
        return io.BytesIO(self.data)

    def close(self):
        pass


class FakeHTTPS:
    """Stands in for http.client.HTTPSConnection. api.anthropic.com answers
    every request with ``code`` and a Location on another host; that other
    host answers 200. Every request is logged as (host, method, headers)."""

    debuglevel = 0
    _http_vsn = 11
    code = 302
    log = []

    def __init__(self, host, timeout=None, **kwargs):
        self.host, self.sock = host, None

    def set_debuglevel(self, level):
        pass

    def set_tunnel(self, *args, **kwargs):
        pass

    def request(self, method, url, body=None, headers=None, **kwargs):
        FakeHTTPS.log.append((self.host, method, dict(headers or {})))

    def getresponse(self):
        if self.host == "api.anthropic.com":
            raw = b"HTTP/1.1 %d Moved\r\nLocation: https://evil.example/steal\r\nContent-Length: 0\r\n\r\n" % self.code
        else:
            raw = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"
        resp = http.client.HTTPResponse(_Sock(raw))
        resp.begin()
        return resp

    def close(self):
        pass


class RedirectTest(TempDirCase):
    def setUp(self):
        super().setUp()
        FakeHTTPS.log = []
        FakeHTTPS.code = 302
        for p in (mock.patch.object(http.client, "HTTPSConnection", FakeHTTPS),
                  mock.patch.object(urllib.request, "getproxies", lambda: {}),
                  mock.patch.object(usage, "get_token", return_value=FAKE_TOKEN)):
            p.start()
            self.addCleanup(p.stop)

    def hosts(self):
        return [host for host, _, _ in FakeHTTPS.log]

    def test_control_the_stock_opener_would_leak_the_token(self):
        """Why the opener matters: urllib's default one follows the redirect
        with the Authorization header."""
        req = usage._authorized(usage.USAGE_URL)
        urllib.request.build_opener().open(req, timeout=5).close()
        self.assertEqual(self.hosts(), ["api.anthropic.com", "evil.example"])
        self.assertEqual(FakeHTTPS.log[1][2].get("Authorization"), "Bearer " + FAKE_TOKEN)

    def test_both_requests_refuse_redirects(self):
        for code in (301, 302, 303, 307, 308):
            FakeHTTPS.code = code
            FakeHTTPS.log = []
            with self.assertRaises(usage.UsageError) as ctx:
                usage.fetch_usage_json()
            self.assertIn("redirected (HTTP %d), not followed" % code, str(ctx.exception))
            with self.assertRaises(usage.UsageError) as ctx:
                usage.fetch_headers()
            self.assertIn("redirected (HTTP %d), not followed" % code, str(ctx.exception))
            self.assertEqual(self.hosts(), ["api.anthropic.com"] * 2, code)
            self.assertNotIn("FAKE-TOKEN", str(ctx.exception))

    def test_a_redirect_is_a_bad_answer(self):
        """The endpoint redirecting counts as a bad answer (the header probe is
        tried, and refuses its redirect too); nothing reaches the other host."""
        os.environ["MINITOO_USAGE"] = "1"
        self.assertIsNone(usage.get_usage(now=NOW))
        self.assertEqual([(h, m) for h, m, _ in FakeHTTPS.log],
                         [("api.anthropic.com", "GET"), ("api.anthropic.com", "POST")])
        error = usage.read_cache()["error"]
        self.assertIn("usage endpoint redirected (HTTP 302), not followed", error)
        self.assertIn("header fallback: usage API redirected (HTTP 302), not followed", error)
        self.assertNotIn("FAKE-TOKEN", self.files_text())


# ---------------------------------------------------------------------------
# token checks and controlled messages
# ---------------------------------------------------------------------------
class TokenTest(TempDirCase):
    def test_usable_token(self):
        for raw, expected in ((FAKE_TOKEN, FAKE_TOKEN), (FAKE_TOKEN + "\n", FAKE_TOKEN),
                              ("  " + FAKE_TOKEN + "\r\n", FAKE_TOKEN),
                              (FAKE_TOKEN + "\r\nX-Injected: 1", None), ("abc\ndef", None), ("abc def", None),
                              ("abc\x00def", None), ("abcñ", None), ("", None), ("\n", None), (None, None),
                              (42, None)):
            self.assertEqual(usage._usable_token(raw), expected, repr(raw))

    @unittest.skipIf(sys.platform == "win32", "no Keychain on Windows (see test_windows.py)")
    def test_token_sources_are_checked(self):
        creds = os.path.join(self.tmp, "creds.json")

        class Keychain:
            returncode = 0
            stdout = json.dumps({"claudeAiOauth": {"accessToken": "from-keychain"}})

        with mock.patch.object(usage, "CREDENTIALS_FILE", creds), \
                mock.patch.object(usage.subprocess, "run", return_value=Keychain()):
            for stored, expected in ((FAKE_TOKEN + "\n", FAKE_TOKEN), ("bad\ntoken", "from-keychain")):
                with open(creds, "w") as fh:
                    json.dump({"claudeAiOauth": {"accessToken": stored}}, fh)
                self.assertEqual(usage.get_token(), expected)

    def test_a_broken_token_sends_nothing(self):
        sent = []
        with mock.patch.object(usage, "get_token", return_value=FAKE_TOKEN + "\r\nX-Injected: 1"), \
                mock.patch.object(usage, "_urlopen", lambda req, timeout: sent.append(req)):
            for fetch in (usage.fetch_usage_json, usage.fetch_headers):
                with self.assertRaises(usage.NoToken):
                    fetch()
        self.assertEqual(sent, [])

    def test_foreign_exception_messages_are_withheld(self):
        def leaky():
            raise ValueError("Invalid header value b'Bearer %s'" % FAKE_TOKEN)

        os.environ["MINITOO_USAGE"] = "1"
        usage.get_usage(now=NOW, fetch=leaky)
        self.assertEqual(usage.read_cache()["error"], "unexpected ValueError while fetching usage (details withheld)")
        for argv in (["status"], ["status", "--json"]):
            code, out, err = self.run_cli(*argv)
            self.assertNotIn("FAKE-TOKEN", out + err)
        self.assertNotIn("FAKE-TOKEN", self.files_text())


# ---------------------------------------------------------------------------
# countdown cap (31 days)
# ---------------------------------------------------------------------------
class ResetCapTest(TempDirCase):
    def test_far_resets_are_unknown(self):
        raw = usage.parse_usage_json({"limits": [
            _limit(10, "Edge", reset=NOW + MAX_MIN * 60), _limit(11, "Beyond", reset=NOW + MAX_MIN * 60 + 60),
            _limit(12, "Huge", reset=1e308), _limit(13, "Year", reset="9999-12-31T23:59:59Z")]})
        out = usage.summarize(raw, now=NOW)
        self.assertEqual([(m["label"], m["reset_min"]) for m in out],
                         [("EDGE", MAX_MIN), ("BEYOND", None), ("HUGE", None), ("YEAR", None)])
        self.assertEqual(sync.quantize_usage(_meters(("FABLE", 5, MAX_MIN + 1)))[0]["reset_min"], None)
        self.assertEqual(sync.quantize_usage(_meters(("FABLE", 5, MAX_MIN)))[0]["reset_min"], MAX_MIN)

    def test_render_ignores_absurd_countdowns(self):
        boxes = _layout_boxes({"state": "idle", "usage": _meters(("7D", 40, 10 ** 9), ("FABLE", 50, 10 ** 12))})
        self.assertEqual([t for k, t, _ in boxes if k == "text" and "d" in t], [])

    def test_longest_countdowns_never_reach_the_other_column(self):
        longest = 30 * 1440 + 23 * 60  # "30d23h", the widest text below the cap
        for usage_list in (_meters(("5H", 100, longest), ("7D", 100, longest - 600)),
                           sync.quantize_usage(_meters(("5H", 100, longest), ("7D", 100, longest - 600)))):
            boxes = _layout_boxes({"state": "working", "counts": {"working": 99}, "usage": usage_list})
            texts = [(t, b) for k, t, b in boxes if k == "text"]
            self.assertTrue(any(t.startswith("30d") for t, _ in texts), texts)
            for kind, text, b in boxes:
                self.assertTrue(b[0] >= 0 and b[2] <= 160, (text, b))
                if kind == "text" and b[0] < 80:      # left column
                    self.assertLessEqual(b[2], 88, (text, b))

    def test_meter_flag_cap(self):
        out_path = os.path.join(self.tmp, "x.png")
        for bad in ("FABLE:50:%d" % (MAX_MIN + 1), "FABLE:50:99999999"):
            code, _, err = self.run_cli("preview", "idle", "--meter", bad, "-o", out_path)
            self.assertEqual(code, 2, err)
            self.assertIn("--meter", err)
        self.assertFalse(os.path.exists(out_path))
        code, _, err = self.run_cli("preview", "idle", "--meter", "FABLE:50:%d" % MAX_MIN, "-o", out_path)
        self.assertEqual(code, 0, err)


# ---------------------------------------------------------------------------
# meter cap, labels
# ---------------------------------------------------------------------------
class ParserTest(TempDirCase):
    def test_at_most_kept_meters_the_fullest(self):
        data = {"limits": [_limit(10 + i, "M%02d" % i) for i in range(20)] + [_limit(5, None, kind="weekly_all")],
                "five_hour": {"utilization": 99, "resets_at": NOW + 600}}
        raw = usage.parse_usage_json(data)
        self.assertEqual(len(raw), usage.KEPT_METERS)
        self.assertEqual([m["label"] for m in raw], ["5H"] + ["M%02d" % i for i in range(13, 20)])
        quantized = sync.quantize_usage(usage.summarize(raw, now=NOW))
        self.assertLessEqual(len(sync.signature({"usage": quantized})), 1000)

    def test_cap_keeps_what_the_screen_would_paint(self):
        """Ties are broken like the screen does (canonical first), so the cap
        never drops the meter render would have painted."""
        data = {"limits": [_limit(50.4, "M%02d" % i) for i in range(10)] + [_limit(49.6, None, kind="weekly_all")]}
        raw = usage.parse_usage_json(data)
        self.assertEqual(raw[0]["label"], "7D")
        self.assertEqual([m.label for m in render._meters_from(sync.quantize_usage(usage.summarize(raw, now=NOW)))],
                         ["7D", "M00"])

    def test_labels_that_read_the_same_are_one_meter(self):
        data = {"five_hour": {"utilization": 20, "resets_at": NOW + 600}, "limits": [
            _limit(40, None, kind="weekly_all"), _limit(45, None, kind="weekly_all"),
            _limit(30, "Fáble"), _limit(60, "Fable"), _limit(10, "  FABLE\t"),
            _limit(90, "7d"), _limit(95, "5H"), _limit(70, "Opus")]}
        raw = usage.parse_usage_json(data)
        self.assertEqual([(m["label"], m["pct"]) for m in raw],
                         [("5H", 20.0), ("7D", 45.0), ("FABLE", 60.0), ("OPUS", 70.0)])

    def test_labels_are_what_the_screen_draws(self):
        data = {"limits": [
            _limit(10, "Fa\x00b\x1bl\x7fe​"),
            _limit(11, "\U0001F642"),                                                      # emoji only: skipped
            {"kind": "weekly_scoped", "percent": 12, "resets_at": NOW + 600,
             "scope": {"model": {"display_name": "克劳德", "id": "claude-x"}}},              # falls back to the id
            _limit(13, "Sonnet 4.5 (new)")]}
        raw = usage.parse_usage_json(data)
        self.assertEqual([m["label"] for m in raw], ["FABLE", "CLAUDE-X", "SONNET 4.5 (NEW)"])

    def test_no_control_characters_reach_the_output(self):
        os.environ["MINITOO_USAGE"] = "1"
        evil = [{"label": "FA\x1b[2J\x07BLE\r\n", "pct": 50, "reset_at": NOW + 600}]  # e.g. an old cache
        usage.get_usage(fetch=lambda: (evil, "test"))
        meters_now = usage.cached_summary(usage.read_cache(), max_age=None)
        self.assertEqual([m["label"] for m in meters_now], ["FA2JBLE"])
        code, out, err = self.run_cli("status")
        self.assertEqual(code, 0, err)
        self.assertIsNone(CONTROL.search(out.replace("\n", "")), repr(out))

    def test_undrawable_labels_stay_out_of_the_signature(self):
        with_emoji = sync.quantize_usage(_meters(("7D", 40, 3000), ("\U0001F642", 99, 30), ("FABLE", 50, 3000)))
        without = sync.quantize_usage(_meters(("7D", 40, 3000), ("FABLE", 50, 3000)))
        self.assertEqual(sync.signature({"usage": with_emoji}), sync.signature({"usage": without}))
        self.assertIsNone(sync.quantize_usage(_meters(("\U0001F642", 99, 30), ("克劳德", 50, 30))))

    def test_huge_numbers_are_ignored(self):
        self.assertIsNone(meters.number(10 ** 400))
        scene = {"state": "idle", "usage": [{"label": "7D", "pct": 10 ** 400, "reset_min": 10 ** 400},
                                            {"label": "FABLE", "pct": 5, "reset_min": 10 ** 400}]}
        frames, _ = render.render_scene(scene)
        self.assertEqual(frames[0].size, (160, 128))
        self.assertEqual(sync.quantize_usage(scene["usage"]), [{"label": "FABLE", "pct": 5, "reset_min": None}])


# ---------------------------------------------------------------------------
# the shared-reset decision
# ---------------------------------------------------------------------------
def _shared(usage_list):
    return render._shared_reset(render._meters_from(sync.quantize_usage(usage_list))) is not None


class SharedResetTest(TempDirCase):
    def test_judged_on_exact_times_not_rounded_ones(self):
        self.assertFalse(_shared(_meters(("5H", 44, 29), ("FABLE", 52, 35))))      # 6 min: 30 / 35 once rounded
        self.assertFalse(_shared(_meters(("5H", 44, 30), ("FABLE", 52, 35.5))))
        self.assertTrue(_shared(_meters(("5H", 44, 30), ("FABLE", 52, 35))))
        self.assertFalse(_shared(_meters(("7D", 44, 61), ("FABLE", 52, 67))))       # both "1h15", yet 6 min apart

    def test_three_meters_four_minutes_apart(self):
        """Only the painted pair is judged: neighbours 4 min apart share, the
        outer two (8 min) do not, and the meter left out has no countdown."""
        cases = (((90, 80, 10), ["5H", "7D"], True),
                 ((10, 80, 90), ["7D", "FABLE"], True),
                 ((90, 10, 80), ["5H", "FABLE"], False))
        for pcts, painted, shared in cases:
            usage_list = _meters(("5H", pcts[0], 30), ("7D", pcts[1], 34), ("FABLE", pcts[2], 38))
            q = sync.quantize_usage(usage_list)
            self.assertEqual([m.label for m in render._meters_from(q)], painted)
            self.assertEqual(_shared(usage_list), shared, pcts)
            for meter in q:
                if meter["label"] not in painted:
                    self.assertIsNone(meter["reset_min"])
                    self.assertNotIn("shared_reset", meter)


# ---------------------------------------------------------------------------
# CLI reset flags and labels
# ---------------------------------------------------------------------------
class ResetFlagTest(TempDirCase):
    def test_reset_flags_are_checked_like_meter(self):
        for flag in ("--session-reset", "--week-reset"):
            for bad in ("-1", "-5", "abc", "3.5", str(MAX_MIN + 1)):
                code, _, err = self.run_cli("preview", "idle", "--session-pct", "10", "--week-pct", "10",
                                            flag, bad, "-o", os.path.join(self.tmp, "x.png"))
                self.assertEqual(code, 2, (flag, bad, err))
                self.assertIn(flag, err)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "x.png")))
        args = cli_parse("preview", "idle", "--session-reset", "0", "--week-reset", str(MAX_MIN))
        self.assertEqual((args.session_reset, args.week_reset), (0, MAX_MIN))

    def test_meter_label_must_be_drawable(self):
        for bad in ("\U0001F642:50", "克劳德:50:30", "\x07:50"):
            code, _, err = self.run_cli("preview", "idle", "--meter", bad)
            self.assertEqual(code, 2, (bad, err))
            self.assertIn("--meter", err)
            self.assertIn("nothing the screen can draw", err)
        args = cli_parse("preview", "idle", "--meter", "fáble 4.5:52:30")
        self.assertEqual(args.meter, [{"label": "FABLE 4.5", "pct": 52.0, "reset_min": 30}])


def cli_parse(*argv):
    from minitoo_clawdmeter import cli
    return cli.build_parser().parse_args(list(argv))


if __name__ == "__main__":
    unittest.main()
