"""Best-effort Claude usage reader (5 h session window and 7 day window).

Reads the Claude Code OAuth token and makes ONE minimal completion call on
`/v1/messages` (max_tokens=1) whose response headers carry the subscription
rate-limit state. `/v1/messages/count_tokens` does NOT carry these headers, so
a real (tiny, non-zero cost) completion is needed.

Headers seen on a real response (2026-12):

    anthropic-ratelimit-unified-status: allowed
    anthropic-ratelimit-unified-reset: 1796468400            (unix seconds)
    anthropic-ratelimit-unified-representative-claim: seven_day
    anthropic-ratelimit-unified-7d-utilization: 0.42         (fraction 0..1)
    anthropic-ratelimit-unified-7d-reset: 1796468400
    anthropic-ratelimit-unified-7d-status: allowed
    anthropic-ratelimit-unified-fallback-percentage / -overage-status / ...

The 5 h window uses the same scheme with the `5h` prefix when the account has
one; when it is absent the session values are simply None.

Results are cached on disk (<config_dir>/usage_cache.json, never the token)
for `usage_ttl` seconds, so `get_usage()` is cheap to call from every sync.
Everything fails soft (returns None). Never call this from the hook fast path.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Mapping, Optional

from . import config

CREDENTIALS_FILE = os.path.expanduser("~/.claude/.credentials.json")
KEYCHAIN_SERVICE = "Claude Code-credentials"

API_URL = "https://api.anthropic.com/v1/messages"
PROBE_MODEL = "claude-haiku-4-5-20251001"
CACHE_NAME = config.USAGE_CACHE

PREFIX = "anthropic-ratelimit-unified-"
# window -> (header prefix, value of representative-claim for that window)
WINDOWS = {"session": ("5h", "five_hour"), "week": ("7d", "seven_day")}

# Cached values older than this are not shown at all (seconds).
MAX_DATA_AGE = 2 * 3600

KEYS = ("session_pct", "session_reset_min", "week_pct", "week_reset_min")


def cache_path() -> str:
    return config.data_path(CACHE_NAME)


# ---------------------------------------------------------------------------
# credentials (the token is only ever held in memory)
# ---------------------------------------------------------------------------
def _token_from_file() -> Optional[str]:
    try:
        with open(CREDENTIALS_FILE) as fh:
            data = json.load(fh)
        return data.get("claudeAiOauth", {}).get("accessToken") or None
    except (OSError, ValueError, AttributeError):
        return None


def _token_from_keychain() -> Optional[str]:
    try:
        out = subprocess.run(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    raw = out.stdout.strip()
    try:
        return json.loads(raw).get("claudeAiOauth", {}).get("accessToken") or None
    except (ValueError, AttributeError):
        return raw or None


def get_token() -> Optional[str]:
    return _token_from_file() or _token_from_keychain()


# ---------------------------------------------------------------------------
# the single API call
# ---------------------------------------------------------------------------
def fetch_headers(timeout: float = 10.0) -> Mapping[str, str]:
    """Make the one probe call and return its response headers.

    Raises RuntimeError with a token-free message on failure.
    """
    token = get_token()
    if not token:
        raise RuntimeError("no Claude Code OAuth token found")
    body = json.dumps({
        "model": PROBE_MODEL,
        "max_tokens": 1,
        "messages": [{"role": "user", "content": "hi"}],
    }).encode()
    req = urllib.request.Request(API_URL, data=body, method="POST")
    req.add_header("content-type", "application/json")
    req.add_header("authorization", "Bearer " + token)
    req.add_header("anthropic-version", "2023-06-01")
    req.add_header("anthropic-beta", "oauth-2025-04-20")
    del token
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.headers
    except urllib.error.HTTPError as exc:
        headers, code = exc.headers, exc.code
        exc.close()
        # rate-limit headers are present on 429s too
        if headers is not None and any(k.lower().startswith(PREFIX) for k in headers.keys()):
            return headers
        raise RuntimeError("usage API returned HTTP %s" % code) from None
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise RuntimeError("usage API unreachable: %s" % reason) from None


def _get(headers: Mapping[str, str], name: str) -> Optional[str]:
    value = headers.get(name)
    if value is None:  # plain dicts in tests may use other casings
        lname = name.lower()
        for key in headers.keys():
            if key.lower() == lname:
                return headers[key]
    return value


def _float(raw: Optional[str]) -> Optional[float]:
    if raw is None:
        return None
    try:
        value = float(str(raw).strip())
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def parse_headers(headers: Mapping[str, str]) -> Dict[str, Optional[float]]:
    """Headers -> {"<win>_pct": 0..100, "<win>_reset_at": unix s, "<win>_status": str}."""
    claim = (_get(headers, PREFIX + "representative-claim") or "").strip().lower()
    out: Dict[str, Any] = {}
    for window, (tag, claim_name) in WINDOWS.items():
        util = _float(_get(headers, "%s%s-utilization" % (PREFIX, tag)))
        reset = _float(_get(headers, "%s%s-reset" % (PREFIX, tag)))
        status = _get(headers, "%s%s-status" % (PREFIX, tag))
        if claim == claim_name:
            # the unprefixed headers describe the representative window
            if util is None:
                util = _float(_get(headers, PREFIX + "utilization"))
            if reset is None:
                reset = _float(_get(headers, PREFIX + "reset"))
            if status is None:
                status = _get(headers, PREFIX + "status")
        out[window + "_pct"] = None if util is None else max(0.0, util * 100.0)
        out[window + "_reset_at"] = reset
        out[window + "_status"] = status
    return out


# ---------------------------------------------------------------------------
# cache + public API
# ---------------------------------------------------------------------------
def read_cache() -> Optional[Dict[str, Any]]:
    try:
        with open(cache_path()) as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_cache(data: Dict[str, Any]) -> None:
    os.makedirs(config.config_dir(), exist_ok=True)
    tmp = "%s.%d.tmp" % (cache_path(), os.getpid())
    with open(tmp, "w") as fh:
        json.dump(data, fh, indent=1)
    os.replace(tmp, cache_path())


def summarize(raw: Optional[Dict[str, Any]], now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Cached raw values -> scene usage dict (minutes relative to now), or None."""
    if not raw:
        return None
    now = time.time() if now is None else now
    out: Dict[str, Any] = {}
    for window in WINDOWS:
        pct = raw.get(window + "_pct")
        reset_at = raw.get(window + "_reset_at")
        reset_min = None
        if reset_at is not None:
            remaining = float(reset_at) - now
            if remaining <= 0:
                pct = None  # the window rolled over since we fetched it: unknown now
            else:
                reset_min = int(math.ceil(remaining / 60.0))
        out[window + "_pct"] = None if pct is None else float(pct)
        out[window + "_reset_min"] = reset_min
    if all(out[k] is None for k in KEYS):
        return None
    return out


def get_usage(cfg: Optional[Dict[str, Any]] = None, now: Optional[float] = None,
              fetch: Optional[Callable[[], Mapping[str, str]]] = None,
              refresh: bool = True) -> Optional[Dict[str, Any]]:
    """Usage for the scene: {"session_pct", "session_reset_min", "week_pct",
    "week_reset_min"} (None where unknown), or None if disabled/unavailable.

    Hits the network at most once per `usage_ttl` (also after failures, so a
    missing token or offline laptop does not cause a call on every sync).
    `refresh=False` only reads the cache.
    """
    cfg = cfg or config.load()
    if not cfg.get("usage", True):
        return None
    now = time.time() if now is None else now
    ttl = max(float(config.MIN_USAGE_TTL), float(cfg.get("usage_ttl") or 0))
    cache = read_cache() or {}

    attempted = float(cache.get("attempted_at") or 0)
    if refresh and (now - attempted >= ttl or now < attempted):
        cache["attempted_at"] = now
        try:
            headers = (fetch or fetch_headers)()
            raw = parse_headers(headers)
            if all(raw[w + "_pct"] is None and raw[w + "_reset_at"] is None for w in WINDOWS):
                raise RuntimeError("no anthropic-ratelimit-unified-* headers in response")
            cache.update(raw=raw, fetched_at=now, error=None)
        except Exception as exc:  # noqa: BLE001 -- fail soft, keep old data
            cache["error"] = str(exc)[:200]
        try:
            _write_cache(cache)
        except OSError:
            pass

    fetched = float(cache.get("fetched_at") or 0)
    if not cache.get("raw") or now - fetched > MAX_DATA_AGE:
        return None
    return summarize(cache["raw"], now)
