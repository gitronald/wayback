from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import os
import random
import threading
import time
import warnings
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import datetime
from email.utils import parsedate_to_datetime
from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING, TypedDict

import requests
import tqdm
from waybackpy.cdx_utils import (
    check_collapses,
    check_filters,
    check_for_blocked_site,
    full_url,
)
from waybackpy.exceptions import WaybackError

if TYPE_CHECKING:
    import polars as pl

logger = logging.getLogger("wayback")


def _default_user_agent() -> str:
    """Name the package and its version, e.g. `wayback/0.2.0`."""
    try:
        return f"wayback/{version('wayback')}"
    except PackageNotFoundError:
        return "wayback"


DEFAULT_UA = _default_user_agent()
# Where the deprecated `save_log=True` writes when no `log_path` is given
LOG_PATH = "data/wayback-runs.jsonl"

# The CDX server's search endpoint, which every lookup queries
CDX_ENDPOINT = "https://web.archive.org/cdx/search/cdx"
# Records asked for in one request; a longer answer comes in several pages
CDX_PAGE_LIMIT = 25000

# Seconds kept between any two requests the package paces in a process
MIN_INTERVAL = 10.0
# Seconds a lookup's request may take to connect, or to send its next bytes
REQUEST_TIMEOUT = 60.0
# Retries of a lookup that was refused a connection, timed out, or got a 5xx
MAX_RETRIES = 3
# Base of the exponential backoff between retries, in seconds
BACKOFF_SECONDS = 5.0
# Longest wait a server's `Retry-After` can impose, in seconds
MAX_RETRY_AFTER = 300.0
# HTTP statuses that are retried
RETRY_STATUSES = frozenset({500, 502, 503, 504})
# Seconds every lookup is held after a 429 that names no `Retry-After`
RATE_LIMIT_PAUSE = 60.0
# Connections in a row, across lookups, that were refused or timed out before
# `ArchiveUnreachable` is raised
REFUSED_STREAK = 3
# Characters of a response body an error keeps
BODY_EXCERPT = 300

# Fields of a record from `get_url_records`, in order
RECORD_COLUMNS = [
    "urlkey",
    "timestamp",
    "original",
    "mimetype",
    "statuscode",
    "digest",
    "length",
    "archive_url",
    "raw_url",
]
# Columns of a snapshot frame from `get_url_snapshots`, in order; an empty
# result carries them too
SNAPSHOT_COLUMNS = [
    "url",
    "urlkey",
    "timestamp",
    "datetime_timestamp",
    *RECORD_COLUMNS[2:],
    "retrieved_on",
    "retrieved_dates",
]

# An event: a JSON-serializable dict whose `event` key names its shape
Event = dict[str, object]
EventHandler = Callable[[Event], None]


class CDXResponseError(WaybackError):
    """
    The CDX server answered a lookup with something other than CDX data: a
    status outside 2xx, or a 2xx body that is not CDX text. Subclasses
    waybackpy's `WaybackError`.

    Attributes:
        status (int): The response's HTTP status.
        content_type (str | None): Its `Content-Type` header.
        url (str): The request URL.
        body (str): The first `BODY_EXCERPT` characters of its body.
        retry_after (float | None): Seconds its `Retry-After` header names,
            between 0 and `MAX_RETRY_AFTER`, or `None` without a usable one.
    """

    what = "was not answered with CDX data"

    def __init__(
        self,
        status: int,
        content_type: str | None,
        url: str,
        body: str,
        retry_after: float | None = None,
    ) -> None:
        self.status = status
        self.content_type = content_type
        self.url = url
        self.body = body[:BODY_EXCERPT]
        self.retry_after = retry_after
        excerpt = " ".join(self.body.split())
        super().__init__(
            f"CDX lookup {self.what}: HTTP {status} "
            f"({content_type or 'no content type'}) from {url}: {excerpt}"
        )


class CDXRefused(CDXResponseError):
    """The CDX server refused the query (401 or 403). It is not retried."""

    what = "was refused"


class RateLimited(CDXResponseError):
    """
    The CDX server answered 429. The lookup is not retried, and every request
    the package paces in the process is held for `pause` seconds.

    Attributes:
        pause (float): Seconds the pacer is held: `retry_after`, or
            `RATE_LIMIT_PAUSE` when the response named none.
    """

    what = "was rate limited"

    def __init__(
        self,
        status: int,
        content_type: str | None,
        url: str,
        body: str,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(status, content_type, url, body, retry_after)
        self.pause = RATE_LIMIT_PAUSE if retry_after is None else retry_after


class ArchiveUnreachable(WaybackError):
    """
    Connections to the archive were refused, or timed out before they opened,
    `REFUSED_STREAK` times in a row, across lookups. Raised in place of another
    retry: the archive throttles by refusing connections, and a block can
    outlast a backoff. Stop, and wait before trying again.

    Attributes:
        streak (int): Connections refused or timed out in a row so far.
    """

    def __init__(self, streak: int, error: Exception) -> None:
        self.streak = streak
        super().__init__(
            f"{streak} connections to the archive refused or timed out in a row; "
            f"stop and wait before trying again: {error}"
        )


class _Pacer:
    """Keep a minimum gap between requests, across every caller in a process."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.clock = clock
        self.sleep = sleep
        self._last: float | None = None
        self._held_until: float | None = None
        self._lock = threading.Lock()

    def wait(self, min_interval: float) -> float:
        """
        Sleep until `min_interval` seconds have passed since the last request,
        and until any hold has ended.

        Returns:
            float: Seconds slept, 0 when there was nothing to wait for.
        """
        with self._lock:
            now = self.clock()
            ready = now
            if self._last is not None:
                ready = max(ready, self._last + min_interval)
            if self._held_until is not None:
                ready = max(ready, self._held_until)
            slept = 0.0
            if ready > now:
                slept = ready - now
                self.sleep(slept)
                now = self.clock()
            self._last = now
            return slept

    def hold(self, seconds: float) -> None:
        """Make every `wait` end no sooner than `seconds` from now."""
        with self._lock:
            until = self.clock() + seconds
            if self._held_until is None or until > self._held_until:
                self._held_until = until


class _Streak:
    """
    Count connections refused or timed out in a row, across every lookup in a
    process.
    """

    def __init__(self) -> None:
        self._count = 0
        self._lock = threading.Lock()

    def refused(self) -> int:
        """Count one more connection that did not open; returns the streak so far."""
        with self._lock:
            self._count += 1
            return self._count

    def reset(self) -> None:
        """End the streak: the archive answered."""
        with self._lock:
            self._count = 0


_pacer = _Pacer()
_refusals = _Streak()


def wait_turn(min_interval: float = MIN_INTERVAL) -> float:
    """
    Wait for this process's next turn to send the archive a request, as every
    lookup does before it starts. Call it before a request of your own to
    web.archive.org (fetching a record's `raw_url`, say), so those requests
    and the package's lookups keep one gap between them, and wait out a
    rate-limit pause together.

    Args:
        min_interval (float): Seconds to keep since the last paced request.

    Returns:
        float: Seconds slept, 0 when there was nothing to wait for.
    """
    return _pacer.wait(min_interval)


# Serializes every JsonlEventLog write in the process, so lookups that each
# build their own writer for one path cannot interleave their lines
_write_lock = threading.Lock()


class JsonlEventLog:
    """
    An event handler that appends each event to a JSON Lines file, one object
    per line, creating the file's directory when it is missing. Writes from
    every instance in a process take one lock, so threads can log to the same
    file through one writer or several.

    Args:
        path (str | os.PathLike[str]): File to append to.
        run_id (str | None): Stamped as `run_id` on every event that does not
            already carry one.
    """

    def __init__(self, path: str | os.PathLike[str], run_id: str | None = None):
        self.path = os.fspath(path)
        self.run_id = run_id

    def __call__(self, event: Event) -> None:
        if self.run_id is not None and "run_id" not in event:
            event = {**event, "run_id": self.run_id}
        line = json.dumps(event, default=str) + "\n"
        with _write_lock:
            log_dir = os.path.dirname(self.path)
            if log_dir:
                os.makedirs(log_dir, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line)


class _Emitter:
    """
    Build events and hand each to every handler; does nothing with none. Each
    handler gets its own deep copy, so a handler that edits an event changes
    nothing the lookup goes on to use. An exception a handler raises is kept
    as `handler_error` and raised on, so the lookup can tell it from its own.
    """

    def __init__(self, handlers: list[EventHandler], run_id: str | None) -> None:
        self.handlers = handlers
        self.run_id = run_id
        self.handler_error: Exception | None = None

    def __call__(self, kind: str, **fields: object) -> None:
        if not self.handlers:
            return
        event: Event = {"event": kind, "ts": _now()}
        if self.run_id is not None:
            event["run_id"] = self.run_id
        event.update(fields)
        for handler in self.handlers:
            try:
                handler(copy.deepcopy(event))
            except Exception as e:
                self.handler_error = e
                raise


def _emitter(
    on_event: EventHandler | None,
    log_path: str | os.PathLike[str] | None,
    run_id: str | None,
    save_log: bool = False,
) -> _Emitter:
    """
    The emitter a public lookup function uses: `on_event` and a
    `JsonlEventLog` at `log_path`, each when given. The deprecated
    `save_log=True` with no `log_path` logs to `LOG_PATH`. An empty
    `log_path` counts as none.
    """
    if not log_path:
        log_path = None
    if save_log:
        warnings.warn(
            "save_log is deprecated and will be removed in a later release; "
            "pass log_path= (or on_event=) to log events",
            DeprecationWarning,
            stacklevel=3,
        )
        if log_path is None:
            log_path = LOG_PATH
    handlers: list[EventHandler] = []
    if on_event is not None:
        handlers.append(on_event)
    if log_path is not None:
        handlers.append(JsonlEventLog(log_path))
    return _Emitter(handlers, run_id)


def _now() -> str:
    """The current local time, ISO 8601 with its UTC offset, to milliseconds."""
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _error_fields(error: Exception) -> dict[str, object]:
    """An error as event fields: its message and its exception type."""
    return {"error": str(error), "error_type": type(error).__name__}


def raw_url(timestamp: str, original: str) -> str:
    """
    URL of an archived page's raw copy: the `id_` form, as captured, without
    the Wayback toolbar or link rewriting.

    Args:
        timestamp (str): Capture timestamp (`YYYYMMDDhhmmss`), as in a record.
        original (str): The captured URL, as in a record's `original` field.

    Returns:
        str: `https://web.archive.org/web/<timestamp>id_/<original>`.
    """
    return f"https://web.archive.org/web/{timestamp}id_/{original}"


def _today() -> str:
    """Today's date as a Wayback timestamp (`YYYYMMDD`), read at call time."""
    return time.strftime("%Y%m%d", time.localtime())


def _resolve_filters(filters: list[str] | None, status: int | None) -> list[str]:
    """The CDX filters to send: `filters`, plus `statuscode:<status>` if given."""
    resolved = list(filters or [])
    if status is not None:
        resolved.append(f"statuscode:{status}")
    return resolved


def _is_refused_connection(error: Exception) -> bool:
    """Whether a lookup error is a connection the archive did not accept."""
    # requests' ConnectionError does not subclass the builtin one
    return isinstance(error, requests.ConnectionError | ConnectionError)


def _is_retryable(error: Exception) -> bool:
    """Whether a lookup error is worth another attempt after a backoff."""
    if _is_refused_connection(error) or isinstance(error, requests.Timeout):
        return True
    return isinstance(error, CDXResponseError) and error.status in RETRY_STATUSES


def _retry_after(value: str | None) -> float | None:
    """
    Seconds named by a `Retry-After` header value, kept between 0 and
    `MAX_RETRY_AFTER`; `None` for no header or one that names no wait.
    """
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        seconds = (when - datetime.now(when.tzinfo)).total_seconds()
    # `nan` and `inf` parse as floats but name no wait
    if not math.isfinite(seconds):
        return None
    return min(max(seconds, 0.0), MAX_RETRY_AFTER)


def _backoff(attempt: int) -> float:
    """Exponential backoff with jitter for retry number `attempt` (from 0)."""
    return BACKOFF_SECONDS * 2**attempt + random.uniform(0, BACKOFF_SECONDS)


class _Params(TypedDict):
    """A lookup's CDX parameters, as carried on its events."""

    start_timestamp: str | None
    end_timestamp: str | None
    filters: list[str]
    collapses: list[str]


def _params(
    start_timestamp: str | None,
    end_timestamp: str | None,
    filters: list[str],
    collapses: list[str] | None,
) -> _Params:
    """A lookup's CDX parameters, as carried on its events."""
    return {
        "start_timestamp": start_timestamp,
        "end_timestamp": end_timestamp,
        "filters": filters,
        "collapses": collapses or [],
    }


class _Stats:
    """What a lookup's `lookup` event reports, filled in as the lookup runs."""

    def __init__(self) -> None:
        self.attempts = 0
        self.total_waited_s = 0.0
        self.n_snapshots = 0


@contextmanager
def _lookup_event(
    emit: _Emitter,
    function: str,
    url: str,
    user_agent: str,
    params: _Params,
) -> Generator[_Stats]:
    """Emit one `lookup` event for the lookup run inside the block, as it ends."""
    stats = _Stats()
    started_at = datetime.now().astimezone()
    start = time.perf_counter()

    def finish(**fields: object) -> None:
        emit(
            "lookup",
            function=function,
            url=url,
            user_agent=user_agent,
            **params,
            started_at=started_at.isoformat(),
            duration_seconds=round(time.perf_counter() - start, 3),
            attempts=stats.attempts,
            total_waited_s=round(stats.total_waited_s, 3),
            **fields,
        )

    try:
        yield stats
    except Exception as e:
        # A handler's own exception is not the lookup's; calling the handler
        # again to report it would raise again and hide the first
        if e is not emit.handler_error:
            finish(outcome="error", **_error_fields(e))
        raise
    finish(outcome="success", n_snapshots=stats.n_snapshots)


def _send(url: str, user_agent: str, timeout: float) -> requests.Response:
    """One GET to the CDX server: the only place a lookup touches the network."""
    return requests.get(url, headers={"User-Agent": user_agent}, timeout=timeout)


def _response_error(
    kind: type[CDXResponseError], response: requests.Response, request_url: str
) -> CDXResponseError:
    """A `kind` error describing `response`."""
    return kind(
        response.status_code,
        response.headers.get("Content-Type"),
        request_url,
        response.text,
        _retry_after(response.headers.get("Retry-After")),
    )


def _cdx_text(response: requests.Response, url: str, request_url: str) -> str:
    """The response's CDX text, or the error its status or body calls for."""
    check_for_blocked_site(response, url)
    status = response.status_code
    if status in (401, 403):
        raise _response_error(CDXRefused, response, request_url)
    if status == 429:
        raise _response_error(RateLimited, response, request_url)
    # CDX data is plain text, so a body that opens a tag is an error page
    if not 200 <= status < 300 or response.text.lstrip().startswith("<"):
        raise _response_error(CDXResponseError, response, request_url)
    return response.text


def _page_lines(text: str) -> tuple[list[str], str | None]:
    """
    A page's CDX lines and the resume key it ends with, if any. A page that
    is not the last ends with a blank line and then the key.
    """
    # Only the end is trimmed: a page with no records opens with the blank
    # line. A record after a stray blank line is not a key
    lines = text.rstrip().splitlines()
    resume_key = None
    if len(lines) >= 2 and not lines[-2].strip() and _record(lines[-1]) is None:
        resume_key = lines[-1].strip()
        lines = lines[:-2]
    return [line for line in lines if line.strip()], resume_key


def _record(line: str) -> dict[str, str] | None:
    """A CDX line as a record, or `None` when it is not a CDX line."""
    fields = line.split(" ")
    if len(fields) != 7:
        return None
    urlkey, timestamp, original, mimetype, statuscode, digest, length = fields
    if len(timestamp) != 14 or not timestamp.isascii() or not timestamp.isdigit():
        return None
    return {
        "urlkey": urlkey,
        "timestamp": timestamp,
        "original": original,
        "mimetype": mimetype,
        "statuscode": statuscode,
        "digest": digest,
        "length": length,
        "archive_url": f"https://web.archive.org/web/{timestamp}/{original}",
        "raw_url": raw_url(timestamp, original),
    }


def _fetch(
    url: str,
    user_agent: str,
    params: _Params,
    timeout: float,
    min_interval: float,
    stats: _Stats,
) -> tuple[list[dict[str, str]], int]:
    """
    One attempt at a lookup: every page of the answer, as records, and the
    HTTP status of the last response. A page after the first waits its turn.
    """
    payload: dict[str, str] = {}
    if params["start_timestamp"]:
        payload["from"] = params["start_timestamp"]
    if params["end_timestamp"]:
        payload["to"] = params["end_timestamp"]
    payload["gzip"] = "false"
    # `full_url` sends every `filter<n>` as `filter` and `collapse<n>` as `collapse`
    for i, cdx_filter in enumerate(params["filters"]):
        payload[f"filter{i}"] = cdx_filter
    for i, collapse in enumerate(params["collapses"]):
        payload[f"collapse{i}"] = collapse
    payload["url"] = url.strip().replace(" ", "%20")
    payload["showResumeKey"] = "true"
    payload["limit"] = str(CDX_PAGE_LIMIT)

    records: list[dict[str, str]] = []
    while True:
        request_url = full_url(CDX_ENDPOINT, payload)
        response = _send(request_url, user_agent, timeout)
        # Any answer, a refusal included, means connections are accepted
        _refusals.reset()
        lines, resume_key = _page_lines(_cdx_text(response, url, request_url))
        for line in lines:
            record = _record(line)
            if record is None:
                raise _response_error(CDXResponseError, response, request_url)
            records.append(record)
        if resume_key is None:
            return records, response.status_code
        payload["resumeKey"] = resume_key
        stats.total_waited_s += _pacer.wait(min_interval)


def _records(
    url: str,
    user_agent: str,
    params: _Params,
    min_interval: float,
    max_retries: int,
    timeout: float,
    emit: _Emitter,
    stats: _Stats,
) -> list[dict[str, str]]:
    """
    Run one lookup, retrying what is worth retrying, and emit a `request`
    event per attempt and a `retry` event per retry. `params` come from
    `_params`, with the end timestamp and filters resolved.
    """
    # Checked once, before the lookup takes a turn or sends anything
    check_filters(params["filters"])
    check_collapses(params["collapses"])
    while True:
        stats.attempts += 1
        attempt = stats.attempts
        waited = _pacer.wait(min_interval)
        stats.total_waited_s += waited
        start = time.perf_counter()

        def request(**fields: object) -> None:
            emit(
                "request",
                url=url,
                attempt=attempt,
                waited_s=round(waited, 3),
                duration_ms=round((time.perf_counter() - start) * 1000),
                **fields,
                **params,
            )

        try:
            records, http_status = _fetch(
                url, user_agent, params, timeout, min_interval, stats
            )
        except Exception as e:
            fields = _error_fields(e)
            outcome = "error"
            streak = 0
            if isinstance(e, CDXResponseError):
                fields["http_status"] = e.status
            if isinstance(e, CDXRefused):
                outcome = "refused"
            elif isinstance(e, RateLimited):
                outcome = "rate_limited"
                # Held before the event goes out, so every lookup waits even
                # when a handler raises
                _pacer.hold(e.pause)
            elif _is_refused_connection(e):
                streak = _refusals.refused()
            elif isinstance(e, requests.ReadTimeout):
                # The connection was accepted before the answer stalled
                _refusals.reset()
            request(outcome=outcome, n_records=None, **fields)
            if streak >= REFUSED_STREAK:
                raise ArchiveUnreachable(streak, e) from e
            # Retries made so far: every attempt but the first
            if attempt - 1 >= max_retries or not _is_retryable(e):
                raise
            retry_after = e.retry_after if isinstance(e, CDXResponseError) else None
            delay = _backoff(attempt - 1) if retry_after is None else retry_after
            # The warning and the event come from one place, so they agree
            logger.warning(
                "retry %d/%d for %s in %.1fs: %s", attempt, max_retries, url, delay, e
            )
            emit(
                "retry",
                url=url,
                attempt=attempt,
                max_retries=max_retries,
                delay_s=round(delay, 3),
                retry_after=retry_after,
                **_error_fields(e),
            )
            _pacer.sleep(delay)
            stats.total_waited_s += delay
            continue
        request(
            outcome="ok" if records else "empty",
            n_records=len(records),
            http_status=http_status,
        )
        stats.n_snapshots = len(records)
        return records


def get_url_records(
    url: str,
    start_timestamp: str | None = None,
    end_timestamp: str | None = None,
    user_agent: str = DEFAULT_UA,
    filters: list[str] | None = None,
    collapses: list[str] | None = None,
    status: int | None = None,
    min_interval: float = MIN_INTERVAL,
    max_retries: int = MAX_RETRIES,
    timeout: float = REQUEST_TIMEOUT,
    on_event: EventHandler | None = None,
    log_path: str | os.PathLike[str] | None = None,
    run_id: str | None = None,
) -> list[dict[str, str]]:
    """
    Get Wayback Machine snapshots for a URL as a list of records. Needs no
    polars.

    Args:
        url (str): URL to search.
        start_timestamp (str | None): Start timestamp for the search. `None`
            (the default) sets no lower bound.
        end_timestamp (str | None): End timestamp for the search. `None` (the
            default) means today, read when the function is called.
        user_agent (str): User agent to use for the request. Defaults to
            `wayback/<version>`.
        filters (list[str] | None): CDX filters, `[!]field:regex` (e.g.
            `statuscode:200`, `!mimetype:image/.*`), sent as given.
        collapses (list[str] | None): CDX collapses (e.g. `digest`, or
            `timestamp:8` for one capture a day), sent as given.
        status (int | None): Shortcut that adds the filter
            `statuscode:<status>`.
        min_interval (float): Seconds kept since the last request this
            process paced (a lookup through any of the package's functions,
            or a `wait_turn` call) before this one starts. Retries, and the
            later pages of a long answer, wait too.
        max_retries (int): Times to retry a lookup whose connection was
            refused or timed out, or that was answered 500, 502, 503, or 504,
            with exponential backoff and jitter, or the server's `Retry-After`
            when it sends one.
        timeout (float): Seconds a request may take to connect, and to wait
            for its next bytes, before it fails with a `requests.Timeout`.
        on_event (Callable[[dict], None] | None): Called with each event the
            lookup emits: a `request` per attempt, a `retry` per retry, and a
            `lookup` as it ends. An exception it raises is not caught.
        log_path (str | os.PathLike[str] | None): Append the events to this
            JSON Lines file, as `JsonlEventLog(log_path)` would. No log is
            written unless this or `on_event` is given.
        run_id (str | None): Stamped as `run_id` on every event, to group the
            lookups of one run.

    Returns:
        list[dict[str, str]]: One dict per snapshot, with the fields in
            `RECORD_COLUMNS`; `[]` when there are none.

    Raises:
        CDXRefused: The server refused the query (401 or 403). Not retried.
        RateLimited: The server answered 429. Not retried; every request the
            package paces is held for the error's `pause` seconds.
        CDXResponseError: Any other answer that is not CDX data, once its
            retries run out. The two above are subclasses of it.
        ArchiveUnreachable: Connections were refused, or timed out before they
            opened, `REFUSED_STREAK` times in a row, across lookups.
    """
    emit = _emitter(on_event, log_path, run_id)
    if end_timestamp is None:
        end_timestamp = _today()
    params = _params(
        start_timestamp, end_timestamp, _resolve_filters(filters, status), collapses
    )
    with _lookup_event(emit, "get_url_records", url, user_agent, params) as stats:
        return _records(
            url, user_agent, params, min_interval, max_retries, timeout, emit, stats
        )


def _snapshots(
    url: str,
    start_timestamp: str | None,
    end_timestamp: str | None,
    user_agent: str,
    verbose: bool,
    filters: list[str] | None,
    collapses: list[str] | None,
    status: int | None,
    min_interval: float,
    max_retries: int,
    timeout: float,
    emit: _Emitter,
) -> pl.DataFrame:
    """`get_url_snapshots` with its emitter resolved, for reuse by the batch."""
    import polars as pl

    if end_timestamp is None:
        end_timestamp = _today()
    params = _params(
        start_timestamp, end_timestamp, _resolve_filters(filters, status), collapses
    )
    with _lookup_event(emit, "get_url_snapshots", url, user_agent, params) as stats:
        if verbose:
            print(f"processing {url}")
            print("extracting items")
        records = _records(
            url, user_agent, params, min_interval, max_retries, timeout, emit, stats
        )

        if verbose:
            print("reshaping items")
        df = pl.DataFrame(
            records, schema=dict.fromkeys(RECORD_COLUMNS, pl.String)
        ).with_columns(
            pl.col("timestamp")
            .str.strptime(pl.Datetime, "%Y%m%d%H%M%S")
            .alias("datetime_timestamp"),
            pl.lit(datetime.now()).alias("retrieved_on"),
            pl.lit(f"{start_timestamp or ''}-{end_timestamp}").alias("retrieved_dates"),
            pl.lit(url).alias("url"),
        )
        return df.select(SNAPSHOT_COLUMNS)


def get_url_snapshots(
    url: str,
    start_timestamp: str | None = None,
    end_timestamp: str | None = None,
    user_agent: str = DEFAULT_UA,
    verbose: bool = True,
    save_log: bool = False,
    log_path: str | os.PathLike[str] | None = None,
    filters: list[str] | None = None,
    collapses: list[str] | None = None,
    status: int | None = None,
    min_interval: float = MIN_INTERVAL,
    max_retries: int = MAX_RETRIES,
    timeout: float = REQUEST_TIMEOUT,
    on_event: EventHandler | None = None,
    run_id: str | None = None,
) -> pl.DataFrame:
    """
    Get Wayback Machine snapshots for a given URL as a DataFrame, built on
    `get_url_records`.

    Args:
        url (str): URL to search.
        start_timestamp (str | None): Start timestamp for the search. `None`
            (the default) sets no lower bound.
        end_timestamp (str | None): End timestamp for the search. `None` (the
            default) means today, read when the function is called.
        user_agent (str): User agent to use for the request. Defaults to
            `wayback/<version>`.
        verbose (bool): Whether to print progress.
        save_log (bool): Deprecated; pass `log_path` instead. `True` logs the
            events to `log_path`, or to `LOG_PATH` (`data/wayback-runs.jsonl`,
            relative to the working directory) when no path is given, and
            raises a `DeprecationWarning`.
        log_path, on_event, run_id: As in `get_url_records`.
        filters, collapses, status, min_interval, max_retries, timeout: As
            in `get_url_records`.

    Returns:
        pl.DataFrame: One row per snapshot, with the columns in
            `SNAPSHOT_COLUMNS`. No snapshots gives zero rows with the same
            columns.

    Raises:
        As `get_url_records` does.
    """
    emit = _emitter(on_event, log_path, run_id, save_log=save_log)
    return _snapshots(
        url,
        start_timestamp,
        end_timestamp,
        user_agent,
        verbose,
        filters,
        collapses,
        status,
        min_interval,
        max_retries,
        timeout,
        emit,
    )


def get_url_list_snapshots(
    urls: list[str],
    start_timestamp: str | None = None,
    end_timestamp: str | None = None,
    output_directory: str | None = None,
    sleep_time: int = 5,
    verbose: bool = False,
    save_log: bool = False,
    log_path: str | os.PathLike[str] | None = None,
    filters: list[str] | None = None,
    collapses: list[str] | None = None,
    status: int | None = None,
    min_interval: float = MIN_INTERVAL,
    max_retries: int = MAX_RETRIES,
    timeout: float = REQUEST_TIMEOUT,
    on_event: EventHandler | None = None,
    run_id: str | None = None,
) -> None:
    """
    Process a list of URLs to collect Wayback snapshots and save to
    individual files with unique IDs as filenames.

    Args:
        urls (list): List of URLs to process.
        start_timestamp (str | None): Start timestamp for the search. `None`
            (the default) sets no lower bound.
        end_timestamp (str | None): End timestamp for the search. `None` (the
            default) means today, read once when the function is called, so
            every URL in the run shares it.
        output_directory (str): Directory to save the output files.
        sleep_time (int): Number of seconds to sleep after each URL, on top of
            the `min_interval` kept between lookups.
        verbose (bool): Whether to print progress.
        save_log (bool): Deprecated; as in `get_url_snapshots`.
        log_path, on_event, run_id: As in `get_url_records`. Each URL's
            lookup emits its own events, and the run ends with a `batch`
            event: settings, counts, and per-URL outcomes.
        filters, collapses, status, min_interval, max_retries, timeout: As
            in `get_url_records`, applied to every URL.

    A URL with no snapshots gets a header-only CSV. An error on one URL is
    printed and the run goes on, except for `ArchiveUnreachable`: the run
    stops there, emits its `batch` event with `stopped` naming the error, and
    raises it, since each further URL would be one more connection that does
    not open.

    Raises:
        ArchiveUnreachable: Connections were refused, or timed out before they
            opened, `REFUSED_STREAK` times in a row. URLs after the one it
            stopped on were not looked up.
    """
    assert output_directory is not None, "output_directory must be specified"
    emit = _emitter(on_event, log_path, run_id, save_log=save_log)
    if end_timestamp is None:
        end_timestamp = _today()
    if not os.path.exists(output_directory):
        os.makedirs(output_directory)

    started_at = datetime.now().astimezone()
    results: list[dict[str, object]] = []
    unreachable: ArchiveUnreachable | None = None
    for url in tqdm.tqdm(urls):
        # Create a hash of the URL for the filename
        url_hash = hashlib.md5(url.encode()).hexdigest()
        output_path = os.path.join(output_directory, url_hash + ".csv")

        # Check if the file already exists
        if os.path.exists(output_path):
            print(f"Data for {url} already exists. Skipping.")
            results.append(
                {"url": url, "output_path": output_path, "status": "skipped"}
            )
            continue

        try:
            df = _snapshots(
                url,
                start_timestamp,
                end_timestamp,
                DEFAULT_UA,
                verbose,
                filters,
                collapses,
                status,
                min_interval,
                max_retries,
                timeout,
                emit,
            )
            df.write_csv(output_path)
            if verbose:
                print(f"saved to: {output_path}")
            results.append(
                {
                    "url": url,
                    "output_path": output_path,
                    "status": "saved",
                    "n_snapshots": len(df),
                }
            )
        except Exception as e:
            print(f"error on {url}: {e}")
            results.append(
                {
                    "url": url,
                    "output_path": output_path,
                    "status": "error",
                    "error": str(e),
                }
            )
            if isinstance(e, ArchiveUnreachable):
                unreachable = e
                break
        time.sleep(sleep_time)

    duration = (datetime.now().astimezone() - started_at).total_seconds()
    statuses = [r["status"] for r in results]
    emit(
        "batch",
        function="get_url_list_snapshots",
        n_urls=len(urls),
        **_params(
            start_timestamp, end_timestamp, _resolve_filters(filters, status), collapses
        ),
        output_directory=output_directory,
        sleep_time=sleep_time,
        min_interval=min_interval,
        started_at=started_at.isoformat(),
        duration_seconds=round(duration, 3),
        n_saved=statuses.count("saved"),
        n_skipped=statuses.count("skipped"),
        n_errors=statuses.count("error"),
        results=results,
        **({"stopped": type(unreachable).__name__} if unreachable else {}),
    )
    if unreachable is not None:
        raise unreachable
