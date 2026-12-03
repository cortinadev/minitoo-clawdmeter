"""Best-effort Claude usage reader: the usage meters shown on the screen.

Main source: ``GET /api/oauth/usage``, authenticated with the Claude Code
OAuth token. It costs no tokens. It is undocumented, so it is parsed
defensively: missing keys, nulls and odd types are skipped, never fatal.
Shape seen on a real response (2026-12; most other fields are null and are
ignored)::

    "five_hour": null,
    "seven_day": {"utilization": 44.0, "utilization_precise": 43.8,
                  "resets_at": "2026-12-05T11:00:00.349488+00:00", ...},
    "limits": [
      {"kind": "weekly_all", "group": "weekly", "percent": 44,
       "percent_precise": 43.8, "resets_at": "...", "scope": null, ...},
      {"kind": "weekly_scoped", "group": "weekly", "percent": 52,
       "percent_precise": 51.3, "resets_at": "...",
       "scope": {"model": {"id": null, "display_name": "Fable"}, "surface": null}, ...}
    ]

Meters taken from it, in canonical order:

* ``5H``: the session window, from ``five_hour`` (null on accounts without one);
* ``7D``: the weekly window for all models, the ``weekly_all`` limit, or
  ``seven_day`` when ``limits`` has none;
* one per scoped limit (any kind whose scope names a model or surface),
  labelled with that name as the screen draws it (meters.label), e.g.
  ``FABLE``.

Unscoped limits of any other kind are ignored: we do not guess what they are.
Labels are compared as drawn: scopes that would read the same (``Fable`` /
``Fáble``) are one meter, the fuller one; a scope that would read ``5H`` or
``7D`` loses to that window; a name the font cannot draw at all (emoji, CJK)
is skipped. At most KEPT_METERS meters are kept, the ones the screen would
paint first.

Fallback, only when the endpoint answered but not usefully (HTTP error,
invalid JSON, no usage data): ONE minimal completion on ``/v1/messages``
(max_tokens=1, a tiny non-zero cost) whose response headers carry the 5 h and
7 day windows::

    anthropic-ratelimit-unified-representative-claim: seven_day
    anthropic-ratelimit-unified-7d-utilization: 0.42         (fraction 0..1)
    anthropic-ratelimit-unified-7d-reset: 1796468400         (unix seconds)
    anthropic-ratelimit-unified-5h-...                       (when the account has one)

There is no fallback without a token or when the host is unreachable: the
probe would fail the same way.

Token safety: the token is only ever sent to api.anthropic.com. One that is
not plain printable ASCII (an inner line break, a space...) counts as no
token, since it would corrupt the request header; redirects are never
followed, since urllib would resend the Authorization header to the new
host. Only UsageError messages (written here, token-free) are stored or
shown; any other exception is reported by its type name alone.

Results are cached on disk (<config_dir>/usage_cache.json; never the token)
for `usage_ttl` seconds, so `get_usage()` is cheap to call from every sync.
Everything fails soft (returns None). Never call this from the hook fast path.
"""

from __future__ import annotations

import datetime as _dt
import http.client
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from . import __version__, config, meters, oscompat

# Where Claude Code keeps its login on Linux and Windows
# (%USERPROFILE%\.claude\.credentials.json); macOS uses the Keychain.
CREDENTIALS_FILE = os.path.join(os.path.expanduser("~"), ".claude", ".credentials.json")
KEYCHAIN_SERVICE = "Claude Code-credentials"

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
API_URL = "https://api.anthropic.com/v1/messages"
PROBE_MODEL = "claude-haiku-4-5-20251001"
CACHE_NAME = config.USAGE_CACHE
# Bumped when the cached data changes shape; an older cache is ignored (and
# refreshed at once) instead of being misread. 3: labels as drawn, deduped,
# at most KEPT_METERS.
CACHE_VERSION = 3

SESSION_LABEL, WEEK_LABEL = meters.CANONICAL
# Longest label kept; never what decides the visible cut (see meters.MAX_LABEL).
MAX_LABEL = meters.MAX_LABEL
# Meters kept from one response (the screen paints two of them), so a huge
# `limits` list cannot bloat the cache, the scene, sync_state.json or the log.
KEPT_METERS = 8

SOURCE_ENDPOINT = "usage endpoint"
SOURCE_HEADERS = "rate-limit headers"

PREFIX = "anthropic-ratelimit-unified-"
# (label, header tag, value of representative-claim for that window)
HEADER_WINDOWS = ((SESSION_LABEL, "5h", "five_hour"), (WEEK_LABEL, "7d", "seven_day"))

# Cached values older than this are not shown at all (seconds).
MAX_DATA_AGE = 2 * 3600
MAX_BODY = 1 << 20  # the usage JSON is a few KB


class UsageError(RuntimeError):
    """A failure whose message is written here and is token-free: the only
    kind of message that is stored in the cache or shown."""


class NoToken(UsageError):
    """No usable Claude Code OAuth token: no request can work."""


class Unreachable(UsageError):
    """The API host did not answer: the other request would fail too."""


def cache_path() -> str:
    return config.data_path(CACHE_NAME)


# ---------------------------------------------------------------------------
# credentials (the token is only ever held in memory)
# ---------------------------------------------------------------------------
# Printable ASCII without spaces: what a bearer token is made of, and all a
# header value can carry safely.
_TOKEN_CHARS = re.compile(r"[\x21-\x7e]+")


def _usable_token(value: Any) -> Optional[str]:
    """``value`` as a token, or None if it cannot be one.

    Surrounding whitespace is dropped (a trailing newline in a hand-edited
    file or keychain item is harmless); anything else outside printable
    ASCII, such as an inner line break, makes it unusable: http.client would
    reject the header with an error that quotes the token.
    """
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if _TOKEN_CHARS.fullmatch(value) else None


def _token_from_file() -> Optional[str]:
    try:
        with open(CREDENTIALS_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        return data.get("claudeAiOauth", {}).get("accessToken") or None
    except (OSError, ValueError, AttributeError):
        return None


def _token_from_keychain() -> Optional[str]:
    if oscompat.is_windows():
        return None  # no Keychain (nor `security`): the file is the only source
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
    """The Claude Code OAuth token, or None if there is no usable one."""
    return _usable_token(_token_from_file()) or _usable_token(_token_from_keychain())


def _authorized(url: str, data: Optional[bytes] = None, method: str = "GET") -> urllib.request.Request:
    # Checked again here, whatever get_token() returned: an unusable token
    # must never reach a header.
    token = _usable_token(get_token())
    if not token:
        raise NoToken("no Claude Code OAuth token found")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("authorization", "Bearer " + token)
    req.add_header("anthropic-version", "2023-06-01")
    req.add_header("anthropic-beta", "oauth-2025-04-20")
    del token
    return req


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: urllib would follow it with the same headers,
    Authorization (the OAuth token) included, to whatever host it names. The
    3xx then surfaces as an HTTPError, i.e. a bad answer."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect not followed", headers, fp)


def _urlopen(req: urllib.request.Request, timeout: float):
    """urlopen() that never follows a redirect (the only way requests leave)."""
    return urllib.request.build_opener(_NoRedirects()).open(req, timeout=timeout)


def _is_redirect(code: Any) -> bool:
    return isinstance(code, int) and 300 <= code < 400


# ---------------------------------------------------------------------------
# small parsing helpers (shared by both sources)
# ---------------------------------------------------------------------------
# A finite float from a JSON number or numeric string; None otherwise
# (integers too large for a float included).
_number = meters.number


def _timestamp(value: Any) -> Optional[float]:
    """Unix seconds from unix seconds or an ISO-8601 string; None if unusable."""
    num = _number(value)
    if num is not None:
        return num if num > 0 else None
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text[-1] in "Zz":
        text = text[:-1] + "+00:00"
    # Python < 3.11 only parses 3 or 6 fractional digits.
    text = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], text, count=1)
    try:
        when = _dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=_dt.timezone.utc)
    return when.timestamp()


def _meter(label: str, pct: float, reset_at: Optional[float]) -> Dict[str, Any]:
    return {"label": label, "pct": max(0.0, pct), "reset_at": reset_at}


# ---------------------------------------------------------------------------
# source 1: the usage endpoint
# ---------------------------------------------------------------------------
def fetch_usage_json(timeout: float = 10.0) -> Dict[str, Any]:
    """GET the usage endpoint and return its JSON object.

    Raises NoToken, Unreachable, or UsageError (answered, but not with a
    usable JSON object; a redirect counts as such); every message is
    token-free.
    """
    req = _authorized(USAGE_URL)
    req.add_header("accept", "application/json")
    req.add_header("user-agent", "minitoo-clawdmeter/" + __version__)
    try:
        with _urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            body = resp.read(MAX_BODY + 1)
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        if _is_redirect(code):
            raise UsageError("usage endpoint redirected (HTTP %s), not followed" % code) from None
        raise UsageError("usage endpoint returned HTTP %s" % code) from None
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        reason = getattr(exc, "reason", exc)
        raise Unreachable("usage endpoint unreachable: %s" % reason) from None
    if status != 200:
        raise UsageError("usage endpoint returned HTTP %s" % status)
    if len(body) > MAX_BODY:
        raise UsageError("usage endpoint response too large")
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise UsageError("usage endpoint returned invalid JSON") from None
    if not isinstance(data, dict):
        raise UsageError("usage endpoint returned unexpected JSON")
    return data


def _scope_label(scope: Any) -> str:
    """The label of the model (else surface) a limit is scoped to: the first
    of its names the screen can draw; "" if unscoped or none can be drawn."""
    if isinstance(scope, str):
        return meters.label(scope)
    if not isinstance(scope, dict):
        return ""
    for key in ("model", "surface"):
        value = scope.get(key)
        names = [value.get(f) for f in ("display_name", "name", "id")] if isinstance(value, dict) else [value]
        for name in names:
            text = meters.label(name)
            if text:
                return text
    return ""


def _window(data: Any, label: str) -> Optional[Dict[str, Any]]:
    """A ``five_hour`` / ``seven_day`` object -> meter (utilization is 0..100)."""
    if not isinstance(data, dict):
        return None
    pct = _number(data.get("utilization_precise"))
    if pct is None:
        pct = _number(data.get("utilization"))
    if pct is None:
        return None
    return _meter(label, pct, _timestamp(data.get("resets_at")))


def parse_usage_json(data: Any) -> List[Dict[str, Any]]:
    """Usage endpoint JSON -> raw meters ``[{"label", "pct", "reset_at"}]``
    (pct 0..100, reset_at unix seconds or None), in canonical order, at most
    KEPT_METERS of them."""
    if not isinstance(data, dict):
        return []
    week = None
    scoped: Dict[str, Dict[str, Any]] = {}  # label -> meter, in the order listed
    limits = data.get("limits")
    for item in limits if isinstance(limits, list) else []:
        if not isinstance(item, dict):
            continue
        pct = _number(item.get("percent_precise"))
        if pct is None:
            pct = _number(item.get("percent"))
        if pct is None:
            continue
        reset_at = _timestamp(item.get("resets_at"))
        label = _scope_label(item.get("scope"))
        # Two limits that would read the same on screen (one model on two
        # surfaces, "Fable" / "Fáble", two weekly_all): the fuller one is the
        # one that will stop you first.
        if label:
            if label not in scoped or pct > scoped[label]["pct"]:
                scoped[label] = _meter(label, pct, reset_at)
        elif item.get("kind") == "weekly_all" and (week is None or pct > week["pct"]):
            week = _meter(WEEK_LABEL, pct, reset_at)
    if week is None:
        week = _window(data.get("seven_day"), WEEK_LABEL)
    session = _window(data.get("five_hour"), SESSION_LABEL)
    found = [m for m in (session, week) if m]
    # A scope that would read "5H" / "7D" loses to that window.
    taken = {m["label"] for m in found}
    found += [m for label, m in scoped.items() if label not in taken]
    keep = meters.pick([(m["label"], meters.display_pct(m["pct"])) for m in found], KEPT_METERS)
    return [found[i] for i in keep]


# ---------------------------------------------------------------------------
# source 2 (fallback): rate-limit headers of a minimal completion
# ---------------------------------------------------------------------------
def fetch_headers(timeout: float = 10.0) -> Mapping[str, str]:
    """Make the one probe call and return its response headers.

    Raises NoToken or UsageError with a token-free message on failure (a
    redirect included).
    """
    body = json.dumps({
        "model": PROBE_MODEL,
        "max_tokens": 1,
        "messages": [{"role": "user", "content": "hi"}],
    }).encode()
    req = _authorized(API_URL, data=body, method="POST")
    req.add_header("content-type", "application/json")
    try:
        with _urlopen(req, timeout=timeout) as resp:
            return resp.headers
    except urllib.error.HTTPError as exc:
        headers, code = exc.headers, exc.code
        exc.close()
        if _is_redirect(code):
            raise UsageError("usage API redirected (HTTP %s), not followed" % code) from None
        # rate-limit headers are present on 429s too
        if headers is not None and any(k.lower().startswith(PREFIX) for k in headers.keys()):
            return headers
        raise UsageError("usage API returned HTTP %s" % code) from None
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        reason = getattr(exc, "reason", exc)
        raise UsageError("usage API unreachable: %s" % reason) from None


def _get(headers: Mapping[str, str], name: str) -> Optional[str]:
    value = headers.get(name)
    if value is None:  # plain dicts in tests may use other casings
        lname = name.lower()
        for key in headers.keys():
            if key.lower() == lname:
                return headers[key]
    return value


def parse_headers(headers: Mapping[str, str]) -> List[Dict[str, Any]]:
    """Rate-limit headers -> raw meters (5H and/or 7D), like parse_usage_json."""
    claim = (_get(headers, PREFIX + "representative-claim") or "").strip().lower()
    found = []
    for label, tag, claim_name in HEADER_WINDOWS:
        util = _number(_get(headers, "%s%s-utilization" % (PREFIX, tag)))
        reset = _timestamp(_get(headers, "%s%s-reset" % (PREFIX, tag)))
        if claim == claim_name:
            # the unprefixed headers describe the representative window
            if util is None:
                util = _number(_get(headers, PREFIX + "utilization"))
            if reset is None:
                reset = _timestamp(_get(headers, PREFIX + "reset"))
        if util is not None:
            found.append(_meter(label, util * 100.0, reset))
    return found


# ---------------------------------------------------------------------------
# both sources
# ---------------------------------------------------------------------------
def fetch_meters() -> Tuple[List[Dict[str, Any]], str]:
    """Raw meters and where they came from: the endpoint, else the headers.

    Raises UsageError (token-free messages) if neither gives any meter.
    """
    try:
        found = parse_usage_json(fetch_usage_json())
        if found:
            return found, SOURCE_ENDPOINT
        reason = "usage endpoint returned no usage data"
    except (NoToken, Unreachable):
        raise
    except UsageError as exc:
        reason = str(exc)
    try:
        found = parse_headers(fetch_headers())
    except UsageError as exc:
        raise UsageError("%s; header fallback: %s" % (reason, exc)) from None
    if not found:
        raise UsageError("%s; header fallback: no anthropic-ratelimit-unified-* headers in response" % reason)
    return found, "%s (%s)" % (SOURCE_HEADERS, reason)


# ---------------------------------------------------------------------------
# cache + public API
# ---------------------------------------------------------------------------
def read_cache() -> Optional[Dict[str, Any]]:
    """The cache file, or None if missing, unreadable or of another version."""
    try:
        data = json.loads(oscompat.read_text(cache_path()))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != CACHE_VERSION:
        return None
    return data


def _write_cache(data: Dict[str, Any]) -> None:
    os.makedirs(config.config_dir(), exist_ok=True)
    tmp = "%s.%d.tmp" % (cache_path(), os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)
    oscompat.replace_file(tmp, cache_path())


def summarize(raw: Any, now: Optional[float] = None) -> Optional[List[Dict[str, Any]]]:
    """Raw meters -> scene meters ``[{"label", "pct", "reset_min"}]``, same
    order; None if there is nothing to show.

    ``reset_min`` is the exact time left in minutes, not rounded: which
    meters reset together is decided on exact times, and only then are they
    rounded up for the screen (sync.quantize_usage). It is None when unknown
    or more than config.MAX_RESET_MIN away (implausible: treated as
    unknown). A meter whose window has rolled over since it was fetched is
    dropped: its percentage is unknown now. Labels are taken as the screen
    draws them; one that cannot be drawn is dropped.
    """
    if not isinstance(raw, list):
        return None
    now = time.time() if now is None else now
    out = []
    for meter in raw:
        if not isinstance(meter, dict):
            continue
        label, pct = meters.label(meter.get("label")), _number(meter.get("pct"))
        if not label or pct is None:
            continue
        reset_at = _number(meter.get("reset_at"))
        reset_min = None
        if reset_at is not None:
            remaining = reset_at - now
            if remaining <= 0:
                continue
            reset_min = meters.reset_minutes(remaining / 60.0)
        out.append({"label": label, "pct": max(0.0, pct), "reset_min": reset_min})
    return out or None


def cached_summary(cache: Optional[Dict[str, Any]], now: Optional[float] = None,
                   max_age: Optional[float] = MAX_DATA_AGE) -> Optional[List[Dict[str, Any]]]:
    """Scene meters from a read_cache() dict; None if empty or older than
    ``max_age`` seconds (None = any age)."""
    if not cache or not cache.get("meters"):
        return None
    now = time.time() if now is None else now
    fetched = _number(cache.get("fetched_at")) or 0.0
    if max_age is not None and now - fetched > max_age:
        return None
    return summarize(cache["meters"], now)


def get_usage(cfg: Optional[Dict[str, Any]] = None, now: Optional[float] = None,
              fetch: Optional[Callable[[], Tuple[List[Dict[str, Any]], str]]] = None,
              refresh: bool = True) -> Optional[List[Dict[str, Any]]]:
    """Meters for the scene, ``[{"label", "pct", "reset_min"}, ...]`` in
    canonical order (5H, 7D, per-model), or None if disabled/unavailable
    (``reset_min`` exact, see summarize).

    Hits the network at most once per `usage_ttl` (also after failures, so a
    missing token or offline laptop does not cause a call on every sync).
    `refresh=False` only reads the cache. `fetch` replaces fetch_meters()
    (tests): it returns ``(raw meters, source)``.
    """
    cfg = cfg or config.load()
    if not cfg.get("usage", True):
        return None
    now = time.time() if now is None else now
    ttl = max(float(config.MIN_USAGE_TTL), float(cfg.get("usage_ttl") or 0))
    cache = read_cache() or {"version": CACHE_VERSION}

    attempted = _number(cache.get("attempted_at")) or 0.0
    if refresh and (now - attempted >= ttl or now < attempted):
        cache["attempted_at"] = now
        try:
            found, source = (fetch or fetch_meters)()
            if not found:
                raise UsageError("no usage data")
            cache.update(meters=found, source=source, fetched_at=now, error=None)
        except UsageError as exc:  # fail soft, keep old data
            cache["error"] = str(exc)[:300]
        except Exception as exc:  # noqa: BLE001 -- same, but its message is not ours:
            # it may quote request details (http.client's ValueError quotes a
            # bad header, token included), so only its type is kept.
            cache["error"] = "unexpected %s while fetching usage (details withheld)" % type(exc).__name__
        try:
            _write_cache(cache)
        except OSError:
            pass

    return cached_summary(cache, now)
