import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC

import pytest
from click.testing import CliRunner
from planning_cli.main import cli
from planning_scrapers import load, registry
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


def test_server_retry_after_survives_worker_exit(tmp_path):
    from datetime import datetime

    from planning_scraping import PortalBusy

    adapter = load(registry()["tower_hamlets"], Portal())

    async def busy(key):
        raise PortalBusy(3600)

    adapter.fetch = busy
    with closing(connect(tmp_path / "planning.sqlite")) as db:
        with pytest.raises(RuntimeError, match="cooldown scheduled"):
            asyncio.run(run(db, adapter, "sync"))
        retry = db.execute("SELECT due FROM ops_jobs WHERE failures=1").fetchone()[0]
        assert (
            datetime.fromisoformat(retry) - datetime.now(UTC)
        ).total_seconds() > 3500
