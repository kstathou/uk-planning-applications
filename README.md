# UK planning applications

Collect council records into a local SQLite database. Compare past application states, search proposals and export matching results from a read-only dashboard.

This branch replaces the original 15-authority pilot. Use a fresh database. Existing pilot databases have no in-place upgrade path.

## Quick start

Use uv 0.12.15 and Python 3.13 on macOS or Linux. Run from the repository root.

```sh
uv sync --locked --all-packages
uv run planning db migrate
uv run planning scrapers list
uv run planning scrape tower_hamlets --limit 5
uv run planning sync tower_hamlets
uv run planning dashboard
```

Open [the local dashboard](http://127.0.0.1:8000). The first scrape enumerates the entire current list even with a limit. The limit caps detail requests by application. Sync resumes outstanding jobs and revisits due cases. Each complete application requires several page requests; runtime depends on portal latency, pagination, and retries. Keep the computer awake during local collection. Check the portal's access conditions before scheduling.

To try the UI offline, use a separate synthetic dataset. Run the first command once.

```sh
uv run python tests/demo.py
uv run planning --db data/demo.sqlite dashboard
```

## Sources

| Source | Default | Discovery | Verification |
| --- | --- | --- | --- |
| [Tower Hamlets](https://development.towerhamlets.gov.uk/online-applications/search.do?action=currentList) | Enabled | Idox current list | Full live crawl and five independent sample comparisons passed on 14 December 2026 |
| [Camden](https://opendata.camden.gov.uk/resource/2eiu-s2cw.json) | Opt-in | Socrata open and unknown cases plus recent validations and decisions | Synthetic API responses |
| [Leeds](https://publicaccess.leeds.gov.uk/online-applications/) | Opt-in | Shared Idox adapter | Shared fixtures only, site-specific behaviour unverified |

The Tower Hamlets run collected 506 complete application records through the standalone Python scraper. The final discovery contained 504 current applications; two previously listed cases remain in history. All saved records passed schema, identity, database integrity, and native-to-canonical replay checks, with no outstanding scrape failures. Five samples matched 37 fresh portal pages using separate parsing logic, including online comment counts, consultation rows, dates, and related records.

A missing application stays in history and gets an immediate refresh after a complete discovery. Current-list scans can miss cases opened and closed between scans. The initial release has no historical bulk backfill.

Tower Hamlets publishes online submission counts separately from consultee activity. Email submissions are outside the online count. A null count means unknown, while zero means an observed zero. Public comment text is retained only when exposed on public comment pages. No documents or maps are fetched.

## Operations

| Command after `uv run planning` | Effect |
| --- | --- |
| `sync --all` | Discover enabled sources and fetch due cases once |
| `resume tower_hamlets` | Fetch due saved cases without repeating discovery |
| `refresh tower_hamlets` | Force a revisit of all known cases for this source |
| `worker` | Run discovery and refresh cycles until stopped |
| `normalise --all --rebuild` | Process missing canonical versions from local records, including disabled sources |
| `dashboard --port 8001` | Read canonical views on localhost |
| `--db data/other.sqlite db migrate` | Initialise another database |

The database defaults to `data/planning.sqlite`. Set `PLANNING_DB` to change it. One worker owns the writer lock. The dashboard can run alongside it. Tower Hamlets allows up to two requests in flight, with a shared 0.5–1 second interval between request starts; other sources default to one request and 2–4 seconds. Response completion does not add another delay. Independent detail tabs can overlap, while discovery and pagination stay sequential. See [the timing measurements](docs/performance.md) for the scope and limits of the live comparison.

Connection failures and HTTP 500, 502, and 504 responses get up to three attempts before the affected case is deferred. A valid `Retry-After` on a gateway error for an application detail page instead defers that application until its deadline, while other applications continue. Queued tabs, restarts, and forced `refresh` respect that deadline. Ordinary failed cases use exponential retries starting at 30 seconds and capped at one hour.

Each application fetch has a 180-second overall deadline, including tab requests, pagination, and retries. A timeout cancels outstanding tabs, preserves the previous saved record, and schedules a retry. Sources can override `application_timeout` in seconds when unusually large records need more time. Empty transport errors retain their exception type in the run log.

HTTP 429, 503, other explicit `Retry-After` errors, and portal-busy pages returned with HTTP 200 pause the source. Valid server delays have a one-second minimum; missing or invalid overload delays use a 60-second fallback. Saved source deadlines also block discovery and detail requests after a restart. Run errors retain the original retry header. A run stops processing a source after five consecutive application errors or a source cooldown. Failed jobs remain queued; use `resume` to retry due saved cases without repeating discovery.

Inspect `ops_runs.error`, `ops_checks.error` and `ops_jobs.due` when diagnosing missing records. Only use a private local database. Public planning records can include names and addresses. Never commit harvested data.

## Development

```sh
uv run ruff check
uv run ruff format --check
uv run pytest -q
```

The tests exercise synthetic HTML and JSON, SQLite persistence, offline replay and HTTP routes. See [architecture and source development](docs/architecture.md) and [verification notes](docs/verification.tsv).
