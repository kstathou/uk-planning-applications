import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from click.testing import CliRunner
from planning_cli.main import cli
from planning_scrapers import load, registry
from planning_scraping import ApplicationDeferred, PortalBusy
from planning_storage import connect, register
from planning_worker import run
from test_platform import Portal


def test_cli(tmp_path):
    path = tmp_path / "planning.sqlite"
    runner = CliRunner()
    for command in [
        ["db", "migrate"],
        ["db", "migrate"],
        ["scrapers", "list"],
        ["normalise", "--rebuild", "--all"],
    ]:
        result = runner.invoke(cli, ["--db", str(path), *command])
        assert result.exit_code == 0, result.output
    with closing(connect(path)) as db:
        assert db.execute("SELECT count(*) FROM ops_authorities").fetchone()[0] == 3
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_discovery_cooldown_survives_empty_runs(tmp_path):
    from unittest.mock import AsyncMock

    from planning_scraping import PortalBusy

    adapter = load(registry()["tower_hamlets"], Portal())
    adapter.discover = AsyncMock(side_effect=PortalBusy(120, " (HTTP 503 at search)"))
    with closing(connect(tmp_path / "planning.sqlite")) as db:
        with pytest.raises(RuntimeError, match="cooldown scheduled"):
            asyncio.run(run(db, adapter, "sync"))
        assert db.execute("SELECT count(*) FROM ops_checks").fetchone()[0] == 0
        adapter.discover = AsyncMock(side_effect=AssertionError("Unexpected discovery"))
        adapter.fetch = AsyncMock(side_effect=AssertionError("Unexpected details"))
        for mode in ("sync", "resume", "refresh", "sync"):
            with pytest.raises(RuntimeError, match="saved source deadline"):
                asyncio.run(run(db, adapter, mode))
        adapter.discover.assert_not_awaited()
        adapter.fetch.assert_not_awaited()


def test_schema_guard(tmp_path):
    with closing(connect(tmp_path / "planning.sqlite")) as db:
        a = load(registry()["tower_hamlets"])
        register(db, a)
        a.model = load(registry()["camden"]).model
        with pytest.raises(ValueError, match="native_version"):
            register(db, a)


def test_existing_file(tmp_path):
    path = tmp_path / "other.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE demo(id INTEGER)")
    with pytest.raises(ValueError, match="fresh"):
        connect(path)


def test_schedule_and_identity(tmp_path):
    with closing(connect(tmp_path / "planning.sqlite")) as db:
        a = load(registry()["tower_hamlets"], Portal())
        assert asyncio.run(run(db, a, "sync", limit=1)) == 1
        assert asyncio.run(run(db, a, "sync")) == 1
        assert asyncio.run(run(db, a, "sync")) == 0
        a.identity = lambda item: "unexpected"
        with pytest.raises(RuntimeError, match="wrong application"):
            asyncio.run(run(db, a, "refresh"))
        assert db.execute("SELECT count(*) FROM native_versions").fetchone()[0] == 2
        assert db.execute("SELECT sum(failures) FROM ops_jobs").fetchone()[0] == 2


def test_size_control():
    from bs4 import BeautifulSoup

    class FormClient:
        async def request(self, url, method, data):
            import httpx

            assert data == {
                "searchCriteria.resultsPerPage": "100",
                "orderBy": "DateReceived",
            }
            assert method == "POST"
            return httpx.Response(200, text="<p>OK</p>")

    form = BeautifulSoup(
        """<form action="/online-applications/pagedSearchResults.do" method="post">
 <select name="searchCriteria.resultsPerPage"><option value="10" selected>10</option><option value="100">100</option></select>
 <select name="orderBy"><option value="DateReceived">Date received</option></select></form>""",
        "html.parser",
    ).form
    adapter = load(registry()["tower_hamlets"], FormClient())
    assert (
        asyncio.run(adapter.submit(form, str(adapter.source.base_url))).p.text == "OK"
    )


def test_resume_uses_saved_queue(tmp_path, monkeypatch):
    path = tmp_path / "planning.sqlite"
    portal = Portal()
    adapter = load(registry()["tower_hamlets"], portal)
    with closing(connect(path)) as db:
        assert asyncio.run(run(db, adapter, "sync", limit=1)) == 1

    async def no_discovery():
        raise AssertionError("Resume must not repeat discovery")

    adapter.discover = no_discovery
    monkeypatch.setattr("planning_worker.load", lambda source, client: adapter)
    result = CliRunner().invoke(cli, ["--db", str(path), "resume", "tower_hamlets"])
    assert result.exit_code == 0, result.output
    with closing(connect(path)) as db:
        assert db.execute("SELECT count(*) FROM canonical_current").fetchone()[0] == 2


@pytest.mark.parametrize("retry_seconds", [5, 3600])
def test_server_retry_after_survives_worker_exit(tmp_path, retry_seconds):
    adapter = load(registry()["tower_hamlets"], Portal())

    async def busy(key):
        raise PortalBusy(retry_seconds)

    adapter.fetch = busy
    with closing(connect(tmp_path / "planning.sqlite")) as db:
        before = datetime.now(UTC)
        with pytest.raises(RuntimeError, match="cooldown scheduled"):
            asyncio.run(run(db, adapter, "sync"))
        after = datetime.now(UTC)
        retry = db.execute("SELECT due FROM ops_jobs WHERE failures=1").fetchone()[0]
        assert (
            before + timedelta(seconds=retry_seconds)
            <= datetime.fromisoformat(retry)
            <= after + timedelta(seconds=retry_seconds)
        )
        assert db.execute("SELECT count(*) FROM ops_checks").fetchone()[0] == 1


def test_record_failure_retry_backoff(tmp_path):
    adapter = load(registry()["tower_hamlets"], Portal(missing=True))

    async def broken(key):
        raise ValueError("Missing details")

    adapter.fetch = broken
    with closing(connect(tmp_path / "planning.sqlite")) as db:
        for failures, seconds in enumerate(
            [30, 60, 120, 240, 480, 960, 1920, 3600, 3600], start=1
        ):
            before = datetime.now(UTC)
            with pytest.raises(RuntimeError, match="K1: Missing details"):
                asyncio.run(run(db, adapter, "sync" if failures == 1 else "refresh"))
            after = datetime.now(UTC)
            job = db.execute("SELECT due,failures FROM ops_jobs").fetchone()
            assert job["failures"] == failures
            assert (
                before + timedelta(seconds=seconds)
                <= datetime.fromisoformat(job["due"])
                <= after + timedelta(seconds=seconds)
            )
        assert db.execute("SELECT count(*) FROM ops_checks").fetchone()[0] == 9
        assert db.execute("SELECT count(*) FROM canonical_current").fetchone()[0] == 0


def test_application_deadline_cancels_tabs_and_continues(tmp_path):
    cancelled = []

    class StalledPortal(Portal):
        async def request(self, url, **kwargs):
            if "keyVal=K1" in url:
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.append(url)
            return await super().request(url, **kwargs)

    source = registry()["tower_hamlets"].model_copy(
        update={"application_timeout": 0.05}
    )
    adapter = load(source, StalledPortal())
    with closing(connect(tmp_path / "planning.sqlite")) as db:

        async def check():
            with pytest.raises(RuntimeError, match="K1: TimeoutError"):
                await asyncio.wait_for(run(db, adapter, "sync"), timeout=1)

        asyncio.run(check())
        assert len(cancelled) == 5
        assert db.execute("SELECT count(*) FROM native_versions").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM canonical_current").fetchone()[0] == 1
        assert db.execute("SELECT sum(failures) FROM ops_jobs").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM ops_checks").fetchone()[0] == 2


def test_source_stops_after_five_consecutive_failures(tmp_path):
    adapter = load(registry()["tower_hamlets"], Portal())
    fetch = adapter.fetch
    attempted = []

    async def discover():
        return {f"K{i}": f"PA/{i}" for i in range(1, 12)}

    async def sometimes_broken(key):
        attempted.append(key)
        if key != "K5":
            raise ValueError("Missing details")
        return await fetch(key)

    adapter.discover = discover
    adapter.fetch = sometimes_broken
    with closing(connect(tmp_path / "planning.sqlite")) as db:
        with pytest.raises(RuntimeError) as error:
            asyncio.run(run(db, adapter, "sync"))
        assert attempted == [f"K{i}" for i in range(1, 11)]
        errors = [f"K{i}: Missing details" for i in range(1, 11) if i != 5]
        saved_error = db.execute("SELECT error FROM ops_runs").fetchone()[0]
        assert saved_error.split(" | ") == errors
        assert str(error.value) == "tower_hamlets " + " | ".join(errors)
        assert db.execute("SELECT count(*) FROM canonical_current").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM ops_checks").fetchone()[0] == 10
        assert (
            db.execute(
                "SELECT count(*) FROM ops_checks WHERE error IS NOT NULL"
            ).fetchone()[0]
            == 9
        )
        untouched = db.execute(
            "SELECT j.failures FROM ops_jobs j JOIN native_applications a "
            "ON a.id=j.application_id WHERE a.external_id='K11'"
        ).fetchone()[0]
        assert untouched == 0


@pytest.mark.parametrize("mode", ["resume", "sync"])
def test_saved_cooldown_blocks_repeated_runs_before_network(tmp_path, mode):
    adapter = load(registry()["tower_hamlets"], Portal())

    async def busy(key):
        raise PortalBusy(3600)

    adapter.fetch = busy
    with closing(connect(tmp_path / "planning.sqlite")) as db:
        with pytest.raises(RuntimeError, match="cooldown scheduled"):
            asyncio.run(run(db, adapter, "sync"))
        deadline = db.execute("SELECT due FROM ops_jobs WHERE failures=1").fetchone()[0]
        with db:
            stamp = datetime.now(UTC).isoformat()
            db.execute(
                "INSERT INTO ops_runs(source_id,started_at,finished_at,kind) "
                "VALUES(?,?,?,?)",
                (adapter.source.id, stamp, stamp, "resume"),
            )
        adapter.discover = AsyncMock(side_effect=AssertionError("Unexpected discovery"))
        adapter.fetch = AsyncMock(
            side_effect=AssertionError("Unexpected detail request")
        )
        for _ in range(3):
            with pytest.raises(RuntimeError, match="cooldown scheduled"):
                asyncio.run(run(db, adapter, mode))
        adapter.discover.assert_not_awaited()
        adapter.fetch.assert_not_awaited()
        assert db.execute("SELECT count(*) FROM ops_checks").fetchone()[0] == 1
        assert (
            db.execute("SELECT due FROM ops_jobs WHERE failures=1").fetchone()[0]
            == deadline
        )


@pytest.mark.parametrize("recovery", ["ordinary_failure", "success"])
def test_old_busy_check_does_not_pause_later_jobs(tmp_path, recovery):
    adapter = load(registry()["tower_hamlets"], Portal())
    fetch = adapter.fetch

    async def busy(key):
        raise PortalBusy(3600)

    adapter.fetch = busy
    with closing(connect(tmp_path / "planning.sqlite")) as db:
        with pytest.raises(RuntimeError, match="cooldown scheduled"):
            asyncio.run(run(db, adapter, "sync"))
        with db:
            db.execute(
                "UPDATE ops_jobs SET due=? WHERE failures=1",
                ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(),),
            )

        async def recover(key):
            if recovery == "ordinary_failure" and key == "K1":
                raise ValueError("Missing details")
            return await fetch(key)

        adapter.fetch = recover
        if recovery == "ordinary_failure":
            with pytest.raises(RuntimeError, match="K1: Missing details"):
                asyncio.run(run(db, adapter, "resume", limit=1))
        else:
            assert asyncio.run(run(db, adapter, "resume", limit=1)) == 1
        job = db.execute(
            "SELECT j.due,j.failures FROM ops_jobs j JOIN native_applications a "
            "ON a.id=j.application_id WHERE a.external_id='K1'"
        ).fetchone()
        assert datetime.fromisoformat(job["due"]) > datetime.now(UTC)
        assert job["failures"] == (2 if recovery == "ordinary_failure" else 0)
        assert asyncio.run(run(db, adapter, "resume")) == 1
        assert db.execute("SELECT count(*) FROM ops_checks").fetchone()[0] == 3
        assert db.execute("SELECT count(*) FROM canonical_current").fetchone()[0] == (
            1 if recovery == "ordinary_failure" else 2
        )


@pytest.mark.parametrize("mode", ["resume", "refresh"])
def test_application_deferral_survives_empty_runs_and_skips_only_that_job(
    tmp_path, mode
):
    path = tmp_path / "planning.sqlite"
    adapter = load(registry()["tower_hamlets"], Portal())
    fetch = adapter.fetch

    async def defer_first(key):
        if key == "K1":
            raise ApplicationDeferred(120)
        return await fetch(key)

    adapter.fetch = defer_first
    with closing(connect(path)) as db:
        before = datetime.now(UTC)
        with pytest.raises(RuntimeError, match="K1: Application deferred"):
            asyncio.run(run(db, adapter, "sync"))
        after = datetime.now(UTC)
        deadline = db.execute("SELECT due FROM ops_jobs WHERE failures=1").fetchone()[0]
        assert (
            before + timedelta(seconds=120)
            <= datetime.fromisoformat(deadline)
            <= after + timedelta(seconds=120)
        )
        assert db.execute("SELECT count(*) FROM canonical_current").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM ops_checks").fetchone()[0] == 2
        for _ in range(2):
            assert asyncio.run(run(db, adapter, "resume")) == 0
        if mode == "resume":
            with db:
                db.execute(
                    "UPDATE ops_jobs SET due=? WHERE application_id=("
                    "SELECT id FROM native_applications WHERE external_id='K2')",
                    ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(),),
                )

    fresh = load(registry()["tower_hamlets"], Portal())
    fresh.fetch = AsyncMock(wraps=fresh.fetch)
    fresh.discover = AsyncMock(side_effect=AssertionError("Unexpected discovery"))
    with closing(connect(path)) as db:
        assert asyncio.run(run(db, fresh, mode)) == 1
        fresh.fetch.assert_awaited_once_with("K2")
        fresh.discover.assert_not_awaited()
        assert db.execute("SELECT count(*) FROM ops_checks").fetchone()[0] == 3
        assert db.execute("SELECT due FROM ops_jobs WHERE failures=1").fetchone()[
            0
        ] == (deadline)


@pytest.mark.parametrize("recovery", ["ordinary_failure", "success"])
def test_old_application_deferral_does_not_block_forced_refresh(tmp_path, recovery):
    adapter = load(registry()["tower_hamlets"], Portal(missing=True))
    fetch = adapter.fetch

    async def defer(key):
        raise ApplicationDeferred(120)

    adapter.fetch = defer
    with closing(connect(tmp_path / "planning.sqlite")) as db:
        with pytest.raises(RuntimeError, match="K1: Application deferred"):
            asyncio.run(run(db, adapter, "sync"))
        with db:
            db.execute(
                "UPDATE ops_jobs SET due=?",
                ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(),),
            )

        async def recover(key):
            if recovery == "ordinary_failure":
                raise ValueError("Missing details")
            return await fetch(key)

        adapter.fetch = recover
        if recovery == "ordinary_failure":
            with pytest.raises(RuntimeError, match="K1: Missing details"):
                asyncio.run(run(db, adapter, "resume"))
        else:
            assert asyncio.run(run(db, adapter, "resume")) == 1
        job = db.execute("SELECT due,failures FROM ops_jobs").fetchone()
        assert datetime.fromisoformat(job["due"]) > datetime.now(UTC)
        assert job["failures"] == (2 if recovery == "ordinary_failure" else 0)
        adapter.fetch = AsyncMock(wraps=fetch)
        assert asyncio.run(run(db, adapter, "refresh")) == 1
        adapter.fetch.assert_awaited_once_with("K1")
        assert db.execute("SELECT count(*) FROM ops_checks").fetchone()[0] == 3
        assert db.execute("SELECT failures FROM ops_jobs").fetchone()[0] == 0
