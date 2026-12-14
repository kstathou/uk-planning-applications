import asyncio
import fcntl
import logging
import re
from collections import defaultdict
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from planning_scrapers import load
from planning_scraping import ApplicationDeferred, Client, PortalBusy
from planning_storage import discover, now, publish, record, register


@contextmanager
def writer(path):
    with Path(str(path) + ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another planning worker owns this database")
        yield


def due(db, s):
    return not db.execute(
        "SELECT 1 FROM ops_runs WHERE source_id=? AND kind='sync' AND finished_at>? AND error IS NULL",
        (s.id, now(hours=-s.discovery_hours)),
    ).fetchone()


def cooldown_due(db, source_id):
    until = db.execute(
        """SELECT max(j.due) FROM ops_jobs j
        JOIN native_applications a ON a.id=j.application_id
        JOIN ops_checks c ON c.id=(
            SELECT max(id) FROM ops_checks WHERE application_id=a.id
        )
        WHERE a.source_id=? AND j.failures>0 AND j.due>?
        AND c.error LIKE '%: Portal busy%cooldown scheduled for % seconds'""",
        (source_id, now()),
    ).fetchone()[0]
    for finished, error in db.execute(
        """SELECT finished_at,error FROM ops_runs WHERE source_id=?
        AND error LIKE 'Portal busy (%HTTP %cooldown scheduled for % seconds'""",
        (source_id,),
    ):
        delay = re.search(r"cooldown scheduled for (\d+) seconds$", error)
        if finished and delay:
            deadline = (
                datetime.fromisoformat(finished) + timedelta(seconds=int(delay[1]))
            ).isoformat()
            if deadline > now():
                until = max(until or deadline, deadline)
    return until


async def run(db, adapter, mode="sync", limit=None, scheduled=False):
    s = adapter.source
    schema = register(db, adapter)
    with db:
        run_id = db.execute(
            "INSERT INTO ops_runs(source_id,started_at,kind) VALUES(?,?,?)",
            (s.id, now(), mode),
        ).lastrowid
    errors = []
    checked = 0
    try:
        retry = cooldown_due(db, s.id) if mode != "rebuild" else None
        if retry:
            raise PortalBusy(
                (datetime.fromisoformat(retry) - datetime.now(UTC)).total_seconds(),
                " (saved source deadline)",
            )
        if mode == "rebuild":
            for r in db.execute(
                "SELECT id FROM native_applications WHERE source_id=?", (s.id,)
            ).fetchall():
                try:
                    publish(db, adapter, r[0])
                    checked += 1
                except Exception as exc:
                    errors.append(f"Application {r[0]}: {exc}")
        else:
            if mode == "sync":
                items = await adapter.discover()
                discover(db, s.id, run_id, items)
            jobs = db.execute(
                """SELECT a.id,a.external_id,j.failures FROM ops_jobs j
                JOIN native_applications a ON a.id=j.application_id
                WHERE a.source_id=? AND (j.due<=? OR (? AND NOT EXISTS (
                    SELECT 1 FROM ops_checks c WHERE c.id=(
                        SELECT max(id) FROM ops_checks WHERE application_id=a.id
                    ) AND c.error LIKE '%: Application deferred%retry scheduled for % seconds'
                ))) ORDER BY j.due,a.id LIMIT ?""",
                (s.id, now(), mode == "refresh" and not scheduled, limit or -1),
            ).fetchall()
            consecutive_failures = 0
            for job in jobs:
                app = job["id"]
                error = version = None
                failures = 0
                host_busy = False
                try:
                    async with asyncio.timeout(s.application_timeout):
                        item = await adapter.fetch(job["external_id"])
                    if not isinstance(item, adapter.model):
                        raise TypeError("Adapter returned an unvalidated record")
                    if adapter.identity(item) != job["external_id"]:
                        raise ValueError("Source returned the wrong application")
                    version = record(db, app, schema, run_id, item)
                    state = publish(db, adapter, app)
                    next_check = (
                        now(days=s.decided_days)
                        if state in ("decided", "closed", "withdrawn")
                        else now(hours=s.active_hours)
                    )
                    consecutive_failures = 0
                except Exception as exc:
                    error = f"{job['external_id']}: {str(exc) or repr(exc)}"
                    errors.append(error)
                    failures = job["failures"] + 1
                    consecutive_failures += 1
                    host_busy = isinstance(exc, PortalBusy)
                    wait_seconds = (
                        exc.retry_after
                        if isinstance(exc, (PortalBusy, ApplicationDeferred))
                        else min(3600, 30 * 2 ** min(7, failures - 1))
                    )
                    next_check = now(seconds=wait_seconds)
                with db:
                    db.execute(
                        "UPDATE ops_jobs SET due=?,failures=? WHERE application_id=?",
                        (next_check, failures, app),
                    )
                    db.execute(
                        "INSERT INTO ops_checks(run_id,application_id,checked_at,native_version_id,error) VALUES(?,?,?,?,?)",
                        (run_id, app, now(), version, error),
                    )
                checked += 1
                if checked % 25 == 0:
                    print(
                        f"{s.id}: checked {checked}/{len(jobs)} applications ({len(errors)} errors)",
                        flush=True,
                    )
                if consecutive_failures >= 5 or host_busy:
                    break
    except Exception as exc:
        errors.append(str(exc) or repr(exc))
    with db:
        db.execute(
            "UPDATE ops_runs SET finished_at=?,error=? WHERE id=?",
            (now(), " | ".join(errors) or None, run_id),
        )
        if not errors and checked and mode != "rebuild" and not limit:
            db.execute(
                "UPDATE ops_sources SET last_success_at=? WHERE id=?", (now(), s.id)
            )
    if errors:
        raise RuntimeError(s.id + " " + " | ".join(errors))
    return checked


async def execute(db, sources, mode, limit=None):
    locks = defaultdict(asyncio.Lock)
    for source in sources:
        lock = locks[source.base_url.host]
        lock.request_limit = min(
            getattr(lock, "request_limit", source.request_concurrency),
            source.request_concurrency,
        )
        lock.delay = max(getattr(lock, "delay", 0), source.delay)
    pool = asyncio.Semaphore(15)

    async def process(s):
        async with pool:
            scheduled = mode == "worker"
            action = ("sync" if due(db, s) else "refresh") if scheduled else mode
            client = Client(s, locks[s.base_url.host]) if action != "rebuild" else None
            try:
                n = await run(db, load(s, client), action, limit, scheduled)
                if n or not scheduled:
                    print(f"{s.id} {action} {n} applications", flush=True)
            finally:
                if client:
                    await client.http.aclose()

    while True:
        results = await asyncio.gather(
            *(process(s) for s in sources), return_exceptions=True
        )
        errors = [str(e) for e in results if isinstance(e, Exception)]
        if mode != "worker":
            if errors:
                raise RuntimeError("; ".join(errors))
            return
        for error in errors:
            logging.error("%s", error)
        await asyncio.sleep(30 if errors else 300)
