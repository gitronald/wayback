# Wayback

## Overview

`wayback` is a simple Python package designed to simplify the process of collecting historical snapshot data of URLs from the [Internet Archive's Wayback Machine](https://archive.org/). It's particularly useful if you want to save all of the IA's snapshot links (e.g. `https://web.archive.org/web/<timestamp>/https://<url_of_interest>`) for a particular set of URLs that you can then sort/filter/examine without having to search and click around the Wayback Machine's interface.

## Installation

```sh
pip install git+https://github.com/gitronald/wayback
```


## Example Usage

```python
import polars as pl

import wayback

pl.Config.set_tbl_width_chars(180)
pl.Config.set_fmt_str_lengths(80)

data = wayback.get_url_snapshots(
    url="lazerlab.net",
    start_timestamp="20180101",
    end_timestamp="20231231",
)
print(f"snapshots found: {len(data):,}")
show_cols = ["url", "statuscode", "archive_url", "timestamp"]
print(data.select(show_cols).head(5))
```

**Output**:
```
processing lazerlab.net
extracting items
reshaping items
snapshots found: 220
```

```
shape: (5, 4)
┌──────────────┬────────────┬────────────────────────────────────────────────────────────────────────┬────────────────┐
│ url          ┆ statuscode ┆ archive_url                                                            ┆ timestamp      │
│ ---          ┆ ---        ┆ ---                                                                    ┆ ---            │
│ str          ┆ str        ┆ str                                                                    ┆ str            │
╞══════════════╪════════════╪════════════════════════════════════════════════════════════════════════╪════════════════╡
│ lazerlab.net ┆ 200        ┆ https://web.archive.org/web/20180129175333/http://lazerlab.net:80/     ┆ 20180129175333 │
│ lazerlab.net ┆ 200        ┆ https://web.archive.org/web/20180203075259/http://www.lazerlab.net:80/ ┆ 20180203075259 │
│ lazerlab.net ┆ 200        ┆ https://web.archive.org/web/20180301214059/http://lazerlab.net:80/     ┆ 20180301214059 │
│ lazerlab.net ┆ 200        ┆ https://web.archive.org/web/20180306094604/http://www.lazerlab.net:80/ ┆ 20180306094604 │
│ lazerlab.net ┆ 200        ┆ https://web.archive.org/web/20180314153547/http://lazerlab.net/        ┆ 20180314153547 │
└──────────────┴────────────┴────────────────────────────────────────────────────────────────────────┴────────────────┘
```


### Batch Collection

`get_url_list_snapshots` runs the same collection over a list of URLs, saving each
result to `<output_directory>/<md5(url)>.csv`:

```python
import wayback

wayback.get_url_list_snapshots(
    urls=["lazerlab.net", "ronalderobertson.com"],
    start_timestamp="20180101",
    end_timestamp="20231231",
    output_directory="data/snapshots",
)
```

URLs whose output file already exists are skipped, so an interrupted run can be
restarted without re-collecting anything. Lookups are kept `min_interval` seconds
apart (default 10), with `sleep_time` more seconds (default 5) after each URL, to be
polite to the API. An error on one URL is printed and skipped rather than stopping the
batch, with one exception: when the archive stops accepting connections
(`ArchiveUnreachable`, see [Rate limits and retries](#rate-limits-and-retries)), the
batch stops and raises it.

A URL with no snapshots gets a header-only CSV.


### Defaults

- **Date range**: `get_url_snapshots` and `get_url_list_snapshots` search from the
  first capture to today.
  `start_timestamp=None` (the default) sets no lower bound, and
  `end_timestamp=None` means the date of the call. Pass `YYYYMMDD` strings to narrow
  it.
- **No snapshots**: an empty result is a polars DataFrame with zero rows and the usual
  columns (`wayback.SNAPSHOT_COLUMNS`), so `len(data)` is the snapshot count.
- **User-Agent**: requests identify themselves as `wayback/<version>`. Pass
  `user_agent=` to send another.
- **Timeout**: a lookup's request fails with a `requests.Timeout` after 60 seconds
  without connecting, or without receiving anything. Pass `timeout=` to change it.
- **Event log**: off by default. Nothing is written unless a lookup is given
  `log_path=` or `on_event=` (see [Logging requests](#logging-requests)).


### Filters and records

`filters` and `collapses` go to the CDX API unchanged (`[!]field:regex`, and a field
such as `digest`), and `status` is a shortcut for `statuscode:<status>`. All three are
accepted by `get_url_records`, `get_url_snapshots`, and `get_url_list_snapshots`.

`get_url_records` returns the snapshots as a list of dicts with string values (the
fields in `wayback.RECORD_COLUMNS`), or `[]` when there are none. It does not need
polars. `get_url_snapshots` builds its DataFrame from the same records.

```python
import wayback

records = wayback.get_url_records(
    "https://example.com/news/article",
    status=200,
    collapses=["digest"],  # one row per distinct capture
)
earliest = records[0] if records else None
```


### Fetching an archived copy

Each record carries `archive_url`, the page as the Wayback Machine shows it (with its
toolbar and rewritten links), and `raw_url`, the page as captured:
`https://web.archive.org/web/<timestamp>id_/<original>`. `wayback.raw_url(timestamp,
original)` builds the same URL.

The package does not fetch pages. A fetch is a policy each caller sets (redirects, size
limits, which hosts to allow), so do it yourself, with a timeout. Call
`wayback.wait_turn()` before each fetch: it waits for the process's next turn on the
same pacer the lookups use, so lookups and fetches together keep one gap between
requests to web.archive.org, and both wait out a rate-limit pause.

```python
import requests

for record in records[:1]:
    wayback.wait_turn()  # the lookups' pacer: one gap for every request to the host
    response = requests.get(
        record["raw_url"],
        headers={"User-Agent": wayback.wayback.DEFAULT_UA},
        timeout=30,
    )
    response.raise_for_status()
    html = response.text
```

A record whose `statuscode` is 200 can still answer 404 at its `raw_url`: the index
lists a capture that playback does not serve. The lookup is not wrong, and a retry
gives the same answer, so treat it as a missing copy.


### Rate limits and retries

**What the limits are.** The Internet Archive publishes no rate limit for CDX lookups
or for playback. The best-sourced figures are secondhand, from EDGI's
[`wayback`](https://github.com/edgi-govdata-archiving/wayback) client, read on
2026-12-13, and they can change without notice:

- CDX search and timemaps share one limit of **30 requests a minute** (its
  [issue #206](https://github.com/edgi-govdata-archiving/wayback/issues/206) and
  [PR #208](https://github.com/edgi-govdata-archiving/wayback/pull/208), which sets it
  to "the actual rate limit Internet Archive is currently applying").
- Playback (`/web/<timestamp>/<url>`, the `id_` form included) is limited to **600
  requests a minute** (`DEFAULT_MEMENTO_RATE_LIMIT` in its `_client.py`).
- That client defaults to 80% of both, which its source says the Internet Archive asked
  for, and on a 429 it raises without retrying, with 60 seconds as the wait when the
  response names none.
- An unconfirmed report says that 429s ignored for more than a minute lead to an hour's
  block of the address, doubling on each repeat
  ([bellingcat/wayback-google-analytics issue #21](https://github.com/bellingcat/wayback-google-analytics/issues/21)).
- The only limit the archive states itself is
  [Save Page Now's 15 URLs a minute](https://archive.org/details/toomanyrequests_20191110),
  which does not apply to lookups.

**What throttling looks like.** Well under those figures, web.archive.org throttles
mainly by refusing connections (`ConnectionError`, errno 111), not with 429 responses.
One run of lookups and raw-copy fetches at one request every 5 seconds had connections
refused for 20 of its first 94 URLs, spread through the run (2026-11-06). A later run
at one request every 10 seconds, of about 215 lookups and 150 fetches, had none.

**What the package does.**

- **Paces every request.** It keeps `min_interval` seconds (default 10) between any
  two requests it paces in a process: each lookup through any of its functions, each
  retry, each further page of a long answer, and each `wayback.wait_turn()` call a
  caller makes before a request of its own (see
  [Fetching an archived copy](#fetching-an-archived-copy)). Requests a caller sends
  without `wait_turn()` are not counted. `get_url_list_snapshots` also sleeps
  `sleep_time` seconds after each URL.
- **Times out.** A request that does not connect, or stops sending, for `timeout`
  seconds (default 60) fails with a `requests.Timeout`, and is retried.
- **Retries what may pass.** A lookup whose connection is refused or times out, or
  that is answered 500, 502, 503, or 504, is retried up to `max_retries` times
  (default 3). Each retry waits for an exponential backoff with jitter (5 s, 10 s,
  20 s, plus up to 5 s), or for the `Retry-After` the response names, up to 300 s, and
  is logged as a warning on the `wayback` logger and as a `retry` event (see
  [Logging requests](#logging-requests)).
- **Stops when the archive stops answering.** Three connections in a row that are
  refused, or time out before they open, counted across lookups, raise `ArchiveUnreachable` in place of another retry, since a
  block can outlast a backoff and more attempts may extend it. Any answer from the
  server ends the streak. Until one comes, each further lookup makes one attempt and
  raises again. `get_url_list_snapshots` stops its run on this error.
- **Does not retry a 429.** It raises `RateLimited`, and holds the pacer for the
  response's `Retry-After`, or 60 seconds when it names none (the error's `pause`), so
  every lookup and `wait_turn()` in the process waits, not only the one that was
  throttled. Stop a batch of your own there, or let it run on after the pause.

**Errors.** An answer that is not CDX data raises a `CDXResponseError`, never a parse
error. It carries the response's `status`, `content_type`, the request `url`, the first
300 characters of the `body`, and `retry_after`:

| Error | When | Retried |
|---|---|---|
| `CDXRefused` | 401 or 403. The server answers some single-URL queries with a 403 page reading "This type of CDX query requires authorization", and gives the same answer on a retry | No |
| `RateLimited` | 429 | No; the pacer is held |
| `CDXResponseError` | Any other status outside 2xx, or a 2xx body that is not CDX text (an HTML page, a line that is not a record) | 500, 502, 503, and 504 only |
| `ArchiveUnreachable` | Three connections in a row refused, or timed out before they opened | No |

`CDXRefused` and `RateLimited` are subclasses of `CDXResponseError`. All four subclass
waybackpy's `WaybackError`, as do its `BlockedSiteError` (a site excluded from the
archive) and the error for a malformed filter or collapse, so `except WaybackError`
catches every error but a connection error or a timeout.

```python
import wayback

try:
    records = wayback.get_url_records("https://example.com/news/article")
except wayback.CDXRefused as error:
    print(f"refused ({error.status}): skip this URL")
except wayback.RateLimited as error:
    print(f"rate limited: lookups are held for {error.pause:.0f} s")
except wayback.ArchiveUnreachable:
    raise  # stop the run, and wait before starting again
```

**If you need more.** These limits are the archive's to set. For heavy use, write to
the Internet Archive (its Save Page Now notice gives info@archive.org) before looking
for a way around them.


### Logging requests

Every lookup function (`get_url_records`, `get_url_snapshots`, and
`get_url_list_snapshots`) can report what it did as events, one dict each:

- `request`: one per attempt at a lookup, with how long the pacer waited before it
  and, when the server answered, its `http_status`
- `retry`: one per retry the package makes, with its delay and the error that caused it
- `lookup`: one per call, as it ends, with its outcome, attempts, and total wait
- `batch`: one per `get_url_list_snapshots` run, after its URLs' own events, with
  counts and per-URL outcomes

Pass `log_path=` to append them to a JSON Lines file, `on_event=` to receive them in
code, or both. `run_id=` stamps an id of the caller's choosing on every event, so the
lookups of one run can be told apart in a shared log:

```python
import wayback

records = wayback.get_url_records(
    "https://example.com/news/article",
    status=200,
    log_path="logs/wayback-requests.jsonl",
    run_id="2026-11-06T21-30",
)

# Or handle the events yourself, e.g. to add fields or write them elsewhere
events = []
wayback.get_url_records("https://example.com/", on_event=events.append)
```

`wayback.JsonlEventLog(path, run_id=None)` is the writer behind `log_path`, for
callers who want to share one between functions or add it to their own handler. An
exception raised by `on_event` is not caught.

Events record each URL looked up, so a log of private or sensitive URLs is itself
sensitive: keep it where the URLs would be kept.

A lookup refused once and then answered writes four lines:

```json
{"event": "request", "ts": "2026-11-06T21:30:00.120-08:00", "run_id": "2026-11-06T21-30", "url": "https://example.com/news/article", "attempt": 1, "waited_s": 4.2, "duration_ms": 31, "outcome": "error", "n_records": null, "error": "[Errno 111] Connection refused", "error_type": "ConnectionError", "start_timestamp": null, "end_timestamp": "20261106", "filters": ["statuscode:200"], "collapses": []}
{"event": "retry", "ts": "2026-11-06T21:30:00.151-08:00", "run_id": "2026-11-06T21-30", "url": "https://example.com/news/article", "attempt": 1, "max_retries": 3, "delay_s": 7.31, "retry_after": null, "error": "[Errno 111] Connection refused", "error_type": "ConnectionError"}
{"event": "request", "ts": "2026-11-06T21:30:08.902-08:00", "run_id": "2026-11-06T21-30", "url": "https://example.com/news/article", "attempt": 2, "waited_s": 0.0, "duration_ms": 1420, "outcome": "ok", "n_records": 12, "http_status": 200, "start_timestamp": null, "end_timestamp": "20261106", "filters": ["statuscode:200"], "collapses": []}
{"event": "lookup", "ts": "2026-11-06T21:30:08.903-08:00", "run_id": "2026-11-06T21-30", "function": "get_url_records", "url": "https://example.com/news/article", "user_agent": "wayback/0.3.0", "start_timestamp": null, "end_timestamp": "20261106", "filters": ["statuscode:200"], "collapses": [], "started_at": "2026-11-06T21:29:55.920-08:00", "duration_seconds": 12.983, "attempts": 2, "total_waited_s": 11.51, "outcome": "success", "n_snapshots": 12}
```

A request's `outcome` is `ok`, `empty` (the lookup was answered with no snapshots),
`refused` (a 401 or 403), `rate_limited` (a 429), or `error`; a lookup's is `success`
or `error`. `error` and `error_type` appear only on a failed request, retry, or
lookup, and `error_type` names the error raised (`CDXRefused`, `RateLimited`,
`ArchiveUnreachable`, ...). `http_status` appears on a request the server answered,
whatever the answer, and is left out when there was no response (a refused connection,
a timeout). `total_waited_s` counts the pacer's waits and the
retry delays. The `lookup` event carries every field the earlier run log wrote, so a
reader of that log can keep reading `lookup` lines.

An answer that comes in several pages is one attempt and one `request` event: its
`http_status` is the last page's, and the waits between pages count in the lookup's
`total_waited_s`. A `batch` event carries `stopped`, naming the error, when its run
ended early on `ArchiveUnreachable`.

`save_log=True` on `get_url_snapshots` and `get_url_list_snapshots` is deprecated. It
still logs the events, to `log_path` or to `data/wayback-runs.jsonl` relative to the
working directory when no path is given, and raises a `DeprecationWarning`. Pass
`log_path=` instead.


## Dependencies

`waybackpy`: For its checks of CDX filters and collapses, and its `WaybackError`, which the package's errors subclass.  
`requests`: For making the CDX requests.  
`hashlib`: For generating hash values from URLs.  
`polars`: For the DataFrame functions (`get_url_snapshots`, `get_url_list_snapshots`); `get_url_records` and `raw_url` import without it.  
`tqdm`: For providing progress bars during data collection.  


## Acknowledgments
This package began as a wrapper for [`waybackpy`](https://akamhy.github.io/waybackpy/), which provides a broader range of tools for using the [Wayback Machine CDX Server API](https://github.com/internetarchive/wayback/tree/master/wayback-cdx-server) provided by the [Internet Archive](https://archive.org/). 
