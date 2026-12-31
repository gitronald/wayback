"""Tests for wayback. No test touches the network: the CDX request is faked."""

import csv
import hashlib
import json
import subprocess
import sys
import textwrap
import threading
import warnings
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import parse_qsl, urlsplit

import polars as pl
import pytest
import requests
from waybackpy.exceptions import BlockedSiteError, WaybackError

import wayback
from wayback import wayback as wb


def _snapshot(timestamp: str, original: str = "https://example.com/") -> str:
    """One line of a CDX answer."""
    return f"com,example)/ {timestamp} {original} text/html 200 {'A' * 32} 1234"


def _response(
    status: int = 200,
    body: str = "",
    retry_after: str | None = None,
    content_type: str = "text/plain",
) -> requests.Response:
    """A response as the CDX server would send it."""
    response = requests.Response()
    response.status_code = status
    response._content = body.encode()
    response.encoding = "utf-8"
    response.headers["Content-Type"] = content_type
    if retry_after is not None:
        response.headers["Retry-After"] = retry_after
    return response


# The page the CDX server sends when it refuses a query
FORBIDDEN_HTML = """<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 3.2 Final//EN">
<title>403 Forbidden</title>
<h1>Forbidden</h1>
<p>This type of CDX query requires authorization.</p>
"""


class FakeCDX:
    """Stand-in for the CDX server: records each request and answers it."""

    calls: ClassVar[list[dict[str, Any]]] = []
    rows: ClassVar[list[str]] = []
    # URLs whose connection is refused, and URLs answered 403
    refuse: ClassVar[set[str]] = set()
    forbid: ClassVar[set[str]] = set()
    # One per request, in order, before any request is answered from `rows`:
    # an exception is raised, a response is returned
    errors: ClassVar[list[Exception | requests.Response]] = []

    @staticmethod
    def send(url: str, user_agent: str, timeout: float) -> requests.Response:
        query = parse_qsl(urlsplit(url).query)
        sent = dict(query)
        FakeCDX.calls.append(
            {
                "request_url": url,
                "url": sent["url"],
                "user_agent": user_agent,
                "timeout": timeout,
                "start_timestamp": sent.get("from"),
                "end_timestamp": sent.get("to"),
                "filters": [v for k, v in query if k == "filter"],
                "collapses": [v for k, v in query if k == "collapse"],
                "resume_key": sent.get("resumeKey"),
            }
        )
        if sent["url"] in FakeCDX.refuse:
            raise ConnectionError("refused")
        if sent["url"] in FakeCDX.forbid:
            return _response(403, FORBIDDEN_HTML, content_type="text/html")
        if FakeCDX.errors:
            answer = FakeCDX.errors.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return _response(body="\n".join(FakeCDX.rows))


class FakeClock:
    """A clock that only moves when the code under test sleeps."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    """
    Give every test a fresh pacer on a fake clock, so nothing really sleeps,
    and a fresh count of refused connections.
    """
    fake = FakeClock()
    monkeypatch.setattr(wb, "_pacer", wb._Pacer(clock=fake.time, sleep=fake.sleep))
    monkeypatch.setattr(wb, "_refusals", wb._Streak())
    return fake


@pytest.fixture
def fake_cdx(monkeypatch: pytest.MonkeyPatch) -> type[FakeCDX]:
    FakeCDX.calls = []
    FakeCDX.rows = []
    FakeCDX.refuse = set()
    FakeCDX.forbid = set()
    FakeCDX.errors = []
    monkeypatch.setattr(wb, "_send", FakeCDX.send)
    return FakeCDX


def _skip_url(output_directory: Path, url: str) -> None:
    """Pre-create a URL's output file so the batch skips it."""
    output_directory.mkdir(exist_ok=True)
    url_hash = hashlib.md5(url.encode()).hexdigest()
    (output_directory / f"{url_hash}.csv").write_text("url\n")


def test_public_api() -> None:
    assert callable(wayback.get_url_snapshots)
    assert callable(wayback.get_url_list_snapshots)
    assert wayback.SNAPSHOT_COLUMNS == wb.SNAPSHOT_COLUMNS
    assert callable(wayback.get_url_records)
    assert callable(wayback.raw_url)
    assert callable(wayback.wait_turn)
    for error in (wayback.CDXRefused, wayback.RateLimited):
        assert issubclass(error, wayback.CDXResponseError)
    for error in (wayback.CDXResponseError, wayback.ArchiveUnreachable):
        assert issubclass(error, WaybackError)
    assert set(wayback.__all__) <= set(dir(wayback))


# Run log and events


def _events(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def _kinds(events: list[dict[str, object]]) -> list[object]:
    return [e["event"] for e in events]


def test_defaults_write_no_log(tmp_path, monkeypatch, fake_cdx) -> None:
    monkeypatch.chdir(tmp_path)
    wayback.get_url_records("example.com")
    wayback.get_url_snapshots("example.com", verbose=False)
    _skip_url(tmp_path / "snapshots", "example.com")
    wayback.get_url_list_snapshots(
        ["example.com"],
        "20200101",
        "20201231",
        output_directory=str(tmp_path / "snapshots"),
        sleep_time=0,
    )
    assert not (tmp_path / "data").exists()


def test_log_path_alone_turns_the_log_on(tmp_path, monkeypatch, fake_cdx) -> None:
    monkeypatch.chdir(tmp_path)
    fake_cdx.rows = [_snapshot("20200101000000")]
    log_path = tmp_path / "logs" / "runs.jsonl"
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # no deprecation warning without save_log
        wayback.get_url_snapshots("example.com", verbose=False, log_path=log_path)
    events = _events(log_path)
    assert _kinds(events) == ["request", "lookup"]
    lookup = events[-1]
    assert lookup["function"] == "get_url_snapshots"
    assert lookup["outcome"] == "success"
    assert lookup["n_snapshots"] == 1
    assert not (tmp_path / "data").exists()


def test_records_log_path(tmp_path, fake_cdx) -> None:
    log_path = tmp_path / "runs.jsonl"
    wayback.get_url_records("example.com", log_path=str(log_path))
    events = _events(log_path)
    assert _kinds(events) == ["request", "lookup"]
    assert events[0]["outcome"] == "empty"
    assert events[1]["function"] == "get_url_records"
    assert events[1]["n_snapshots"] == 0


def test_save_log_is_deprecated(tmp_path, fake_cdx) -> None:
    log_path = tmp_path / "runs.jsonl"
    with pytest.warns(DeprecationWarning, match="save_log is deprecated"):
        wayback.get_url_snapshots(
            "example.com", verbose=False, save_log=True, log_path=str(log_path)
        )
    assert _kinds(_events(log_path)) == ["request", "lookup"]


def test_save_log_without_path_writes_log_path_default(
    tmp_path, monkeypatch, fake_cdx
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.warns(DeprecationWarning):
        wayback.get_url_snapshots("example.com", verbose=False, save_log=True)
    lookup = _events(tmp_path / wb.LOG_PATH)[-1]
    assert lookup["function"] == "get_url_snapshots"
    assert lookup["n_snapshots"] == 0


def test_lookup_event_keeps_the_run_log_fields(fake_cdx) -> None:
    events: list[dict[str, object]] = []
    wayback.get_url_snapshots(
        "example.com",
        "20200101",
        "20201231",
        verbose=False,
        status=200,
        collapses=["digest"],
        on_event=events.append,
    )
    lookup = events[-1]
    # Every field the v0.2.0 run log wrote, plus the new ones
    assert {
        "function",
        "url",
        "start_timestamp",
        "end_timestamp",
        "user_agent",
        "filters",
        "collapses",
        "started_at",
        "duration_seconds",
        "outcome",
        "n_snapshots",
        "attempts",
        "total_waited_s",
        "event",
        "ts",
    } <= set(lookup)
    assert lookup["filters"] == ["statuscode:200"]
    assert lookup["collapses"] == ["digest"]
    assert lookup["attempts"] == 1
    assert "run_id" not in lookup


def test_request_event(fake_cdx) -> None:
    fake_cdx.rows = [_snapshot("20200101000000"), _snapshot("20210101000000")]
    events: list[dict[str, object]] = []
    wayback.get_url_records(
        "example.com", "20200101", "20211231", on_event=events.append
    )
    request = events[0]
    assert request["event"] == "request"
    assert request["url"] == "example.com"
    assert request["attempt"] == 1
    assert request["waited_s"] == 0
    assert isinstance(request["duration_ms"], int) and request["duration_ms"] >= 0
    assert request["outcome"] == "ok"
    assert request["n_records"] == 2
    assert request["http_status"] == 200
    assert request["start_timestamp"] == "20200101"
    assert request["end_timestamp"] == "20211231"
    assert request["filters"] == [] and request["collapses"] == []
    assert "error" not in request


def test_errors_are_logged_and_raised(fake_cdx) -> None:
    fake_cdx.errors = [ValueError("bad filter")]
    events: list[dict[str, object]] = []
    with pytest.raises(ValueError):
        wayback.get_url_records("example.com", on_event=events.append)
    assert _kinds(events) == ["request", "lookup"]
    for event in events:
        assert event["error"] == "bad filter"
        assert event["error_type"] == "ValueError"
    assert events[0]["outcome"] == "error"
    assert events[0]["n_records"] is None
    assert "http_status" not in events[0]  # there was no response
    assert events[1]["outcome"] == "error"


def test_pacer_wait_is_reported(clock, fake_cdx) -> None:
    events: list[dict[str, object]] = []
    wayback.get_url_records("example.com", min_interval=5)
    clock.now += 2
    wayback.get_url_records("example.com", min_interval=5, on_event=events.append)
    assert events[0]["waited_s"] == pytest.approx(3)
    assert events[1]["total_waited_s"] == pytest.approx(3)


def test_run_id_is_stamped_on_every_event(tmp_path, fake_cdx) -> None:
    events: list[dict[str, object]] = []
    wayback.get_url_records("example.com", on_event=events.append, run_id="r1")
    assert {e["run_id"] for e in events} == {"r1"}


def test_on_event_and_log_path_both_get_events(tmp_path, fake_cdx) -> None:
    events: list[dict[str, object]] = []
    log_path = tmp_path / "runs.jsonl"
    wayback.get_url_records("example.com", on_event=events.append, log_path=log_path)
    assert events == _events(log_path)


def test_jsonl_event_log_round_trip(tmp_path) -> None:
    path = tmp_path / "nested" / "events.jsonl"
    log = wayback.JsonlEventLog(path, run_id="r2")
    log({"event": "request", "url": "a"})
    log({"event": "lookup", "url": "a", "run_id": "own"})
    assert _events(path) == [
        {"event": "request", "url": "a", "run_id": "r2"},
        {"event": "lookup", "url": "a", "run_id": "own"},
    ]


def test_batch_run_log(tmp_path) -> None:
    url = "example.com"
    output_directory = tmp_path / "snapshots"
    _skip_url(output_directory, url)
    log_path = tmp_path / "runs.jsonl"

    wayback.get_url_list_snapshots(
        urls=[url],
        start_timestamp="20200101",
        end_timestamp="20201231",
        output_directory=str(output_directory),
        sleep_time=0,
        log_path=str(log_path),
    )

    events = _events(log_path)
    assert _kinds(events) == ["batch"]
    entry = events[0]
    assert entry["function"] == "get_url_list_snapshots"
    assert entry["n_urls"] == 1
    assert entry["n_saved"] == 0
    assert entry["n_skipped"] == 1
    assert entry["n_errors"] == 0
    assert entry["results"][0]["status"] == "skipped"
    assert entry["started_at"] and entry["duration_seconds"] >= 0


# Request arguments


def test_default_user_agent_names_the_package(fake_cdx) -> None:
    assert wb.DEFAULT_UA.startswith("wayback/")
    wayback.get_url_snapshots("example.com", verbose=False)
    assert fake_cdx.calls[0]["user_agent"] == wb.DEFAULT_UA


def test_user_agent_without_metadata(monkeypatch) -> None:
    def missing(name: str) -> str:
        raise wb.PackageNotFoundError(name)

    monkeypatch.setattr(wb, "version", missing)
    assert wb._default_user_agent() == "wayback"


def test_end_timestamp_resolves_at_call_time(monkeypatch, fake_cdx) -> None:
    days = iter(["20261106", "20261107"])
    monkeypatch.setattr(wb, "_today", lambda: next(days))
    wayback.get_url_snapshots("example.com", verbose=False)
    wayback.get_url_snapshots("example.com", verbose=False)
    assert [c["end_timestamp"] for c in fake_cdx.calls] == ["20261106", "20261107"]


def test_start_timestamp_defaults_to_no_bound(fake_cdx) -> None:
    wayback.get_url_snapshots("example.com", verbose=False)
    assert fake_cdx.calls[0]["start_timestamp"] is None


def test_list_timestamps_default_and_share_one_day(
    tmp_path, monkeypatch, fake_cdx
) -> None:
    days = iter(["20261106", "20261107"])
    monkeypatch.setattr(wb, "_today", lambda: next(days))
    wayback.get_url_list_snapshots(
        ["example.com", "example.org"],
        output_directory=str(tmp_path / "snapshots"),
        sleep_time=0,
    )
    assert [c["start_timestamp"] for c in fake_cdx.calls] == [None, None]
    assert [c["end_timestamp"] for c in fake_cdx.calls] == ["20261106", "20261106"]


# Result shape


def test_snapshot_columns(fake_cdx) -> None:
    fake_cdx.rows = [_snapshot("20200101000000"), _snapshot("20200102000000")]
    df = wayback.get_url_snapshots("example.com", "20200101", "20201231", verbose=False)
    assert list(df.columns) == wb.SNAPSHOT_COLUMNS
    assert len(df) == 2
    assert df["url"].to_list() == ["example.com", "example.com"]
    assert df["retrieved_dates"][0] == "20200101-20201231"


def test_empty_result_has_no_rows(fake_cdx) -> None:
    df = wayback.get_url_snapshots("example.com", verbose=False)
    assert len(df) == 0
    assert list(df.columns) == wb.SNAPSHOT_COLUMNS
    assert df.schema["datetime_timestamp"] == pl.Datetime
    assert df.schema["retrieved_on"] == pl.Datetime


def test_batch_writes_header_only_csv_for_empty(tmp_path, fake_cdx) -> None:
    url = "example.com"
    wayback.get_url_list_snapshots(
        [url],
        "20200101",
        "20201231",
        output_directory=str(tmp_path),
        sleep_time=0,
    )
    url_hash = hashlib.md5(url.encode()).hexdigest()
    with open(tmp_path / f"{url_hash}.csv", newline="") as f:
        rows = list(csv.reader(f))
    assert rows == [wb.SNAPSHOT_COLUMNS]


def test_batch_records_saved_and_error(tmp_path, fake_cdx) -> None:
    fake_cdx.rows = [_snapshot("20200101000000")]
    fake_cdx.forbid = {"b.example"}
    log_path = tmp_path / "runs.jsonl"
    wayback.get_url_list_snapshots(
        ["a.example", "b.example"],
        "20200101",
        "20201231",
        output_directory=str(tmp_path / "out"),
        sleep_time=0,
        log_path=str(log_path),
    )
    events = _events(log_path)
    lookups = [e for e in events if e["event"] == "lookup"]
    assert [e["outcome"] for e in lookups] == ["success", "error"]
    entry = events[-1]
    assert entry["event"] == "batch"
    assert [r["status"] for r in entry["results"]] == ["saved", "error"]
    assert entry["results"][0]["n_snapshots"] == 1


# Filters and collapses


def test_filters_collapses_and_status_reach_cdx(fake_cdx) -> None:
    filters = ["!mimetype:image/.*"]
    wayback.get_url_snapshots(
        "example.com",
        verbose=False,
        filters=filters,
        collapses=["digest"],
        status=200,
    )
    call = fake_cdx.calls[0]
    assert call["filters"] == ["!mimetype:image/.*", "statuscode:200"]
    assert call["collapses"] == ["digest"]
    assert filters == ["!mimetype:image/.*"]  # the caller's list is not changed


def test_no_filters_by_default(fake_cdx) -> None:
    wayback.get_url_records("example.com", min_interval=0)
    assert fake_cdx.calls[0]["filters"] == []
    assert fake_cdx.calls[0]["collapses"] == []


def test_batch_passes_filters(tmp_path, fake_cdx) -> None:
    wayback.get_url_list_snapshots(
        ["example.com"],
        "20200101",
        "20201231",
        output_directory=str(tmp_path),
        sleep_time=0,
        status=200,
        collapses=["digest"],
    )
    assert fake_cdx.calls[0]["filters"] == ["statuscode:200"]
    assert fake_cdx.calls[0]["collapses"] == ["digest"]


# Records and raw copies


def test_raw_url() -> None:
    assert (
        wayback.raw_url("20200101000000", "https://example.com/a?b=1")
        == "https://web.archive.org/web/20200101000000id_/https://example.com/a?b=1"
    )


def test_records_empty(fake_cdx) -> None:
    assert wayback.get_url_records("example.com") == []


def test_records_rows(fake_cdx) -> None:
    fake_cdx.rows = [_snapshot("20200101000000")]
    (record,) = wayback.get_url_records("example.com")
    assert list(record) == wb.RECORD_COLUMNS
    assert record["timestamp"] == "20200101000000"
    assert record["raw_url"] == wayback.raw_url(
        "20200101000000", "https://example.com/"
    )
    assert record["archive_url"] == (
        "https://web.archive.org/web/20200101000000/https://example.com/"
    )
    assert all(isinstance(v, str) for v in record.values())


def test_snapshots_match_records(fake_cdx) -> None:
    fake_cdx.rows = [_snapshot("20200101000000"), _snapshot("20200102000000")]
    records = wayback.get_url_records("example.com")
    df = wayback.get_url_snapshots("example.com", verbose=False)
    assert df.select(wb.RECORD_COLUMNS).to_dicts() == records
    assert str(df["datetime_timestamp"][1]) == "2020-01-02 00:00:00"


def test_records_import_without_polars() -> None:
    script = textwrap.dedent(
        """
        import sys
        sys.modules["polars"] = None  # any import of polars now fails

        import requests

        import wayback
        from wayback import wayback as wb

        def send(url, user_agent, timeout):
            response = requests.Response()
            response.status_code = 200
            response._content = b""
            return response

        wb._send = send
        assert wayback.get_url_records("example.com", min_interval=0) == []
        try:
            wayback.get_url_snapshots("example.com", verbose=False)
        except ImportError:
            print("ok")
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "ok"


# Pacing


def test_pacer_keeps_the_gap(clock, fake_cdx) -> None:
    wayback.get_url_records("example.com", min_interval=5)
    assert clock.sleeps == []  # the first lookup does not wait
    clock.now += 2
    wayback.get_url_records("example.com", min_interval=5)
    assert clock.sleeps == [pytest.approx(3)]
    clock.now += 10
    wayback.get_url_records("example.com", min_interval=5)
    assert clock.sleeps == [pytest.approx(3)]  # the gap had already passed


def test_pacer_spans_functions(clock, fake_cdx) -> None:
    wayback.get_url_records("example.com")
    wayback.get_url_snapshots("example.com", verbose=False)
    assert clock.sleeps == [pytest.approx(wb.MIN_INTERVAL)]


# Retries


@pytest.fixture
def flaky(monkeypatch: pytest.MonkeyPatch, fake_cdx: type[FakeCDX]) -> type[FakeCDX]:
    """The fake CDX client with one snapshot to return and no backoff jitter."""
    fake_cdx.rows = [_snapshot("20200101000000")]
    monkeypatch.setattr(wb.random, "uniform", lambda a, b: 0.0)
    return fake_cdx


def test_refused_then_success_retries_once(clock, flaky, caplog) -> None:
    flaky.errors = [requests.ConnectionError("[Errno 111] Connection refused")]
    records = wayback.get_url_records("example.com", min_interval=0)
    assert len(records) == 1
    assert len(flaky.calls) == 2
    assert clock.sleeps == [wb.BACKOFF_SECONDS]
    assert "retry 1/3 for example.com" in caplog.text


def test_retries_give_up_after_max_retries(clock, flaky) -> None:
    flaky.errors = [requests.ReadTimeout("timed out") for _ in range(3)]
    with pytest.raises(requests.ReadTimeout):
        wayback.get_url_records("example.com", min_interval=0, max_retries=2)
    assert len(flaky.calls) == 3
    assert clock.sleeps == [wb.BACKOFF_SECONDS, wb.BACKOFF_SECONDS * 2]


def test_retry_after_is_honored(clock, flaky) -> None:
    flaky.errors = [_response(503, retry_after="42")]
    wayback.get_url_records("example.com", min_interval=0)
    assert clock.sleeps == [42.0]


def test_retry_after_http_date(clock, flaky) -> None:
    flaky.errors = [_response(503, retry_after="Wed, 21 Oct 2015 07:28:00 GMT")]
    wayback.get_url_records("example.com", min_interval=0)
    assert clock.sleeps == [0.0]  # a date in the past means retry now


@pytest.mark.parametrize("status", sorted(wb.RETRY_STATUSES))
def test_server_error_then_success_retries_once(clock, flaky, status) -> None:
    flaky.errors = [_response(status, "<html>try later</html>")]
    assert len(wayback.get_url_records("example.com", min_interval=0)) == 1
    assert len(flaky.calls) == 2
    assert clock.sleeps == [wb.BACKOFF_SECONDS]


def test_server_errors_give_up_with_a_response_error(clock, flaky) -> None:
    flaky.errors = [_response(503) for _ in range(2)]
    with pytest.raises(wayback.CDXResponseError) as info:
        wayback.get_url_records("example.com", min_interval=0, max_retries=1)
    assert info.value.status == 503
    assert not isinstance(info.value, wayback.CDXRefused | wayback.RateLimited)
    assert len(flaky.calls) == 2


@pytest.mark.parametrize("retry_after", ["86400", "Fri, 01 Jan 9999 00:00:00 GMT"])
def test_long_retry_after_is_capped(clock, flaky, retry_after) -> None:
    flaky.errors = [_response(503, retry_after=retry_after)]
    wayback.get_url_records("example.com", min_interval=0)
    assert clock.sleeps == [wb.MAX_RETRY_AFTER]


@pytest.mark.parametrize("retry_after", ["soon", "nan", "inf", "1e999"])
def test_unparseable_retry_after_falls_back_to_backoff(
    clock, flaky, retry_after
) -> None:
    flaky.errors = [_response(503, retry_after=retry_after)]
    wayback.get_url_records("example.com", min_interval=0)
    assert clock.sleeps == [wb.BACKOFF_SECONDS]


def test_other_errors_are_not_retried(clock, flaky) -> None:
    flaky.errors = [ValueError("bad filter")]
    with pytest.raises(ValueError):
        wayback.get_url_records("example.com", min_interval=0)
    assert len(flaky.calls) == 1
    assert clock.sleeps == []


def test_not_found_is_a_response_error_and_not_retried(clock, flaky) -> None:
    flaky.errors = [_response(404, "not here")]
    with pytest.raises(wayback.CDXResponseError) as info:
        wayback.get_url_records("example.com", min_interval=0)
    assert info.value.status == 404
    assert len(flaky.calls) == 1
    assert clock.sleeps == []


def test_retry_events(clock, flaky, caplog) -> None:
    flaky.errors = [requests.ConnectionError("[Errno 111] Connection refused")]
    events: list[dict[str, object]] = []
    wayback.get_url_records("example.com", min_interval=0, on_event=events.append)
    assert _kinds(events) == ["request", "retry", "request", "lookup"]
    first, retry, second, lookup = events
    assert first["outcome"] == "error" and first["attempt"] == 1
    assert first["error_type"] == "ConnectionError"
    assert retry["attempt"] == 1 and retry["max_retries"] == wb.MAX_RETRIES
    assert retry["delay_s"] == wb.BACKOFF_SECONDS
    assert retry["retry_after"] is None
    assert retry["error"] == "[Errno 111] Connection refused"
    assert second["outcome"] == "ok" and second["attempt"] == 2
    assert "http_status" not in first and second["http_status"] == 200
    assert lookup["attempts"] == 2
    assert lookup["total_waited_s"] == wb.BACKOFF_SECONDS
    # The warning says the same as the event
    assert "retry 1/3 for example.com in 5.0s" in caplog.text


def test_retry_event_carries_retry_after(clock, flaky) -> None:
    flaky.errors = [_response(503, retry_after="42")]
    events: list[dict[str, object]] = []
    wayback.get_url_records("example.com", min_interval=0, on_event=events.append)
    first, retry = events[0], events[1]
    assert first["outcome"] == "error" and first["http_status"] == 503
    assert retry["retry_after"] == 42.0 and retry["delay_s"] == 42.0
    assert retry["error_type"] == "CDXResponseError"


def test_final_failure_events(clock, flaky) -> None:
    flaky.errors = [requests.ReadTimeout("refused") for _ in range(3)]
    events: list[dict[str, object]] = []
    with pytest.raises(requests.ReadTimeout):
        wayback.get_url_records(
            "example.com", min_interval=0, max_retries=2, on_event=events.append
        )
    assert _kinds(events) == [
        "request",
        "retry",
        "request",
        "retry",
        "request",
        "lookup",
    ]
    lookup = events[-1]
    assert lookup["outcome"] == "error" and lookup["attempts"] == 3
    assert lookup["error"] == "refused"
    assert lookup["total_waited_s"] == wb.BACKOFF_SECONDS * 3


# Review follow-up


def test_empty_log_path_counts_as_none(tmp_path, monkeypatch, fake_cdx) -> None:
    monkeypatch.chdir(tmp_path)
    wayback.get_url_records("example.com", log_path="")
    assert list(tmp_path.iterdir()) == []
    with pytest.warns(DeprecationWarning):
        wayback.get_url_snapshots(
            "example.com", verbose=False, save_log=True, log_path=""
        )
    assert _kinds(_events(tmp_path / wb.LOG_PATH)) == ["request", "lookup"]


def test_raising_handler_is_not_called_again(clock, flaky) -> None:
    flaky.errors = [ValueError("bad filter")]
    calls: list[object] = []

    def handler(event: dict[str, object]) -> None:
        calls.append(event["event"])
        raise OSError("disk full")

    with pytest.raises(OSError, match="disk full") as info:
        wayback.get_url_records("example.com", min_interval=0, on_event=handler)
    assert calls == ["request"]
    # The lookup's own error is kept as the context of the handler's
    assert isinstance(info.value.__context__, ValueError)


def test_raising_handler_on_success_is_not_called_again(flaky) -> None:
    calls: list[object] = []

    def handler(event: dict[str, object]) -> None:
        calls.append(event["event"])
        raise OSError("disk full")

    with pytest.raises(OSError):
        wayback.get_url_records("example.com", min_interval=0, on_event=handler)
    assert calls == ["request"]


def test_handler_edits_do_not_reach_the_lookup(clock, flaky) -> None:
    flaky.errors = [requests.ConnectionError("refused")]
    collapses = ["digest"]

    def handler(event: dict[str, Any]) -> None:
        if event["event"] == "request":
            event["filters"].append("statuscode:404")
            event["collapses"].clear()

    wayback.get_url_records(
        "example.com",
        status=200,
        collapses=collapses,
        min_interval=0,
        on_event=handler,
    )
    assert [c["filters"] for c in flaky.calls] == [["statuscode:200"]] * 2
    assert [c["collapses"] for c in flaky.calls] == [["digest"]] * 2
    assert collapses == ["digest"]


def test_writers_share_one_lock(tmp_path) -> None:
    path = tmp_path / "events.jsonl"
    big = "x" * 100_000  # far past a write buffer, so a line takes several writes

    def write(n: int) -> None:
        log = wayback.JsonlEventLog(path)  # a writer per thread, as each lookup has
        for i in range(10):
            log({"event": "request", "thread": n, "i": i, "pad": big})

    threads = [threading.Thread(target=write, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    events = _events(path)
    assert len(events) == 80
    assert {(e["thread"], e["i"]) for e in events} == {
        (n, i) for n in range(8) for i in range(10)
    }


def test_batch_event_params(tmp_path, fake_cdx) -> None:
    events: list[dict[str, Any]] = []
    wayback.get_url_list_snapshots(
        ["a.example"],
        "20200101",
        "20201231",
        output_directory=str(tmp_path / "out"),
        sleep_time=0,
        status=200,
        collapses=["digest"],
        on_event=events.append,
    )
    lookup, batch = events[-2], events[-1]
    keys = ("start_timestamp", "end_timestamp", "filters", "collapses")
    assert {k: batch[k] for k in keys} == {k: lookup[k] for k in keys}


# The request the package makes


def test_request_url_and_headers(fake_cdx) -> None:
    wayback.get_url_records(
        "example.com", "20200101", "20201231", status=200, collapses=["digest"]
    )
    (call,) = fake_cdx.calls
    assert call["request_url"] == (
        "https://web.archive.org/cdx/search/cdx?from=20200101&to=20201231"
        "&gzip=false&filter=statuscode%3A200&collapse=digest&url=example.com"
        "&showResumeKey=true&limit=25000"
    )
    assert call["timeout"] == wb.REQUEST_TIMEOUT


def test_timeout_reaches_the_request(tmp_path, fake_cdx) -> None:
    wayback.get_url_records("example.com", timeout=7)
    wayback.get_url_snapshots("example.com", verbose=False, timeout=8)
    wayback.get_url_list_snapshots(
        ["example.com"], output_directory=str(tmp_path), sleep_time=0, timeout=9
    )
    assert [c["timeout"] for c in fake_cdx.calls] == [7, 8, 9]


def test_send_passes_the_user_agent_and_timeout(monkeypatch) -> None:
    seen: dict[str, object] = {}

    def get(url: str, **kwargs: object) -> requests.Response:
        seen.update(kwargs, url=url)
        return _response()

    monkeypatch.setattr(wb.requests, "get", get)
    wb._send("https://web.archive.org/cdx/search/cdx?url=a", "ua/1", 12.5)
    assert seen == {
        "url": "https://web.archive.org/cdx/search/cdx?url=a",
        "headers": {"User-Agent": "ua/1"},
        "timeout": 12.5,
    }


def test_stalled_request_times_out_and_is_retried(clock, flaky) -> None:
    flaky.errors = [requests.ReadTimeout("read timed out")]
    events: list[dict[str, object]] = []
    records = wayback.get_url_records(
        "example.com", min_interval=0, on_event=events.append
    )
    assert len(records) == 1
    assert events[0]["error_type"] == "ReadTimeout"
    assert clock.sleeps == [wb.BACKOFF_SECONDS]


def test_invalid_filter_sends_no_request(clock, fake_cdx) -> None:
    with pytest.raises(WaybackError, match="cdx filter syntax"):
        wayback.get_url_records("example.com", filters=["nonsense"])
    assert fake_cdx.calls == []


def test_paged_answer_follows_the_resume_key(clock, fake_cdx) -> None:
    first = [_snapshot("20200101000000"), _snapshot("20200102000000")]
    fake_cdx.errors = [
        _response(body="\n".join(first) + "\n\ncom%2Cexample%29%2F+20200103\n"),
        _response(body=_snapshot("20200103000000") + "\n"),
    ]
    events: list[dict[str, object]] = []
    records = wayback.get_url_records(
        "example.com", min_interval=5, on_event=events.append
    )
    assert [r["timestamp"] for r in records] == [
        "20200101000000",
        "20200102000000",
        "20200103000000",
    ]
    assert [c["resume_key"] for c in fake_cdx.calls] == [
        None,
        "com%2Cexample%29%2F+20200103",
    ]
    # The second page waits its turn, and the lookup is still one request event
    assert clock.sleeps == [5]
    assert _kinds(events) == ["request", "lookup"]
    assert events[0]["n_records"] == 3
    assert events[1]["total_waited_s"] == 5


def test_blank_lines_are_not_records(fake_cdx) -> None:
    fake_cdx.errors = [_response(body="\n" + _snapshot("20200101000000") + "\n\n")]
    assert len(wayback.get_url_records("example.com")) == 1


# Refusals and answers that are not CDX data


@pytest.mark.parametrize("status", [401, 403])
def test_refusal_raises_cdx_refused(clock, flaky, status) -> None:
    flaky.errors = [_response(status, FORBIDDEN_HTML, content_type="text/html")]
    events: list[dict[str, object]] = []
    with pytest.raises(wayback.CDXRefused) as info:
        wayback.get_url_records("example.com", min_interval=0, on_event=events.append)
    error = info.value
    assert error.status == status
    assert error.content_type == "text/html"
    assert error.url == flaky.calls[0]["request_url"]
    assert "This type of CDX query requires authorization." in error.body
    assert error.retry_after is None
    assert f"was refused: HTTP {status} (text/html)" in str(error)
    assert "requires authorization" in str(error)
    # Not retried, and reported as a refusal
    assert len(flaky.calls) == 1 and clock.sleeps == []
    assert _kinds(events) == ["request", "lookup"]
    request, lookup = events
    assert request["outcome"] == "refused"
    assert request["http_status"] == status
    assert request["error_type"] == "CDXRefused"
    assert lookup["outcome"] == "error" and lookup["error_type"] == "CDXRefused"


def test_refusal_is_a_wayback_error(flaky) -> None:
    flaky.errors = [_response(403, FORBIDDEN_HTML)]
    with pytest.raises(WaybackError):
        wayback.get_url_records("example.com")


def test_html_with_a_2xx_status_is_a_response_error(clock, flaky) -> None:
    flaky.errors = [_response(200, "\n<html>maintenance</html>", "text/html")]
    with pytest.raises(wayback.CDXResponseError) as info:
        wayback.get_url_records("example.com", min_interval=0)
    assert info.value.status == 200
    assert not isinstance(info.value, wayback.CDXRefused)
    assert len(flaky.calls) == 1


@pytest.mark.parametrize(
    "body",
    [
        "a b c d e f g",  # seven fields, as a CDX line has, and no timestamp
        "com,example)/ 20200101000000 https://example.com/ text/html 200",
        _snapshot("20200101000000") + "\nnot a record",
    ],
)
def test_text_that_is_not_cdx_is_a_response_error(flaky, body) -> None:
    flaky.errors = [_response(200, body)]
    with pytest.raises(wayback.CDXResponseError) as info:
        wayback.get_url_records("example.com")
    assert info.value.status == 200


def test_error_keeps_an_excerpt_of_the_body(flaky) -> None:
    flaky.errors = [_response(404, "x" * 1000)]
    with pytest.raises(wayback.CDXResponseError) as info:
        wayback.get_url_records("example.com")
    assert info.value.body == "x" * wb.BODY_EXCERPT


def test_blocked_site_error_is_kept(flaky) -> None:
    body = (
        "org.archive.util.io.RuntimeIOException: "
        "org.archive.wayback.exception.AdministrativeAccessControlException: "
        "Blocked Site Error"
    )
    flaky.errors = [_response(403, body)]
    with pytest.raises(BlockedSiteError, match="example.com is excluded"):
        wayback.get_url_records("example.com")


# Rate limits


def test_rate_limited_raises_and_holds_every_lookup(clock, flaky) -> None:
    flaky.errors = [_response(429, "slow down", retry_after="42")]
    events: list[dict[str, object]] = []
    with pytest.raises(wayback.RateLimited) as info:
        wayback.get_url_records("example.com", min_interval=0, on_event=events.append)
    error = info.value
    assert error.status == 429
    assert error.retry_after == 42.0 and error.pause == 42.0
    assert "was rate limited: HTTP 429" in str(error)
    # Not retried: the one request, and no sleep yet
    assert len(flaky.calls) == 1 and clock.sleeps == []
    assert _kinds(events) == ["request", "lookup"]
    assert events[0]["outcome"] == "rate_limited"
    assert events[0]["http_status"] == 429
    assert events[0]["error_type"] == "RateLimited"
    # A lookup started meanwhile waits the pause out
    waited: list[dict[str, object]] = []
    wayback.get_url_snapshots(
        "example.org", verbose=False, min_interval=0, on_event=waited.append
    )
    assert clock.sleeps == [42.0]
    assert waited[0]["waited_s"] == 42.0


def test_rate_limited_without_retry_after_holds_the_default(clock, flaky) -> None:
    flaky.errors = [_response(429)]
    with pytest.raises(wayback.RateLimited) as info:
        wayback.get_url_records("example.com")
    assert info.value.retry_after is None
    assert info.value.pause == wb.RATE_LIMIT_PAUSE
    clock.now += 20
    wayback.get_url_records("example.com")
    assert clock.sleeps == [wb.RATE_LIMIT_PAUSE - 20]


def test_rate_limit_pause_is_held_when_a_handler_raises(clock, flaky) -> None:
    flaky.errors = [_response(429, retry_after="30")]

    def handler(event: dict[str, object]) -> None:
        raise OSError("disk full")

    with pytest.raises(OSError):
        wayback.get_url_records("example.com", min_interval=0, on_event=handler)
    assert wayback.wait_turn(0) == 30.0


def test_a_passed_pause_holds_nothing(clock, flaky) -> None:
    flaky.errors = [_response(429, retry_after="30")]
    with pytest.raises(wayback.RateLimited):
        wayback.get_url_records("example.com", min_interval=0)
    clock.now += 31
    wayback.get_url_records("example.com", min_interval=0)
    assert clock.sleeps == []


def test_batch_goes_on_after_a_rate_limit(tmp_path, clock, flaky) -> None:
    flaky.errors = [_response(429)]
    events: list[dict[str, Any]] = []
    wayback.get_url_list_snapshots(
        ["a.example", "b.example"],
        output_directory=str(tmp_path),
        sleep_time=0,
        min_interval=0,
        on_event=events.append,
    )
    batch = events[-1]
    assert [r["status"] for r in batch["results"]] == ["error", "saved"]
    assert "stopped" not in batch
    assert clock.sleeps == [wb.RATE_LIMIT_PAUSE]


# The shared pacer


def test_wait_turn_shares_the_gap_with_lookups(clock, fake_cdx) -> None:
    wayback.get_url_records("example.com", min_interval=10)
    clock.now += 3
    assert wayback.wait_turn(10) == pytest.approx(7)
    wayback.get_url_records("example.com", min_interval=10)
    assert clock.sleeps == [pytest.approx(7), pytest.approx(10)]


def test_wait_turn_defaults_to_min_interval(clock) -> None:
    assert wayback.wait_turn() == 0  # the first request does not wait
    assert wayback.wait_turn() == wb.MIN_INTERVAL
    assert wb.MIN_INTERVAL == 10


# Refused connections in a row


def test_refused_streak_raises_archive_unreachable(clock, flaky) -> None:
    flaky.errors = [requests.ConnectionError("refused") for _ in range(4)]
    events: list[dict[str, object]] = []
    with pytest.raises(wayback.ArchiveUnreachable) as info:
        wayback.get_url_records("example.com", min_interval=0, on_event=events.append)
    assert info.value.streak == wb.REFUSED_STREAK == 3
    assert isinstance(info.value.__cause__, requests.ConnectionError)
    assert "3 connections to the archive refused or timed out in a row" in str(
        info.value
    )
    # The third refusal ends it: two backoffs, and no fourth attempt
    assert len(flaky.calls) == 3
    assert clock.sleeps == [wb.BACKOFF_SECONDS, wb.BACKOFF_SECONDS * 2]
    assert _kinds(events) == [
        "request",
        "retry",
        "request",
        "retry",
        "request",
        "lookup",
    ]
    assert events[4]["error_type"] == "ConnectionError"
    assert events[5]["error_type"] == "ArchiveUnreachable"


def test_refused_streak_spans_lookups(clock, flaky) -> None:
    flaky.errors = [requests.ConnectionError("refused") for _ in range(4)]
    for _ in range(2):
        with pytest.raises(requests.ConnectionError):
            wayback.get_url_records("example.com", min_interval=0, max_retries=0)
    with pytest.raises(wayback.ArchiveUnreachable):
        wayback.get_url_records("example.com", min_interval=0, max_retries=0)
    # Still unreachable: the next refusal raises at once, with no backoff
    with pytest.raises(wayback.ArchiveUnreachable) as info:
        wayback.get_url_records("example.com", min_interval=0)
    assert info.value.streak == 4
    assert clock.sleeps == []


@pytest.mark.parametrize("answer", [_response(403, FORBIDDEN_HTML), None])
def test_any_answer_ends_the_refused_streak(clock, flaky, answer) -> None:
    refused = [requests.ConnectionError("refused") for _ in range(2)]
    flaky.errors = [*refused, *([answer] if answer else [])]
    try:
        wayback.get_url_records("example.com", min_interval=0)
    except wayback.CDXRefused:
        pass
    # Two more refusals are a new streak of two, not a fourth and fifth
    flaky.errors = [requests.ConnectionError("refused") for _ in range(2)]
    assert len(wayback.get_url_records("example.com", min_interval=0)) == 1


def test_read_timeouts_do_not_count_as_refused(clock, flaky) -> None:
    flaky.errors = [requests.ReadTimeout("timed out") for _ in range(3)]
    assert len(wayback.get_url_records("example.com", min_interval=0)) == 1
    assert len(flaky.calls) == 4


def test_connect_timeouts_count_as_refused(clock, flaky) -> None:
    # A connection that timed out before it opened was not accepted either
    flaky.errors = [requests.ConnectTimeout("timed out") for _ in range(3)]
    with pytest.raises(wayback.ArchiveUnreachable) as info:
        wayback.get_url_records("example.com", min_interval=0)
    assert info.value.streak == 3
    assert len(flaky.calls) == 3


def test_batch_stops_when_the_archive_is_unreachable(tmp_path, clock, flaky) -> None:
    flaky.refuse = {"b.example"}
    events: list[dict[str, Any]] = []
    with pytest.raises(wayback.ArchiveUnreachable):
        wayback.get_url_list_snapshots(
            ["a.example", "b.example", "c.example"],
            output_directory=str(tmp_path),
            sleep_time=0,
            min_interval=0,
            on_event=events.append,
        )
    batch = events[-1]
    assert batch["event"] == "batch"
    assert batch["stopped"] == "ArchiveUnreachable"
    assert batch["n_urls"] == 3
    assert [r["status"] for r in batch["results"]] == ["saved", "error"]
    assert "c.example" not in {c["url"] for c in flaky.calls}


# Edges of a page, a record, and a turn


def test_read_timeout_ends_the_refused_streak(clock, flaky) -> None:
    # A request that stalled was accepted first, so the streak starts over
    refused = [requests.ConnectionError("refused") for _ in range(2)]
    flaky.errors = [*refused, requests.ReadTimeout("timed out"), *refused]
    records = wayback.get_url_records("example.com", min_interval=0, max_retries=5)
    assert len(records) == 1
    assert len(flaky.calls) == 6


def test_page_with_no_records_still_follows_its_resume_key(clock, fake_cdx) -> None:
    fake_cdx.errors = [
        _response(body="\ncom%2Cexample%29%2F+20200103\n"),
        _response(body=_snapshot("20200103000000") + "\n"),
    ]
    records = wayback.get_url_records("example.com", min_interval=0)
    assert [r["timestamp"] for r in records] == ["20200103000000"]
    assert [c["resume_key"] for c in fake_cdx.calls] == [
        None,
        "com%2Cexample%29%2F+20200103",
    ]


def test_record_with_a_date_no_calendar_has_is_kept(clock, fake_cdx) -> None:
    # The archive's timestamps are 14 digits; whether they name a day is its business
    fake_cdx.rows = [_snapshot("20200230000000")]
    records = wayback.get_url_records("example.com", min_interval=0)
    assert [r["timestamp"] for r in records] == ["20200230000000"]


def test_invalid_filter_does_not_take_a_turn(clock, fake_cdx) -> None:
    wayback.wait_turn()
    with pytest.raises(WaybackError, match="cdx filter syntax"):
        wayback.get_url_records("example.com", filters=["nonsense"])
    assert clock.sleeps == []
    assert fake_cdx.calls == []
