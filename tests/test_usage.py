"""usage.py with simulated responses: no network, no real token."""

import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
import urllib.error
from email.message import Message
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from minitoo_clawdmeter import config, usage  # noqa: E402

FAKE_TOKEN = "sk-ant-oat01-FAKE-TOKEN-must-never-leak"
NOW = 1_800_000_000.0

# Shape of a real response captured on 2026-12-03 (account without a 5 h window).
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

    def fetcher(self, headers):
        def fetch():
            self.fetches += 1
            if isinstance(headers, Exception):
                raise headers
            return headers
        return fetch

    def assertNoTokenOnDisk(self):
        for dirpath, _, files in os.walk(self.tmp):
            for name in files:
                with open(os.path.join(dirpath, name), errors="replace") as fh:
                    self.assertNotIn("FAKE-TOKEN", fh.read(), name)


class ParseTest(UsageCase):
    def test_real_shape_7d_only(self):
        raw = usage.parse_headers(REAL_7D_ONLY)
        self.assertAlmostEqual(raw["week_pct"], 42.0)
        self.assertEqual(raw["week_reset_at"], NOW + 2 * 86400 + 600)
        self.assertEqual(raw["week_status"], "allowed")
        self.assertIsNone(raw["session_pct"])
        self.assertIsNone(raw["session_reset_at"])
        out = usage.summarize(raw, now=NOW)
        self.assertEqual(out, {"session_pct": None, "session_reset_min": None,
                               "week_pct": 42.0, "week_reset_min": 2 * 1440 + 10})

    def test_both_windows(self):
        out = usage.summarize(usage.parse_headers(BOTH_WINDOWS), now=NOW)
        self.assertAlmostEqual(out["session_pct"], 73.5)
        self.assertEqual(out["session_reset_min"], 91)  # rounded up
        self.assertAlmostEqual(out["week_pct"], 20.0)
        self.assertEqual(out["week_reset_min"], 5 * 1440)

    def test_case_insensitive_and_email_message(self):
        upper = {k.upper(): v for k, v in BOTH_WINDOWS.items()}
        self.assertAlmostEqual(usage.parse_headers(upper)["session_pct"], 73.5)
        self.assertAlmostEqual(usage.parse_headers(_headers(BOTH_WINDOWS))["session_pct"], 73.5)

    def test_representative_claim_fallback(self):
        raw = usage.parse_headers({
            "anthropic-ratelimit-unified-representative-claim": "five_hour",
            "anthropic-ratelimit-unified-utilization": "0.5",
            "anthropic-ratelimit-unified-reset": str(int(NOW + 600)),
        })
        self.assertAlmostEqual(raw["session_pct"], 50.0)
        self.assertEqual(raw["session_reset_at"], NOW + 600)
        self.assertIsNone(raw["week_pct"])

    def test_garbage_values(self):
        raw = usage.parse_headers({"anthropic-ratelimit-unified-7d-utilization": "nan",
                                   "anthropic-ratelimit-unified-5h-utilization": "lots"})
        self.assertIsNone(raw["week_pct"])
        self.assertIsNone(raw["session_pct"])

    def test_window_rolled_over_is_unknown(self):
        raw = usage.parse_headers(BOTH_WINDOWS)
        out = usage.summarize(raw, now=NOW + 2 * 3600)
        self.assertIsNone(out["session_pct"])
        self.assertIsNone(out["session_reset_min"])
        self.assertAlmostEqual(out["week_pct"], 20.0)


class GetUsageTest(UsageCase):
    def test_disabled_never_fetches(self):
        os.environ["MINITOO_USAGE"] = "false"
        self.assertIsNone(usage.get_usage(fetch=self.fetcher(BOTH_WINDOWS), now=NOW))
        self.assertEqual(self.fetches, 0)
        self.assertFalse(os.path.exists(usage.cache_path()))

    def test_one_call_for_all_metrics_and_ttl_cache(self):
        fetch = self.fetcher(BOTH_WINDOWS)
        out = usage.get_usage(fetch=fetch, now=NOW)
        self.assertEqual(self.fetches, 1)
        self.assertEqual(set(out), set(usage.KEYS))
        self.assertIsNotNone(out["session_pct"])
        self.assertIsNotNone(out["week_pct"])
        # within TTL: served from disk, minutes recomputed
        again = usage.get_usage(fetch=fetch, now=NOW + 120)
        self.assertEqual(self.fetches, 1)
        self.assertEqual(again["session_reset_min"], out["session_reset_min"] - 2)
        # after TTL: one more call
        usage.get_usage(fetch=fetch, now=NOW + 301)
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
        failing = self.fetcher(RuntimeError("usage API unreachable: offline"))
        out = usage.get_usage(fetch=failing, now=NOW + 400)
        self.assertAlmostEqual(out["week_pct"], 20.0)  # last good value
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

    def test_no_headers_is_an_error(self):
        self.assertIsNone(usage.get_usage(fetch=self.fetcher({"content-type": "application/json"}), now=NOW))
        self.assertIn("no anthropic-ratelimit", usage.read_cache()["error"])

    def test_refresh_false_reads_cache_only(self):
        self.assertIsNone(usage.get_usage(fetch=self.fetcher(BOTH_WINDOWS), now=NOW, refresh=False))
        self.assertEqual(self.fetches, 0)


class FetchHeadersTest(UsageCase):
    """The real fetch path with urlopen/keychain mocked: the token must never leak."""

    def test_request_shape_and_headers(self):
        seen = {}

        class Resp:
            headers = _headers(BOTH_WINDOWS)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout):
            seen["url"] = req.full_url
            seen["auth"] = req.get_header("Authorization")
            seen["body"] = json.loads(req.data)
            return Resp()

        with mock.patch.object(usage, "get_token", return_value=FAKE_TOKEN), \
                mock.patch.object(usage.urllib.request, "urlopen", fake_urlopen):
            out = usage.get_usage(now=NOW)
        self.assertEqual(seen["url"], usage.API_URL)
        self.assertEqual(seen["auth"], "Bearer " + FAKE_TOKEN)
        self.assertEqual(seen["body"]["max_tokens"], 1)
        self.assertAlmostEqual(out["session_pct"], 73.5)
        self.assertNoTokenOnDisk()

    def test_http_429_still_has_headers(self):
        def fake_urlopen(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests",
                                         _headers(REAL_7D_ONLY), io.BytesIO(b"{}"))

        with mock.patch.object(usage, "get_token", return_value=FAKE_TOKEN), \
                mock.patch.object(usage.urllib.request, "urlopen", fake_urlopen):
            out = usage.get_usage(now=NOW)
        self.assertAlmostEqual(out["week_pct"], 42.0)

    def test_errors_are_token_free(self):
        def unauthorized(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized " + FAKE_TOKEN,
                                         _headers({}), io.BytesIO(b"{}"))

        def offline(req, timeout):
            raise urllib.error.URLError("no route to host")

        for opener in (unauthorized, offline):
            with mock.patch.object(usage, "get_token", return_value=FAKE_TOKEN), \
                    mock.patch.object(usage.urllib.request, "urlopen", opener):
                with self.assertRaises(RuntimeError) as ctx:
                    usage.fetch_headers()
                self.assertNotIn("FAKE-TOKEN", str(ctx.exception))
                self.assertIsNone(usage.get_usage(now=NOW + 10_000 * (opener is offline)))
        self.assertNoTokenOnDisk()

    def test_no_token(self):
        with mock.patch.object(usage, "get_token", return_value=None):
            self.assertIsNone(usage.get_usage(now=NOW))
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
