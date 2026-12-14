# Tower Hamlets request timing

The previous transport postponed the next request twice: when a request started and when its response completed. The updated transport spaces request starts and permits at most two requests in flight. It also honors valid `Retry-After` values instead of extending every delay to at least 20 minutes. Ordinary record errors no longer stop an otherwise healthy source after five accumulated failures.

## Live comparison on 14 December 2026

Five alternating rounds fetched the same complete five-page application with each configuration. Every fetched record matched the saved native record. All 75 requests completed successfully, with no more than two in flight. Each run used a new HTTP client.

| Configuration | Median application time | Range across five runs |
| --- | ---: | ---: |
| Previous pacing, 1–2 seconds | 10.81 s | 9.82–12.81 s |
| Start spacing only, 1–2 seconds | 8.07 s | 6.95–8.37 s |
| Start spacing only, 0.25–0.5 seconds | 4.32 s | 4.17–4.65 s |

Mean network request time in the last configuration was 1.42 seconds. The comparison establishes an improvement for one repeatedly fetched application. It does not establish the same ratio for an entire crawl.

The operating setting uses 0.5–1 second spacing between starts, with the same two-request cap. This reduces bursts after gateway errors appeared in the continuing crawl. The observations do not establish that request rate caused those errors, or measure this setting's speedup against the previous implementation.

Two additional cases validated the faster setting against saved complete records: one with 45 consultations required nine requests and took 24.58 seconds; one with three related records required six requests and took 13.34 seconds. Both matched. Pagination and slower individual pages remain material costs.

A subsequent batch of 24 different applications averaged 11.91 seconds between successful completions, with a median of 10.86 seconds. The repeated-page comparison therefore understates this workload's runtime. The next request failed with HTTP 504 and `Retry-After: 120`; the updated code retained the two-minute deadline, where the previous minimum would have imposed twenty minutes.

Gateway failures on application detail pages now defer the affected application without pausing unrelated applications. The deadline remains binding for queued tabs and forced refreshes. This is an implementation policy: HTTP defines 504 as an upstream timeout and does not prescribe a universal host-wide cooldown for that status. Explicit rate-limit and service-unavailable responses retain the broader pause. See [RFC 9110's Retry-After and server-error semantics](https://www.rfc-editor.org/rfc/rfc9110.html#section-10.2.3).

A separate sequential fetch of a previously failing application completed all six pages in 28.90 seconds. Its summary request alone took 14.42 seconds. That confirms substantial network waiting for this case, but one successful sequential attempt does not establish that concurrency caused earlier failures.

Later, 13 consecutive HTTP 502 responses affected 12 different applications across fresh clients. Partial responses subsequently recovered, but per-request retries could still leave one application running for minutes. Application fetches now have a configurable 180-second overall deadline; expiry cancels outstanding tabs and leaves the record queued. Timeout exceptions with empty messages retain their type in saved errors. These changes bound and expose stalls; they do not make the remote service faster.

An earlier uninterrupted run completed 165 applications in 48.68 minutes under the previous settings. It observed 1,033 HTTP response headers, including one 504. That is roughly six page requests per application. Other runs included substantial computer sleep and cannot measure active throughput. Response-header logs alone do not establish that bodies or parsed records succeeded.

At about 3,000 requests for 505 complete applications, two concurrent requests with 1.4-second mean network latency have a network-only lower bound around 35 minutes. Pagination, pacing, validation, and retries add time. A ten-minute full crawl at that latency would require substantially more concurrency, which these measurements have not validated.

Regression tests cover start spacing, concurrency limits, bounded retries, short and long server retry deadlines, persistence across blocked runs, and consecutive-failure handling. Raw live measurements remain in the ignored local `data/` directory; no harvested application data is committed.
