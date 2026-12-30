"""Machinery for surviving the inputs: retries, breakers, fetch guards, deadlines.

Nothing here knows about the database (`seraphs.db` imports this, not the other
way round) and nothing here is a framework. Five ideas, one module:

* **Classify before retrying.** A blanket retry on a 404 is 5 requests that
  cannot succeed and a bug you find in a log a week later; a blanket retry on a
  challenge page is an IP ban. `classify()` sorts a failure into transient /
  throttle / terminal / poison and the caller acts on the class, not on the
  exception type.

* **Full jitter.** `delay = uniform(0, min(base * 2**attempt, cap))`. Without
  the `uniform`, everything that failed during one outage retries in lockstep
  and recreates the herd that caused the outage. Same shape as
  `LLMClient._backoff`, deliberately -- one retry curve in the system, not two.
  `llm.py` is not touched here (it is under test); making it call this is a
  follow-up.

* **Bulkheads.** Four fetches globally, ONE per host, two seconds between
  requests to the same host, and `robots.txt` honoured. Government sites ban
  IPs, and an IP ban is a multi-day outage that no retry policy recovers from.

* **Read the response, do not swallow it.** `fetch_bytes()` streams and aborts
  past 25 MB (a large PDF read whole is an OOM), splits connect and read
  timeouts (a server that accepts then dribbles hangs the worker forever on a
  single `timeout=`), and rejects WAF challenge pages served with HTTP 200 --
  which would otherwise be snapshotted and extracted as if it were regulation.

* **Deadlines.** A run that cannot finish before the next one starts is a run
  that overlaps itself.
"""

from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Callable, Optional, TypeVar
from urllib.parse import urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import requests
import urllib3

from seraphs.models import BreakerState

T = TypeVar("T")

# -- retry ---------------------------------------------------------------
MAX_ATTEMPTS = 5
BACKOFF_BASE = 2.0       # seconds
BACKOFF_CAP = 300.0      # seconds
THROTTLE_FLOOR = 30.0    # a 429 answered in 2s is a second 429

# -- breaker -------------------------------------------------------------
BREAKER_THRESHOLD = 5
BREAKER_COOLDOWN = timedelta(minutes=30)

# -- fetch ---------------------------------------------------------------
CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 30.0
TOTAL_TIMEOUT = 180.0    # whole body; READ_TIMEOUT only bounds the gap between bytes
MAX_BYTES = 25 * 1024 * 1024
MAX_PDF_PAGES = 200
GLOBAL_FETCHES = 4
POLITENESS_SECONDS = 2.0
USER_AGENT = "Seraphs-Bot/2.0 (Compliance Intelligence System)"

# -- run -----------------------------------------------------------------
RUN_DEADLINE_SECONDS = 30 * 60


# =============================================================================
# Errors
# =============================================================================

class ContentTooLarge(Exception):
    """Response exceeded MAX_BYTES. Terminal: it will be too large next time."""


class ChallengePage(Exception):
    """A WAF interstitial served with HTTP 200.

    Terminal on purpose. Retrying hammers the WAF into an IP ban, and storing
    the body would put "Checking your browser" in the snapshot the extractor
    reads as regulation.
    """


class RobotsDisallowed(Exception):
    """robots.txt forbids this path."""


class DeadlineExceeded(Exception):
    """The run ran out of its window."""


@dataclass(eq=False)  # eq=True would set __hash__ = None on an exception
class Abandoned(Exception):
    """Raised by `retry()` when it gives up. Carries WHY, so the caller can
    quarantine a terminal failure and re-enqueue a transient one."""
    fault: "Fault"
    error: BaseException
    attempts: int

    def __str__(self) -> str:  # pragma: no cover - formatting
        return f"{self.fault.value} after {self.attempts} attempt(s): {signature(self.error)}"


# =============================================================================
# Classification
# =============================================================================

class Fault(str, Enum):
    TRANSIENT = "transient"  # retry with backoff
    THROTTLE = "throttle"    # retry, honour Retry-After, longer floor
    TERMINAL = "terminal"    # no retry -- quarantine
    POISON = "poison"        # identical failure on identical input -- quarantine


TRANSIENT_STATUS = {408, 425, 500, 502, 503, 504, 522, 524}
THROTTLE_STATUS = {429}

# Substrings of `type(exc).__name__ + str(exc)`. Used only when there is no
# HTTP status to look at -- a status is always the better signal.
_TRANSIENT_MARKERS = (
    "timeout", "timed out", "connection", "reset by peer", "temporarily",
    "overloaded", "unreachable", "broken pipe", "eof occurred",
)


def signature(exc: BaseException) -> str:
    """Stable identity of a failure. Two failures with the same signature on
    the same content are the same failure, which is what makes poison
    detectable."""
    return f"{type(exc).__name__}: {exc}"


def status_of(exc: BaseException) -> Optional[int]:
    response = getattr(exc, "response", None)
    return getattr(response, "status_code", None)


def retry_after_of(exc: BaseException) -> Optional[float]:
    """`Retry-After` in seconds, if the server sent one. Only the delta-seconds
    form is honoured; the HTTP-date form is rare and parsing it wrong would
    produce a delay of decades."""
    response = getattr(exc, "response", None)
    raw = getattr(response, "headers", {}).get("Retry-After") if response is not None else None
    try:
        return max(0.0, float(raw))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def is_parse_failure(exc: BaseException) -> bool:
    """Did the bytes arrive and fail to make sense?

    `ValueError` covers "Response is not a valid PDF", a decode error, and --
    because pydantic's `ValidationError` subclasses it -- a `Snapshot` that
    validated empty. That last one is the WAF-page-with-HTTP-200 shape: the
    fetch "worked", the content is unusable, and it will be unusable again.
    """
    return isinstance(exc, (ValueError, UnicodeDecodeError, TypeError, KeyError))


def classify(exc: BaseException, *, prior_error: str | None = None) -> Fault:
    """Sort a failure into a retry class.

    `prior_error` is the signature of the LAST failure recorded for this same
    unit of work, and it only ever matters for parse failures. Two identical
    timeouts are two timeouts -- normal, and exactly what backoff is for. Two
    identical PARSE failures mean the bytes did arrive and did not make sense,
    twice; the content is the same content and a third read will produce a
    third identical failure. That is poison, and it quarantines.
    """
    if isinstance(exc, (ContentTooLarge, ChallengePage, RobotsDisallowed, DeadlineExceeded)):
        return Fault.TERMINAL

    status = status_of(exc)
    if status is not None:
        if status in THROTTLE_STATUS:
            return Fault.THROTTLE
        if status in TRANSIENT_STATUS:
            return Fault.TRANSIENT
        return Fault.TERMINAL  # 404, 401, 403, 410 -- retrying is just noise

    if isinstance(exc, (requests.Timeout, requests.ConnectionError)):
        return Fault.TRANSIENT

    blob = signature(exc).lower()
    if any(m in blob for m in _TRANSIENT_MARKERS):
        return Fault.TRANSIENT

    if is_parse_failure(exc):
        # Retried exactly once: a truncated download really does produce a
        # parse error that a second read fixes. An IDENTICAL second failure
        # does not, so the second one quarantines.
        return Fault.POISON if prior_error == signature(exc) else Fault.TRANSIENT

    return Fault.TERMINAL


def backoff(attempt: int, *, fault: Fault = Fault.TRANSIENT, retry_after: float | None = None) -> float:
    """Full jitter. `attempt` is 0-based."""
    delay = random.uniform(0, min(BACKOFF_BASE * 2**attempt, BACKOFF_CAP))
    if fault is Fault.THROTTLE:
        delay = max(delay, retry_after or 0.0, THROTTLE_FLOOR)
    return min(delay, BACKOFF_CAP)


def retry(
    fn: Callable[[], T],
    *,
    attempts: int = MAX_ATTEMPTS,
    prior_error: str | None = None,
    sleep: Callable[[float], None] = time.sleep,
    on_retry: Callable[[int, Fault, float, BaseException], None] | None = None,
) -> T:
    """Call `fn`, retrying only what is worth retrying.

    Raises `Abandoned` carrying the fault class. Terminal and poison failures
    do not consume attempts -- they return immediately, because the whole point
    of classifying is that four more requests would be four more failures.
    """
    last_signature = prior_error
    for attempt in range(attempts):
        try:
            return fn()
        except Exception as exc:
            fault = classify(exc, prior_error=last_signature)
            last_signature = signature(exc)
            if fault in (Fault.TERMINAL, Fault.POISON) or attempt == attempts - 1:
                raise Abandoned(fault, exc, attempt + 1) from exc
            delay = backoff(attempt, fault=fault, retry_after=retry_after_of(exc))
            if on_retry is not None:
                on_retry(attempt + 1, fault, delay, exc)
            sleep(delay)
    raise AssertionError("unreachable")  # pragma: no cover


# =============================================================================
# Circuit breaker (policy only -- the state lives in the `sources` table)
# =============================================================================

def breaker_gate(
    state: str, consecutive_failures: int, opened_at: Optional[datetime], now: datetime
) -> tuple[BreakerState, bool]:
    """`(state to persist, may we fetch?)`.

    CLOSED --5 consecutive failures--> OPEN --30 min--> HALF_OPEN --one probe-->
    CLOSED on success, OPEN on failure. Pure so it is testable without a clock
    or a database; the caller persists what it returns.
    """
    current = BreakerState(state)
    if current is BreakerState.OPEN:
        if opened_at is not None and now - opened_at >= BREAKER_COOLDOWN:
            return BreakerState.HALF_OPEN, True  # exactly one probe
        return BreakerState.OPEN, False
    # HALF_OPEN allows the probe that is already in flight to be retried rather
    # than wedging the source shut if the process died mid-probe.
    return current, True


def breaker_after(ok: bool, state: str, consecutive_failures: int) -> tuple[BreakerState, int]:
    """`(new state, new failure count)` after one fetch outcome."""
    if ok:
        return BreakerState.CLOSED, 0
    failures = consecutive_failures + 1
    if BreakerState(state) is BreakerState.HALF_OPEN or failures >= BREAKER_THRESHOLD:
        return BreakerState.OPEN, failures
    return BreakerState.CLOSED, failures


# =============================================================================
# Deadline
# =============================================================================

@dataclass
class Deadline:
    """A wall-clock budget for one run. Checked between sources, so a run that
    has overrun stops cleanly with a ledger that says so instead of overlapping
    the next scheduled one."""
    seconds: float = RUN_DEADLINE_SECONDS
    _started: float = field(default_factory=time.monotonic)

    @property
    def remaining(self) -> float:
        return self.seconds - (time.monotonic() - self._started)

    def expired(self) -> bool:
        return self.remaining <= 0

    def check(self, what: str = "run") -> None:
        if self.expired():
            raise DeadlineExceeded(f"{what} exceeded its {self.seconds:.0f}s deadline")


# =============================================================================
# Heartbeat
# =============================================================================

class Heartbeat:
    """Calls `beat()` every `interval` seconds until the block exits.

    A lease has to be shorter than "how long could this legitimately take" is
    long, or a crash wedges the row until someone notices. A heartbeat lets the
    lease be 5 minutes while a stage takes 20: the lease expires only when the
    process really is gone.
    """

    def __init__(self, beat: Callable[[], None], interval: float = 60.0):
        self._beat, self._interval = beat, interval
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _loop(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self._beat()
            except Exception:  # pragma: no cover - a failed beat is not fatal
                pass

    def __enter__(self) -> "Heartbeat":
        self._thread = threading.Thread(target=self._loop, daemon=True, name="lease-heartbeat")
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)


# =============================================================================
# Fetch bulkheads
# =============================================================================

_global_slots = threading.BoundedSemaphore(GLOBAL_FETCHES)
_host_lock = threading.Lock()
_host_gates: dict[str, threading.Lock] = {}
_host_last_fetch: dict[str, float] = {}
_robots: dict[str, tuple[RobotFileParser | None, float]] = {}


def _host_gate(host: str) -> threading.Lock:
    with _host_lock:
        return _host_gates.setdefault(host, threading.Lock())


def is_loopback(url: str) -> bool:
    """Politeness and robots.txt are courtesies to OTHER people's servers.
    Applying them to 127.0.0.1 buys nothing and costs two seconds a request."""
    return urlsplit(url).hostname in ("127.0.0.1", "localhost", "::1", "[::1]")


def robots_for(url: str, *, timeout: float = 10.0) -> RobotFileParser | None:
    """Cached robots.txt for the URL's origin. `None` when it could not be
    fetched -- an unreachable robots.txt is not a prohibition."""
    if is_loopback(url):
        return None
    scheme, host, *_ = urlsplit(url)
    origin = f"{scheme}://{host}"
    cached = _robots.get(origin)
    if cached is not None:
        return cached[0]

    parser: RobotFileParser | None = RobotFileParser()
    robots_url = urlunsplit((scheme, host, "/robots.txt", "", ""))
    try:
        response = requests.get(
            robots_url, headers={"User-Agent": USER_AGENT}, timeout=(CONNECT_TIMEOUT, timeout)
        )
        if response.status_code >= 400:
            parser = None  # 404 means "no rules", 5xx means "unknown" -- allow both
        else:
            parser.parse(response.text.splitlines())  # type: ignore[union-attr]
    except Exception:
        parser = None
    _robots[origin] = (parser, time.time())
    return parser


def crawl_delay(url: str) -> float:
    if is_loopback(url):
        return 0.0
    parser = robots_for(url)
    declared = parser.crawl_delay(USER_AGENT) if parser is not None else None
    return max(POLITENESS_SECONDS, float(declared or 0))


def check_robots(url: str) -> None:
    parser = robots_for(url)
    if parser is not None and not parser.can_fetch(USER_AGENT, url):
        raise RobotsDisallowed(f"robots.txt disallows {url}")


class _HostSlot:
    """Global cap of 4, one in flight per host, `crawl_delay` between requests
    to the same host.

    ponytail: the global slot is held across the politeness wait, so four
    threads queued on ONE host can idle all four global slots. Harmless while
    the pipeline is a single-threaded for-loop; if fetching ever goes
    concurrent, take the host gate first and the global slot second.
    """

    def __init__(self, url: str, politeness: bool = True):
        self.host = urlsplit(url).netloc
        self.url, self.politeness = url, politeness

    def __enter__(self) -> "_HostSlot":
        _global_slots.acquire()
        gate = _host_gate(self.host)
        gate.acquire()
        if self.politeness:
            wait = crawl_delay(self.url) - (time.monotonic() - _host_last_fetch.get(self.host, 0.0))
            if 0 < wait <= 60:
                time.sleep(wait)
        return self

    def __exit__(self, *exc: Any) -> None:
        _host_last_fetch[self.host] = time.monotonic()
        _host_gate(self.host).release()
        _global_slots.release()


# A challenge page is short and says so. Kept tight: a false positive
# quarantines a real source, so these must not appear in regulation prose.
_CHALLENGE_MARKERS = (
    "just a moment...", "cf-browser-verification", "cf_chl_opt", "/cdn-cgi/challenge-platform",
    "checking your browser before accessing", "attention required! | cloudflare",
    "incapsula incident id", "请开启javascript",
)
_CHALLENGE_MAX_BYTES = 64 * 1024


def looks_like_challenge(body: bytes, content_type: str = "") -> bool:
    """A WAF interstitial served with HTTP 200. Government sites do this and it
    is the only 200 the pipeline must refuse."""
    if len(body) > _CHALLENGE_MAX_BYTES or "html" not in content_type.lower():
        return False
    head = body[:_CHALLENGE_MAX_BYTES].decode("utf-8", errors="replace").lower()
    return any(marker in head for marker in _CHALLENGE_MARKERS)


def fetch_bytes(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    connect_timeout: float = CONNECT_TIMEOUT,
    read_timeout: float = READ_TIMEOUT,
    max_bytes: int = MAX_BYTES,
    politeness: bool = True,
    check_challenge: bool = True,
) -> tuple[requests.Response, bytes]:
    """One guarded GET. Returns the response and the body read under a cap.

    `raise_for_status()` first, so a 503 becomes an `HTTPError` carrying the
    status that `classify()` reads.
    """
    check_robots(url)
    with _HostSlot(url, politeness=politeness):
        response = requests.get(
            url,
            headers=headers or {"User-Agent": USER_AGENT},
            timeout=(connect_timeout, read_timeout),
            stream=True,
        )
        try:
            response.raise_for_status()
            declared = response.headers.get("Content-Length")
            if declared is not None and declared.isdigit() and int(declared) > max_bytes:
                raise ContentTooLarge(
                    f"{url} declares {int(declared)} bytes, cap is {max_bytes}"
                )
            body = _read_capped(response, max_bytes, url)
        finally:
            response.close()

    if check_challenge and looks_like_challenge(body, response.headers.get("Content-Type", "")):
        raise ChallengePage(f"{url} returned a WAF challenge page with HTTP {response.status_code}")
    return response, body


def _read_capped(response: requests.Response, max_bytes: int, url: str) -> bytes:
    """Stream, and stop at the cap. `response.content` on a 2 GB PDF is an OOM
    kill, and the process that dies takes the whole run with it.

    `read1` returns whatever has arrived. `iter_content` blocks until its chunk
    is full, so against a server sending a byte at a time no check in this loop
    would ever run.
    """
    give_up_at = time.monotonic() + TOTAL_TIMEOUT
    chunks: list[bytes] = []
    total = 0
    while True:
        try:
            chunk = response.raw.read1(64 * 1024, decode_content=True)
        except urllib3.exceptions.HTTPError as exc:  # reading raw skips requests' translation
            raise requests.ConnectionError(f"{url} failed mid-download: {exc}") from exc
        if not chunk:
            break
        if time.monotonic() > give_up_at:
            raise requests.Timeout(f"{url} still sending after {TOTAL_TIMEOUT:.0f}s")
        total += len(chunk)
        if total > max_bytes:
            raise ContentTooLarge(f"{url} exceeded {max_bytes} bytes; aborted mid-download")
        chunks.append(chunk)
    return b"".join(chunks)


__all__ = [
    "Fault", "Abandoned", "ContentTooLarge", "ChallengePage", "RobotsDisallowed",
    "DeadlineExceeded", "Deadline", "Heartbeat",
    "classify", "backoff", "retry", "signature", "status_of", "retry_after_of",
    "is_parse_failure",
    "breaker_gate", "breaker_after", "fetch_bytes", "looks_like_challenge",
    "check_robots", "crawl_delay", "robots_for", "is_loopback",
    "MAX_ATTEMPTS", "BACKOFF_BASE", "BACKOFF_CAP", "THROTTLE_FLOOR",
    "BREAKER_THRESHOLD", "BREAKER_COOLDOWN", "CONNECT_TIMEOUT", "READ_TIMEOUT",
    "MAX_BYTES", "MAX_PDF_PAGES", "POLITENESS_SECONDS", "RUN_DEADLINE_SECONDS",
    "USER_AGENT",
]
