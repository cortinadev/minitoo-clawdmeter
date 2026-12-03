"""usage.py with simulated responses: no network, no real token."""

import io
import json
import math
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
from email.message import Message
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from minitoo_clawdmeter import usage  # noqa: E402

FAKE_TOKEN = "sk-ant-oat01-FAKE-TOKEN-must-never-leak"
NOW = 1_800_000_000.0

# /api/oauth/usage as answered on 2026-12-03 (account without a 5 h window),
# with a few of the many null fields it also carries.
REAL_JSON = {
    "five_hour": None,
    "seven_day": {"utilization": 44.0, "utilization_precise": 43.8,
                  "resets_at": "2026-12-05T11:00:00.349488+00:00", "used_dollars": None},
    "seven_day_opus": None,
    "seven_day_oauth_apps": None,
    "extra_usage": None,
    "limits": [
        {"kind": "weekly_all", "group": "weekly", "percent": 44, "severity": "normal",
         "resets_at": "2026-12-05T11:00:00.349488+00:00", "scope": None, "is_active": False,
         "percent_precise": 43.8},
        {"kind": "weekly_scoped", "group": "weekly", "percent": 52, "severity": "normal",
         "resets_at": "2026-12-05T11:00:00.349663+00:00",
         "scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None},
         "is_active": True, "percent_precise": 51.3},
    ],
}
REAL_RESET = 1796468400.349488           # 2026-12-05T11:00:00.349488Z
REAL_NOW = 1796468400.0 - (2 * 86400 + 3 * 3600) + 30   # 2d 2h59m30s before the reset

# Rate-limit headers of a real probe on 2026-12-03 (account without a 5 h window).
REAL_7D_ONLY = {
    "anthropic-ratelimit-unified-overage-status": "rejected",
    "anthropic-ratelimit-unified-representative-claim": "seven_day",
    "anthropic-ratelimit-unified-reset": str(int(NOW + 2 * 86400 + 600)),
    "anthropic-ratelimit-unified-7d-reset": str(int(NOW + 2 * 86400 + 600)),
    "anthropic-ratelimit-unified-7d-status": "allowed",
    "anthropic-ratelimit-unified-fallback-percentage": "0.5",
    "anthropic-ratelimit-unified-overage-disabled-reason": "org_level_disabled",
    "anthropic-ratelimit-unified-7d-utilization": "0.42",
    "anthropic-ratelimit-unified-status": "allowed",
}

BOTH_WINDOWS = {
    "anthropic-ratelimit-unified-5h-utilization": "0.735",
    "anthropic-ratelimit-unified-5h-reset": str(int(NOW + 90 * 60 + 30)),
    "anthropic-ratelimit-unified-5h-status": "allowed",
    "anthropic-ratelimit-unified-7d-utilization": "0.2",
    "anthropic-ratelimit-unified-7d-reset": str(int(NOW + 5 * 86400)),
    "anthropic-ratelimit-unified-representative-claim": "five_hour",
}


def _headers(d):
    msg = Message()
    for k, v in d.items():
        msg[k] = v
    return msg


def _labels(meters):
    return [m["label"] for m in meters or []]


def _rounded(meters):
    """Scene meters with reset_min rounded up to whole minutes (as status shows
    them): summarize gives exact minutes, quantize_usage rounds them later."""
    return [dict(m, reset_min=None if m["reset_min"] is None else math.ceil(m["reset_min"])) for m in meters]


def _limit(pct, scope=None, kind="weekly_scoped", reset="2026-12-05T11:00:00+00:00"):
    return {"kind": kind, "group": "weekly", "percent": pct, "resets_at": reset, "scope": scope}


def _model(name=None, model_id=None):
    return {"model": {"id": model_id, "display_name": name}, "surface": None}


class UsageCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="minitoo-usage-")
        self._saved_env = {k: v for k, v in os.environ.items() if k.startswith("MINITOO_")}
        for key in self._saved_env:
            del os.environ[key]
        os.environ["MINITOO_CONFIG_DIR"] = self.tmp
        self.fetches = 0

    def tearDown(self):
        for key in [k for k in os.environ if k.startswith("MINITOO_")]:
            del os.environ[key]
        os.environ.update(self._saved_env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def fetcher(self, result, source="test"):
        """A get_usage(fetch=...) stand-in: raw meters, headers or an exception."""
        def fetch():
            self.fetches += 1
            if isinstance(result, Exception):
                raise result
            if isinstance(result, dict):  # rate-limit headers
                return usage.parse_headers(result), source
            return result, source
        return fetch

    def assertNoTokenOnDisk(self):
        for dirpath, _, files in os.walk(self.tmp):
            for name in files:
                with open(os.path.join(dirpath, name), errors="replace") as fh:
                    self.assertNotIn("FAKE-TOKEN", fh.read(), name)


# ---------------------------------------------------------------------------
# source 1: the usage endpoint
# ---------------------------------------------------------------------------
class ParseJsonTest(UsageCase):
    def test_real_response(self):
        raw = usage.parse_usage_json(REAL_JSON)
        self.assertEqual(raw, [
            {"label": "7D", "pct": 43.8, "reset_at": REAL_RESET},
            {"label": "FABLE", "pct": 51.3, "reset_at": 1796468400.349663},
        ])
        out = usage.summarize(raw, now=REAL_NOW)
        self.assertEqual(_rounded(out), [
            {"label": "7D", "pct": 43.8, "reset_min": 3060},
            {"label": "FABLE", "pct": 51.3, "reset_min": 3060},
        ])
        self.assertAlmostEqual(out[0]["reset_min"], (REAL_RESET - REAL_NOW) / 60.0)  # exact, not rounded

    def test_limits_absent_uses_five_hour_and_seven_day(self):
        data = {"five_hour": {"utilization": 73.0, "utilization_precise": 73.5,
                              "resets_at": "2027-01-15T08:00:00Z"},
                "seven_day": {"utilization": 20.0, "resets_at": "2027-01-20T08:00:00+00:00"}}
        raw = usage.parse_usage_json(data)
        self.assertEqual(_labels(raw), ["5H", "7D"])
        self.assertEqual([m["pct"] for m in raw], [73.5, 20.0])  # precise value wins
        self.assertEqual(raw[0]["reset_at"], 1800000000.0)

    def test_nulls_and_empty(self):
        for data in ({"five_hour": None, "seven_day": None, "limits": None},
                     {"five_hour": None, "seven_day": None, "limits": []},
                     {}, {"limits": "soon"}, {"seven_day": "44%"}, {"seven_day": {"utilization": None}},
                     None, [], "nope", 42):
            self.assertEqual(usage.parse_usage_json(data), [], data)

    def test_weekly_all_beats_seven_day_and_seven_day_fills_in(self):
        data = dict(REAL_JSON, seven_day={"utilization": 99.0})
        self.assertEqual(usage.parse_usage_json(data)[0]["pct"], 43.8)
        only_scoped = dict(REAL_JSON, limits=[REAL_JSON["limits"][1]])
        raw = usage.parse_usage_json(only_scoped)
        self.assertEqual(_labels(raw), ["7D", "FABLE"])
        self.assertEqual(raw[0]["pct"], 43.8)  # from seven_day

    def test_session_window_comes_first(self):
        data = dict(REAL_JSON, five_hour={"utilization": 12, "resets_at": "2026-12-03T15:00:00+00:00"})
        self.assertEqual(_labels(usage.parse_usage_json(data)), ["5H", "7D", "FABLE"])

    def test_unknown_kinds(self):
        data = {"limits": [
            _limit(10, kind="weekly_all", scope=None),
            _limit(80, kind="mystery_unscoped"),                          # no scope: ignored
            _limit(70, kind="five_hour_something", scope=None),          # no scope: ignored
            _limit(30, kind="new_kind", scope=_model("Opus")),            # scope name: kept
            _limit(40, scope={"model": None, "surface": "claude_code"}),  # surface as name
            _limit(50, scope=_model(model_id="claude-x")),                # id when no display name
            _limit(60, scope=_model()),                                   # no usable name: ignored
            _limit(65, scope={"model": {"display_name": "   "}}),         # blank name: ignored
            _limit(None, scope=_model("Nopct")),                          # no percent: ignored
            _limit(True, scope=_model("Bool")),                           # bool percent: ignored
            _limit(float("nan"), scope=_model("Nan")),                    # NaN: ignored
            _limit("45", scope=_model("Text")),                           # numeric string: kept
            "junk", None, 7, ["x"],
        ]}
        raw = usage.parse_usage_json(data)
        self.assertEqual(_labels(raw), ["7D", "OPUS", "CLAUDE_CODE", "CLAUDE-X", "TEXT"])
        self.assertEqual(raw[-1]["pct"], 45.0)

    def test_labels_are_capitals_not_cut_mid_word(self):
        """Only render decides the visible cut (by whole words, to the pixels
        it has); the parser just normalises and caps runaway names."""
        raw = usage.parse_usage_json({"limits": [
            _limit(5, scope=_model("  claude \t super  long model name ")),
            _limit(6, scope=_model("x" * 10000))]})
        self.assertEqual(raw[0]["label"], "CLAUDE SUPER LONG MODEL NAME")
        self.assertEqual(raw[1]["label"], "X" * usage.MAX_LABEL)

    def test_same_label_twice_keeps_the_fullest(self):
        raw = usage.parse_usage_json({"limits": [
            _limit(20, scope=_model("Fable")), _limit(70, scope=_model("FABLE")), _limit(40, scope=_model("fable"))]})
        self.assertEqual(raw, [{"label": "FABLE", "pct": 70.0, "reset_at": 1796468400.0}])

    def test_resets_at_formats(self):
        cases = [
            ("2026-12-05T11:00:00Z", 1796468400.0),
            ("2026-12-05T11:00:00.123456789+00:00", 1796468400.123456),  # nanoseconds
            ("2026-12-05T12:00:00+01:00", 1796468400.0),
            ("2026-12-05T11:00:00", 1796468400.0),                        # naive = UTC
            (1796468400, 1796468400.0),
            ("1796468400", 1796468400.0),
            ("tomorrow", None), ("", None), (None, None), ({}, None), (-5, None), (True, None),
        ]
        for value, expected in cases:
            raw = usage.parse_usage_json({"limits": [_limit(10, kind="weekly_all", reset=value)]})
            if expected is None:
                self.assertIsNone(raw[0]["reset_at"], value)
            else:
                self.assertAlmostEqual(raw[0]["reset_at"], expected, places=5, msg=value)

    def test_negative_percent_is_zero(self):
        self.assertEqual(usage.parse_usage_json({"limits": [_limit(-3, kind="weekly_all")]})[0]["pct"], 0.0)


# ---------------------------------------------------------------------------
# source 2: rate-limit headers
# ---------------------------------------------------------------------------
class ParseHeadersTest(UsageCase):
    def test_real_shape_7d_only(self):
        raw = usage.parse_headers(REAL_7D_ONLY)
        self.assertEqual(_labels(raw), ["7D"])
        self.assertAlmostEqual(raw[0]["pct"], 42.0)
        self.assertEqual(raw[0]["reset_at"], NOW + 2 * 86400 + 600)
        self.assertEqual(usage.summarize(raw, now=NOW), [{"label": "7D", "pct": 42.0, "reset_min": 2 * 1440 + 10}])

    def test_both_windows(self):
        out = usage.summarize(usage.parse_headers(BOTH_WINDOWS), now=NOW)
        self.assertEqual(_labels(out), ["5H", "7D"])
        self.assertAlmostEqual(out[0]["pct"], 73.5)
        self.assertAlmostEqual(out[0]["reset_min"], 90.5)  # exact...
        self.assertEqual(_rounded(out)[0]["reset_min"], 91)  # ...shown rounded up
        self.assertAlmostEqual(out[1]["pct"], 20.0)
        self.assertEqual(out[1]["reset_min"], 5 * 1440)

    def test_case_insensitive_and_email_message(self):
        upper = {k.upper(): v for k, v in BOTH_WINDOWS.items()}
        self.assertAlmostEqual(usage.parse_headers(upper)[0]["pct"], 73.5)
        self.assertAlmostEqual(usage.parse_headers(_headers(BOTH_WINDOWS))[0]["pct"], 73.5)

    def test_representative_claim_fallback(self):
        raw = usage.parse_headers({
            "anthropic-ratelimit-unified-representative-claim": "five_hour",
            "anthropic-ratelimit-unified-utilization": "0.5",
            "anthropic-ratelimit-unified-reset": str(int(NOW + 600)),
        })
        self.assertEqual(raw, [{"label": "5H", "pct": 50.0, "reset_at": NOW + 600}])

    def test_garbage_values(self):
        self.assertEqual(usage.parse_headers({"anthropic-ratelimit-unified-7d-utilization": "nan",
                                              "anthropic-ratelimit-unified-5h-utilization": "lots"}), [])

    def test_window_rolled_over_is_unknown(self):
        out = usage.summarize(usage.parse_headers(BOTH_WINDOWS), now=NOW + 2 * 3600)
        self.assertEqual(_labels(out), ["7D"])
        self.assertAlmostEqual(out[0]["pct"], 20.0)


class SummarizeTest(UsageCase):
    def test_garbage_meters_are_skipped(self):
        meters = [{"label": "7D", "pct": 10, "reset_at": None}, {"label": "", "pct": 5}, {"pct": 5},
                  {"label": "X", "pct": None}, {"label": 7, "pct": 5}, "junk", None,
                  {"label": "OK", "pct": "12.5", "reset_at": "soon"}]
        self.assertEqual(usage.summarize(meters, now=NOW), [
            {"label": "7D", "pct": 10.0, "reset_min": None}, {"label": "OK", "pct": 12.5, "reset_min": None}])
        for empty in (None, [], {}, "x", [{"label": "7D", "pct": 1, "reset_at": NOW - 1}]):
            self.assertIsNone(usage.summarize(empty, now=NOW), empty)


# ---------------------------------------------------------------------------
# endpoint first, headers as fallback
# ---------------------------------------------------------------------------
class FetchMetersTest(UsageCase):
    def run_fetch(self, endpoint, headers=REAL_7D_ONLY):
        calls = []

        def fake_json():
            calls.append("json")
            if isinstance(endpoint, Exception):
                raise endpoint
            return endpoint

        def fake_headers():
            calls.append("headers")
            if isinstance(headers, Exception):
                raise headers
            return headers

        with mock.patch.object(usage, "fetch_usage_json", fake_json), \
                mock.patch.object(usage, "fetch_headers", fake_headers):
            try:
                return usage.fetch_meters(), calls
            except RuntimeError as exc:
                return exc, calls

    def test_endpoint_first(self):
        (meters, source), calls = self.run_fetch(REAL_JSON)
        self.assertEqual(calls, ["json"])
        self.assertEqual(source, usage.SOURCE_ENDPOINT)
        self.assertEqual(_labels(meters), ["7D", "FABLE"])

    def test_fallback_when_the_endpoint_answers_badly(self):
        for endpoint, reason in ((usage.UsageError("usage endpoint returned HTTP 404"), "HTTP 404"),
                                 (usage.UsageError("usage endpoint returned invalid JSON"), "invalid JSON"),
                                 ({"five_hour": None, "seven_day": None, "limits": None}, "no usage data")):
            (meters, source), calls = self.run_fetch(endpoint)
            self.assertEqual(calls, ["json", "headers"])
            self.assertEqual(_labels(meters), ["7D"])
            self.assertIn(usage.SOURCE_HEADERS, source)
            self.assertIn(reason, source)

    def test_both_failing_reports_both(self):
        exc, calls = self.run_fetch(usage.UsageError("usage endpoint returned HTTP 500"),
                                    usage.UsageError("usage API returned HTTP 529"))
        self.assertEqual(calls, ["json", "headers"])
        self.assertIn("HTTP 500", str(exc))
        self.assertIn("HTTP 529", str(exc))
        exc, _ = self.run_fetch(usage.UsageError("usage endpoint returned HTTP 500"), {"content-type": "x"})
        self.assertIn("no anthropic-ratelimit", str(exc))

    def test_no_fallback_without_token_or_network(self):
        for error in (usage.NoToken("no Claude Code OAuth token found"),
                      usage.Unreachable("usage endpoint unreachable: offline")):
            exc, calls = self.run_fetch(error)
            self.assertIs(exc, error)
            self.assertEqual(calls, ["json"])


# ---------------------------------------------------------------------------
# get_usage: cache, TTL, failures
# ---------------------------------------------------------------------------
class GetUsageTest(UsageCase):
    def test_disabled_never_fetches(self):
        os.environ["MINITOO_USAGE"] = "false"
        self.assertIsNone(usage.get_usage(fetch=self.fetcher(BOTH_WINDOWS), now=NOW))
        self.assertEqual(self.fetches, 0)
        self.assertFalse(os.path.exists(usage.cache_path()))

    def test_one_call_for_all_meters_and_ttl_cache(self):
        fetch = self.fetcher(usage.parse_usage_json(REAL_JSON), usage.SOURCE_ENDPOINT)
        out = usage.get_usage(fetch=fetch, now=REAL_NOW)
        self.assertEqual(self.fetches, 1)
        self.assertEqual(_rounded(out), [{"label": "7D", "pct": 43.8, "reset_min": 3060},
                                         {"label": "FABLE", "pct": 51.3, "reset_min": 3060}])
        cache = usage.read_cache()
        self.assertEqual(cache["version"], usage.CACHE_VERSION)
        self.assertEqual(cache["source"], usage.SOURCE_ENDPOINT)
        self.assertEqual(_labels(cache["meters"]), ["7D", "FABLE"])
        # within TTL: served from disk, minutes recomputed
        again = usage.get_usage(fetch=fetch, now=REAL_NOW + 120)
        self.assertEqual(self.fetches, 1)
        self.assertAlmostEqual(again[1]["reset_min"], out[1]["reset_min"] - 2)
        # after TTL: one more call
        usage.get_usage(fetch=fetch, now=REAL_NOW + 301)
        self.assertEqual(self.fetches, 2)

    def test_custom_ttl(self):
        os.environ["MINITOO_USAGE_TTL"] = "60"
        fetch = self.fetcher(BOTH_WINDOWS)
        usage.get_usage(fetch=fetch, now=NOW)
        usage.get_usage(fetch=fetch, now=NOW + 61)
        self.assertEqual(self.fetches, 2)

    def test_ttl_floor_of_60_seconds(self):
        """F3: usage_ttl 0 must not mean one API call per sync."""
        fetch = self.fetcher(BOTH_WINDOWS)
        for cfg in ({"usage": True, "usage_ttl": 0}, {"usage": True, "usage_ttl": 5}):
            self.fetches = 0
            try:
                os.unlink(usage.cache_path())
            except OSError:
                pass
            for dt in (0, 1, 10, 59):
                usage.get_usage(cfg, fetch=fetch, now=NOW + dt)
            self.assertEqual(self.fetches, 1, cfg)
            usage.get_usage(cfg, fetch=fetch, now=NOW + 60)
            self.assertEqual(self.fetches, 2, cfg)

    def test_failure_keeps_old_data_and_respects_ttl(self):
        usage.get_usage(fetch=self.fetcher(BOTH_WINDOWS), now=NOW)
        failing = self.fetcher(usage.Unreachable("usage endpoint unreachable: offline"))
        out = usage.get_usage(fetch=failing, now=NOW + 400)
        self.assertAlmostEqual(out[1]["pct"], 20.0)  # last good value
        cache = usage.read_cache()
        self.assertIn("offline", cache["error"])
        self.assertEqual(cache["fetched_at"], NOW)
        # a failure also waits a full TTL before the next attempt
        usage.get_usage(fetch=failing, now=NOW + 500)
        self.assertEqual(self.fetches, 2)

    def test_old_data_is_dropped(self):
        usage.get_usage(fetch=self.fetcher(REAL_7D_ONLY), now=NOW)
        failing = self.fetcher(RuntimeError("down"))
        self.assertIsNone(usage.get_usage(fetch=failing, now=NOW + usage.MAX_DATA_AGE + 1))
        # ...but status can still show it, aged
        cache = usage.read_cache()
        self.assertEqual(_labels(usage.cached_summary(cache, NOW + usage.MAX_DATA_AGE + 1, max_age=None)), ["7D"])

    def test_no_meters_is_an_error(self):
        self.assertIsNone(usage.get_usage(fetch=self.fetcher([]), now=NOW))
        self.assertIn("no usage data", usage.read_cache()["error"])

    def test_refresh_false_reads_cache_only(self):
        self.assertIsNone(usage.get_usage(fetch=self.fetcher(BOTH_WINDOWS), now=NOW, refresh=False))
        self.assertEqual(self.fetches, 0)

    def test_cache_of_an_older_version_is_replaced_at_once(self):
        with open(usage.cache_path(), "w") as fh:
            json.dump({"raw": {"session_pct": 50.0, "session_reset_at": NOW + 600, "week_pct": 20.0,
                               "week_reset_at": NOW + 86400},
                       "attempted_at": NOW, "fetched_at": NOW, "error": None}, fh)
        self.assertIsNone(usage.read_cache())
        self.assertIsNone(usage.get_usage(fetch=self.fetcher([]), now=NOW + 1, refresh=False))
        out = usage.get_usage(fetch=self.fetcher(usage.parse_usage_json(REAL_JSON)), now=REAL_NOW)
        self.assertEqual(self.fetches, 1)  # not held back by the old attempted_at
        self.assertEqual(_labels(out), ["7D", "FABLE"])
        self.assertNotIn("raw", usage.read_cache())


# ---------------------------------------------------------------------------
# the real fetch path, urlopen and token mocked: the token must never leak
# ---------------------------------------------------------------------------
class _JsonResp:
    def __init__(self, body, status=200):
        self.body, self.status = body, status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n=-1):
        return self.body if n is None or n < 0 else self.body[:n]


class _HeaderResp(_JsonResp):
    def __init__(self, headers):
        super().__init__(b"{}")
        self.headers = _headers(headers)


def _http_error(req, code, headers=None, msg="error"):
    return urllib.error.HTTPError(req.full_url, code, msg, _headers(headers or {}), io.BytesIO(b"{}"))


def _fails_with(code):
    def handler(req):
        raise _http_error(req, code)
    return handler


class FetchHttpTest(UsageCase):
    def urlopen(self, endpoint, probe=None):
        """Fake urlopen: ``endpoint`` / ``probe`` are bodies, header dicts or callables(req).

        Replaces usage._urlopen, the single place requests leave from (it is
        urlopen with redirects refused)."""
        self.requests = []

        def fake(req, timeout):
            self.requests.append(req)
            handler = endpoint if req.full_url == usage.USAGE_URL else probe
            if callable(handler):
                return handler(req)
            if req.full_url == usage.USAGE_URL:
                return _JsonResp(handler)
            return _HeaderResp(handler)
        return mock.patch.object(usage, "_urlopen", fake)

    def token(self, value=FAKE_TOKEN):
        return mock.patch.object(usage, "get_token", return_value=value)

    def test_endpoint_request_shape(self):
        with self.token(), self.urlopen(json.dumps(REAL_JSON).encode()):
            out = usage.get_usage(now=REAL_NOW)
        self.assertEqual(len(self.requests), 1)  # no paid probe when the endpoint works
        req = self.requests[0]
        self.assertEqual((req.full_url, req.get_method()), (usage.USAGE_URL, "GET"))
        self.assertEqual(req.get_header("Authorization"), "Bearer " + FAKE_TOKEN)
        self.assertEqual(req.get_header("Anthropic-beta"), "oauth-2025-04-20")
        self.assertEqual(req.get_header("Anthropic-version"), "2023-06-01")
        self.assertIsNone(req.data)
        self.assertEqual(_labels(out), ["7D", "FABLE"])
        self.assertEqual(usage.read_cache()["source"], usage.SOURCE_ENDPOINT)
        self.assertNoTokenOnDisk()

    def test_endpoint_http_error_falls_back_to_the_probe(self):
        with self.token(), self.urlopen(_fails_with(404), BOTH_WINDOWS):
            out = usage.get_usage(now=NOW)
        self.assertEqual([r.full_url for r in self.requests], [usage.USAGE_URL, usage.API_URL])
        probe = self.requests[1]
        self.assertEqual(probe.get_method(), "POST")
        self.assertEqual(json.loads(probe.data)["max_tokens"], 1)
        self.assertEqual(probe.get_header("Authorization"), "Bearer " + FAKE_TOKEN)
        self.assertEqual(_labels(out), ["5H", "7D"])
        source = usage.read_cache()["source"]
        self.assertIn(usage.SOURCE_HEADERS, source)
        self.assertIn("HTTP 404", source)
        self.assertNoTokenOnDisk()

    def test_endpoint_invalid_or_useless_json_falls_back(self):
        for body in (b"<html>not json</html>", b"\xff\xfe", b"[1, 2]",
                     json.dumps({"five_hour": None, "seven_day": None}).encode()):
            try:
                os.unlink(usage.cache_path())
            except OSError:
                pass
            with self.token(), self.urlopen(body, REAL_7D_ONLY):
                out = usage.get_usage(now=NOW)
            self.assertEqual(_labels(out), ["7D"], body)
            self.assertEqual(len(self.requests), 2, body)

    def test_endpoint_non_200_status_falls_back(self):
        with self.token(), self.urlopen(lambda req: _JsonResp(b"{}", status=204), REAL_7D_ONLY):
            usage.get_usage(now=NOW)
        self.assertIn("HTTP 204", usage.read_cache()["source"])

    def test_probe_http_429_still_has_headers(self):
        def limited(req):
            raise _http_error(req, 429, REAL_7D_ONLY, "Too Many Requests")

        with self.token(), self.urlopen(_fails_with(500), limited):
            out = usage.get_usage(now=NOW)
        self.assertAlmostEqual(out[0]["pct"], 42.0)

    def test_errors_are_token_free(self):
        def unauthorized(req):
            raise _http_error(req, 401, msg="Unauthorized " + FAKE_TOKEN)

        def offline(req):
            raise urllib.error.URLError("no route to host")

        for opener in (unauthorized, offline):
            with self.token(), self.urlopen(opener, opener):
                with self.assertRaises(RuntimeError) as ctx:
                    usage.fetch_usage_json()
                self.assertNotIn("FAKE-TOKEN", str(ctx.exception))
                with self.assertRaises(RuntimeError) as ctx:
                    usage.fetch_headers()
                self.assertNotIn("FAKE-TOKEN", str(ctx.exception))
                self.assertIsNone(usage.get_usage(now=NOW + 10_000 * (opener is offline)))
            self.assertNotIn("FAKE-TOKEN", usage.read_cache()["error"])
        self.assertIn("unreachable", usage.read_cache()["error"])
        self.assertNoTokenOnDisk()

    def test_no_token(self):
        with self.token(None), self.urlopen(b"{}", REAL_7D_ONLY):
            self.assertIsNone(usage.get_usage(now=NOW))
        self.assertEqual(self.requests, [])
        self.assertIn("no Claude Code OAuth token", usage.read_cache()["error"])

    def test_token_sources(self):
        creds = os.path.join(self.tmp, "creds.json")
        with open(creds, "w") as fh:
            json.dump({"claudeAiOauth": {"accessToken": FAKE_TOKEN}}, fh)
        with mock.patch.object(usage, "CREDENTIALS_FILE", creds):
            self.assertEqual(usage.get_token(), FAKE_TOKEN)

        class Out:
            returncode = 0
            stdout = json.dumps({"claudeAiOauth": {"accessToken": FAKE_TOKEN}})

        with mock.patch.object(usage, "CREDENTIALS_FILE", os.path.join(self.tmp, "missing.json")), \
                mock.patch.object(usage.subprocess, "run", return_value=Out()):
            self.assertEqual(usage.get_token(), FAKE_TOKEN)


class HookIsolationTest(unittest.TestCase):
    def test_hook_path_does_not_import_usage_or_pillow(self):
        import subprocess
        code = ("import sys; sys.path.insert(0, %r); "
                "import minitoo_clawdmeter.cli, minitoo_clawdmeter.sync; "
                "bad = [m for m in ('minitoo_clawdmeter.usage', 'urllib.request', 'PIL', "
                "'minitoo_clawdmeter.render', 'minitoo_clawdmeter.device', 'argparse', 'subprocess') "
                "if m in sys.modules]; print(','.join(bad))") % ROOT
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
        self.assertEqual(out.stdout.strip(), "")


if __name__ == "__main__":
    unittest.main()
