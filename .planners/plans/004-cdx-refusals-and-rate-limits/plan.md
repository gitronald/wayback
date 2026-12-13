---
id: 4
slug: cdx-refusals-and-rate-limits
status: done
branch: feature/004-cdx-refusals-and-rate-limits
created: 2026-11-06T23:02:39-08:00
concluded: 2026-12-13T15:38:35-08:00
pr: https://github.com/gitronald/wayback/pull/26
---

# Report CDX refusals and follow the archive's rate limits

## Plan

### Goal

Make a refused or throttled CDX lookup say so. Today the package can't tell
a refusal from a real answer, so a caller can't either. Also document what is
known about web.archive.org's rate limits and pace lookups to match. A
caller that looks up a few hundred article URLs and fetches their raw
copies found a refusal that surfaces as a timestamp parse error, and the
pacing evidence below. Neither is handled or documented in v0.3.0.

### Findings (v0.3.0, waybackpy 3.0.6)

1. **An HTML error page is parsed as CDX data.** For some single-URL
   queries, the CDX endpoint answers `403` with a short HTML page:

   ```
   <!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 3.2 Final//EN">
   <title>403 Forbidden</title>
   <h1>Forbidden</h1>
   <p>This type of CDX query requires authorization.</p>
   ```

   waybackpy's `get_response` returns the response whatever its status, and
   `cdx_api_manager` yields `res.text` without checking it. The first line
   splits on spaces into exactly 7 fields, the number a CDX line has, so it
   passes the field-count check in `snapshots()`. Parsing then fails with
   `ValueError: time data 'HTML' does not match format '%Y%m%d%H%M%S'`. The
   same URL gives the same result on a retry, so this is not throttling. The
   response object is not kept (only `last_api_request_url`), so the package
   cannot read the status afterwards.
2. **The caller sees a bug, not a refusal.** The `request` event reports
   `error_type: ValueError`. `_is_retryable` correctly does not retry it, but
   nothing says the server refused, or with what status. A 429 takes the
   same path (README, *Rate limits and retries*): it fails the same way or
   comes back empty.
3. **No request timeout.** Item 10 of plan 002's list still stands: waybackpy
   passes no timeout, so a stalled connection blocks a lookup indefinitely.
   The README documents it; nothing fixes it.
4. **The archive publishes no CDX or playback rate limit.** The
   best-sourced figures are secondhand, from EDGI's `wayback` library, whose
   maintainers say they set them with Internet Archive staff:
   - CDX search and timemap: one shared pool, **30 requests a minute**
     (EDGI `wayback` v0.5.1, issues #205 and #206, PR #208). EDGI's
     client defaults to 80% of that (24 a minute).
   - Playback (`/web/<timestamp>[id_]/<url>`): **600 a minute**
     (`DEFAULT_MEMENTO_RATE_LIMIT` in EDGI's `_client.py`).
   - A 429 with no `Retry-After` waits 60 s there. Since v0.5.0, EDGI
     raises rate-limit errors instead of retrying them and tells callers
     to pause every client, because retrying "can help" get an address
     blocked.
   - Unsourced but uncontradicted (`bellingcat/wayback-google-analytics`
     issue #21, 2023): 429s ignored for more than a minute lead to an
     hour's block of the address, doubling on each repeat.
   - Save Page Now's 15 a minute (`archive.org/details/toomanyrequests_20191110`)
     is the only limit the archive states itself, and does not apply here.
5. **Refusals come well under those figures.** The throttling seen is
   refused connections (errno 111), not 429s:
   - With lookups and raw-copy fetches sharing one 5 s gap (about 6 lookups
     a minute), roughly a fifth of the first hundred URLs saw a refused
     connection, spread through the run.
   - At a 10 s gap, a later run of about 215 lookups and 150 fetches saw
     none, and the package logged no `retry` events.

   `MIN_INTERVAL` (5 s) paces only the package's own lookups. A caller
   that fetches raw copies, as the README's example does, sends at least
   twice that rate to the same host, and the package doesn't count those
   fetches.
6. **A listed 200 capture can play back as 404.** One URL's only CDX record
   has `statuscode` 200, but its `id_` copy answers 404, repeatably.
   Nothing in the lookup is wrong. A caller should expect it.
7. **`save_log` is deprecated** since v0.3.0 and is still accepted.

### Decisions (proposed; see Questions)

1. **Typed errors.** A `CDXResponseError` carries `status`,
   `content_type`, the request URL, and the first few hundred characters of
   the body. It has two subclasses: `CDXRefused` for 401 and 403, and
   `RateLimited` for 429, which adds `retry_after`. Any non-2xx response, or
   a 2xx body that is not CDX text (its first non-blank line starts with
   `<`), raises one of them, never a parse error.
2. **Where the check lives** depends on question 1. The recommended way is
   to make the CDX request in the package with `requests`: one GET per page
   with the resume key, a `timeout`, and a status check before parsing.
   waybackpy stays for `CDXSnapshot` parsing, or is dropped from the lookup
   path. That also fixes finding 3. The fallbacks are wrapping waybackpy's
   `get_response`, which means patching a module attribute (fragile), or a
   body-only check, which cannot see the status.
3. **Events.** A `request` event gains `http_status` when there was a
   response, and two more outcomes: `refused` (401 or 403) and
   `rate_limited` (429). `error_type` names the new classes.
4. **Retry policy.**
   - `CDXRefused` is not retried.
   - `RateLimited` holds the process-wide pacer for `Retry-After`, or 60 s
     when the header is absent, so every lookup waits, not only the one
     that got the 429. It then retries within `max_retries` or raises
     (question 2).
   - A streak of refused connections across lookups (default 3 in a row,
     process-wide) raises `ArchiveUnreachable` instead of backing off
     again, since a firewall block may outlast a 5-10-20 s backoff and
     retries may extend it.
5. **One pace for every request to the host.** Expose the pacer, for
   example `wayback.wait_turn()`, so a caller's raw-copy fetches share
   `min_interval` with the lookups. The README's fetch example calls it
   instead of `time.sleep(5)`. Whether the default gap rises from 5 s is
   question 3.
6. **README.** Rewrite *Rate limits and retries* with:
   - the sourced figures from finding 4, cited to EDGI's library and saying
     the archive publishes none;
   - what refusals look like (finding 5);
   - the new errors and outcomes;
   - the playback 404 (finding 6);
   - for heavy users, a pointer to the Internet Archive's contact address,
     as its Save Page Now notice gives, rather than ways around the limits.
7. **`save_log`.** Removal is question 4.

### Tests

All tests use stubbed responses and make no network calls:

- 403 HTML, 401, 429 with and without `Retry-After`, and 503 then 200
- a 2xx HTML body
- a CDX body with a resume key
- an empty body
- a stalled request hitting the timeout
- the refused-connection streak

Also check:

- the event fields for each outcome
- that `wait_turn()` and lookups share one gap
- that a `RateLimited` pause holds a second lookup started meanwhile

### Order

1. Questions 1 to 4 answered.
2. Typed errors and the request path (decisions 1 and 2), with tests.
3. Events and retry policy (decisions 3 and 4).
4. Pacer helper and default gap (decision 5).
5. README and CHANGELOG (decision 6), and `save_log` per question 4.
6. A minor release, since the error types change what callers catch.

### Risks

- **Dropping waybackpy's request path** means owning resume-key paging,
  which waybackpy does in `cdx_api_manager`. The tests must cover a paged
  answer.
- **Callers that catch `WaybackError` or `ValueError`** today would see new
  types. Making `CDXResponseError` subclass `WaybackError` keeps their
  `except` working.
- **The rate-limit figures are secondhand** and can change without notice.
  The README says so and dates them.

### Out of scope

- Fetching pages for the caller (a fetch is the caller's policy; the README
  already says so). The pacer helper is the only change on that side.
- Paged CDX queries (`page`, `pageSize`). If they are ever added, keep
  `pageSize` at 9 or below (EDGI issue #205).
- Save Page Now.

## Log

- **2026-12-13T14:58:18-08:00** — Activated.
  - Branch: `feature/004-cdx-refusals-and-rate-limits`
  - Base: `dev` at `e4befe8`
  - Worktree: `.worktrees/004-cdx-refusals-and-rate-limits`
  - PR: pending
- **2026-12-13T15:04:22-08:00** — Implemented decisions 1 to 6. The four questions were answered by the owner on 2026-12-13.
    - Question 1: the package makes the CDX request (`requests`, a timeout, a status check before parsing). waybackpy is off the request path; its `check_filters`, `check_collapses`, `check_for_blocked_site`, `full_url`, and `WaybackError` are still used. The request URL is the same as waybackpy 3.0.6 builds, compared offline for a plain lookup and one with dates, two filters, two collapses, and a URL with a space and a query
    - Question 2: a 429 raises `RateLimited` after holding the pacer for `Retry-After`, or 60 s without one. It is not retried
    - Question 3: `MIN_INTERVAL` is 10 s
    - Question 4: `save_log` is unchanged, still deprecated
    - Decided in the work, not in the plan:
      - `retry_after` is on `CDXResponseError`, not only `RateLimited`, since a 503 can carry the header and its retry uses it. `RateLimited` adds `pause`, the seconds the pacer is held
      - With waybackpy's request gone, so are its five quick retries of a 500, 502, 503, or 504. The package retries those four itself, with its backoff. `RETRY_STATUSES` was 429 and 503
      - A timeout is retried. A read timeout does not count toward the refused-connection streak; a connect timeout does, as it is a `requests.ConnectionError`
      - Any answer from the server ends the streak, a 403 included. Once the streak is reached it stays until an answer comes, so each further lookup makes one attempt and raises `ArchiveUnreachable` at once
      - `get_url_list_snapshots` stops on `ArchiveUnreachable`, emits its `batch` event with `stopped`, and raises. The plan did not say what the batch does. Going on would send one more refused connection per URL left, which decision 4 is there to avoid. It goes on after a `RateLimited`, behind the pacer's hold
      - Each further page of a paged answer waits `min_interval`. They were not paced before
      - A line that is not a record raises `CDXResponseError`. waybackpy skipped a line under 46 characters without a word
      - A `timeout` argument (default 60 s) on the three lookup functions
    - README figures checked against their sources on 2026-12-13: 30 a minute shared by search and timemap (EDGI issue #206, PR #208), 600 a minute for playback and the 80% default (`_client.py`), a 429 raised with a 60 s default wait (`_client.py`), and Save Page Now's 15 a minute with its contact address (the archive's notice). The hour's block from the bellingcat issue was not checked and the README calls it unconfirmed
    - Tests: every case in the plan's list, with a fake in place of the one function that sends the request. 88 pass, coverage 98%
    - Checks at this commit: ruff format, ruff check, pyrefly (0 errors), pytest
    - Not verified: no request was sent to web.archive.org. The 403 page, the 429, and the paged answer are stubbed from the plan's findings and waybackpy's paging code, and none was seen live through the new code
    - Left for the owner: the minor release (step 6)
- **2026-12-13T15:04:33-08:00** — PR opened: https://github.com/gitronald/wayback/pull/26
- **2026-12-13T15:04:35-08:00** — Implemented: 3 commits ahead of `dev`.
- **2026-12-13T15:40:47-08:00** — Full code review of the PR before the close. Five points were raised against the new request path.
  - Review follow-up, fixed with tests in `handle empty pages, odd dates, and stalls in cdx lookups`: a page with no records but a resume key was read as one bad line and failed the lookup (`_page_lines` now trims only the end, and tells a key from a record); a record whose 14-digit timestamp names no real day failed the lookup (`_record` checks the digits, not the calendar); a read timeout did not end the streak of refused connections, though the connection had been accepted; and filters and collapses were checked after the pacer wait and again on every attempt (now once, before the lookup takes a turn).
  - Conscious no-op: a `Retry-After` longer than `MAX_RETRY_AFTER` is still cut to 300 s for the pacer hold and for `RateLimited.pause`. The hold blocks the next lookup in this process, so it stays bounded; a caller that is rate limited again gets another `RateLimited`. Also left: every `requests.ConnectionError` counts as refused, and the request payload mirrors waybackpy's on purpose.
  - Checks: ruff, ruff format, pyrefly (0 errors), pytest 92 passed, 98% coverage. No request was sent to the archive.

## Handoff

**State (2026-12-13):** implemented, reviewed, and closed through its PR.
Not released.

**Questions, answered by the owner on 2026-12-13:**

1. The package makes the CDX request itself (`requests`, a timeout, a
   status check).
2. A 429 raises `RateLimited` to the caller after holding the pacer; it is
   not retried.
3. `MIN_INTERVAL` is 10 s.
4. `save_log` stays deprecated for one more release.

**Not verified:** no request was sent to the archive in this work, so the
shapes of a live 403, a live 429, and a live empty page with a resume key
come from the archive's documents and other clients' code, and the tests
use made-up responses. The hour-long block after repeated 429s that one
source reports is not confirmed, and the README says so.

## Retrospective

- Making the request in the package, and not through waybackpy's response
  helper, is what made the rest possible: a status, a content type, and a
  `Retry-After` to classify, and one seam (`_send`) for every test.
- Raising `RateLimited` after holding the pacer, in place of retrying, puts
  the decision with the caller that knows whether a batch should stop. The
  hold is what keeps a caller that ignores the error from making it worse.
- The first version parsed pages and records more strictly than the data
  allows. The review found an empty page with a resume key and a timestamp
  that names no real day; both would have failed a whole lookup. Parsing
  written without a live response needs its edge cases listed up front.
- The request URL was checked offline against waybackpy's for the same
  arguments. That was the cheapest way to change the transport without
  changing what the archive is asked.
- Every figure in the README about rate limits has a source, and the one
  that could not be confirmed is labelled as such.
