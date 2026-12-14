import asyncio
import json
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from planning_dashboard.main import create_app
from planning_scrapers import load, registry
from planning_scraping import Client
from planning_storage import connect, register
from planning_worker import run, writer
from starlette.testclient import TestClient


@dataclass
class Portal:
    count: int = 0
    incomplete: bool = False
    missing: bool = False
    bad_range: bool = False
    bad_date: bool = False

    async def request(self, url, **kwargs):
        page = urlsplit(url)
        q = parse_qs(page.query)
        if page.path.endswith("search.do"):
            body = '<form method="post" action="currentListResults.do"><input name="token" value="ok"><input type="submit" value="Get Current Applications"></form>'
        elif page.path.endswith("currentListResults.do"):
            assert kwargs["data"]["token"] == "ok"
            body = (
                "Showing 1-1 of 1"
                if self.missing
                else 'Showing 1-1 of 2 <a href="pagedSearchResults.do">Next</a>'
            )
            body += '<li><a href="applicationDetails.do?keyVal=K1">First</a> Ref. No: PA/1</li>'
        elif page.path.endswith("pagedSearchResults.do"):
            body = 'Showing 2-2 of 2 <li><a href="applicationDetails.do?keyVal=K2">Second</a> Ref. No: PA/2</li>'
            if self.bad_range:
                body = body.replace("K2", "K1")
        else:
            key = q["keyVal"][0]
            tab = q["activeTab"][0]
            body = f'<a href="applicationDetails.do?keyVal={key}">Details</a> Comments ({self.count}) Related Cases (2)'
            tables = {
                "summary": {
                    "Reference": "PA/" + key[-1],
                    "Proposal": "Conversion to hotel",
                    "Status": "Registered",
                    "Address": "Wickside, E9 5HB",
                },
                "details": {
                    "Application Type": "Non-material amendment",
                    "Ward": "Bow East",
                    "Custom field": "kept",
                },
                "dates": {
                    "Application Validated Date": "bad"
                    if self.bad_date
                    else "Mon 07 Dec 2026",
                    "Internal Target Date": "Not Available",
                },
            }
            if tab in tables:
                body += (
                    "<table>"
                    + "".join(
                        f"<tr><th>{k}</th><td>{v}</td></tr>"
                        for k, v in tables[tab].items()
                    )
                    + "</table>"
                )
            elif tab == "makeComment":
                body += " Make a Comment Login and make a comment."
            elif tab == "consulteeComments":
                idx = int(q.get("page", ["1"])[0])
                body += f" Total Consulted: 2 Consultees Responded: 0 Showing {idx}-{idx} of 2 <div id='comments'><div class='comment'><h2>Agency {idx}</h2>Consultation Date: Tue 04 Aug 2026</div></div>"
                if idx == 1:
                    body += f'<a href="applicationDetails.do?keyVal={key}&activeTab=consulteeComments&page=2">Next</a>'
                elif self.incomplete:
                    body = "Server Problem"
            elif tab == "relatedCases":
                body += '<li><a href="propertyDetails.do?keyVal=PROPLPI_42">Property</a></li>'
                body += '<li><a href="applicationDetails.do?keyVal=X">Another case</a> Ref. No: PA/X | Status: Decided</li>'
            else:
                raise AssertionError(tab)
        return httpx.Response(200, text=body)


@pytest.fixture
def store(tmp_path):
    db = connect(tmp_path / "test.db")
    yield db
    db.close()


def crawl(db, portal, mode="refresh", source="tower_hamlets"):
    return asyncio.run(run(db, load(registry()[source], portal), mode))


def size(db, table):
    return db.execute("SELECT count(*) FROM " + table).fetchone()[0]


def test_consultations_with_unavailable_dates():
    class LegacyPortal(Portal):
        async def request(self, url, **kwargs):
            response = await super().request(url, **kwargs)
            return httpx.Response(
                200, text=response.text.replace("Tue 04 Aug 2026", "Not Available")
            )

    adapter = load(registry()["tower_hamlets"], LegacyPortal())
    native = asyncio.run(adapter.fetch("K1"))
    canonical = adapter.normalise(native)
    assert len(native.consultations) == len(canonical.consultations) == 2
    assert all(r["consultation_date"] == "Not Available" for r in native.consultations)
    assert all(r.consultation_date is None for r in canonical.consultations)
    assert all(r.response_text is None for r in canonical.consultations)


def test_history_replay_and_dashboard(store, tmp_path):
    p = Portal()
    assert crawl(store, p, "sync") == 2
    crawl(store, p)
    assert size(store, "native_versions") == 2
    assert size(store, "ops_checks") == 4
    assert size(store, "canonical_consultations") == 4
    assert size(store, "canonical_related_cases") == 4
    assert (
        "Custom field"
        in store.execute("SELECT payload_json FROM native_versions").fetchone()[0]
    )
    for p.count in (2, 0):
        crawl(store, p)
    assert size(store, "v_recent_changes") == 4
    assert size(store, "v_current_applications") == 2
    adapter = load(
        registry()["tower_hamlets"].model_copy(update={"normaliser_version": 2})
    )
    for _ in range(2):
        asyncio.run(run(store, adapter, "rebuild"))
    assert size(store, "canonical_versions") == 12
    assert size(store, "v_application_history") == 6
    assert size(store, "v_recent_changes") == 4
    assert not store.execute("pragma foreign_key_check").fetchall()
    with TestClient(create_app(tmp_path / "test.db")) as client:
        for path in [
            "/",
            "/coverage",
            "/applications",
            "/applications/1?old=1&new=2",
            "/changes",
            "/applications.csv?q=hotel",
        ]:
            r = client.get(path)
            assert r.status_code == 200
            assert ("Tower Hamlets" if path == "/coverage" else "PA/1") in r.text
        assert "PA/1" not in client.get("/applications.csv?q=banana").text


def test_failure_and_reconciliation(store):
    crawl(store, Portal(), "sync")
    with pytest.raises(RuntimeError):
        crawl(store, Portal(bad_range=True), "sync")
    assert (
        store.execute("SELECT sum(listed) FROM native_applications").fetchone()[0] == 2
    )
    with pytest.raises(RuntimeError):
        crawl(store, Portal(incomplete=True))
    assert size(store, "native_versions") == 2
    assert crawl(store, Portal(missing=True, count=1), "sync") == 1
    assert size(store, "native_versions") == 3
    assert size(store, "v_current_applications") == 2


def test_failed_normalisation(store):
    with pytest.raises(RuntimeError):
        crawl(store, Portal(bad_date=True), "sync")
    assert size(store, "native_versions") == 2
    assert size(store, "canonical_versions") == 0
    assert size(store, "ops_checks") == 2


def test_empty_timeout_message_keeps_exception_type(store):
    crawl(store, Portal(), "sync")

    class TimedOutPortal:
        async def request(self, url, **kwargs):
            raise httpx.ReadTimeout("")

    with pytest.raises(RuntimeError, match="ReadTimeout"):
        crawl(store, TimedOutPortal())
    errors = store.execute(
        "SELECT error FROM ops_checks WHERE error IS NOT NULL"
    ).fetchall()
    assert len(errors) == 2
    assert all("ReadTimeout" in row[0] for row in errors)


def test_sources(store):
    for s in registry().values():
        register(store, load(s))
    assert size(store, "native_schemas") == 3
    for s in ("leeds", "tower_hamlets"):
        crawl(store, Portal(), "sync", s)
    assert size(store, "v_current_applications") == 4
    with pytest.raises(ValueError):
        load(registry()["camden"]).model.model_validate({"key": "x"})


def test_camden(store):
    class API:
        async def request(self, url, params):
            if "$select" in params:
                return httpx.Response(200, json=[{"total": "1"}])
            return httpx.Response(
                200,
                json=[
                    {
                        "pk": "1",
                        "application_number": "CAM/1",
                        "system_status": "Decided",
                        "decision_type": "Granted",
                        "valid_from_date": "2026-01-01T00:00:00",
                        "new_field": "any",
                    }
                ],
            )

    crawl(store, API(), "sync", "camden")
    crawl(store, API(), "refresh", "camden")
    assert size(store, "native_versions") == 1
    row = store.execute("SELECT * FROM v_current_applications").fetchone()
    assert row["decision"] == "approved" and row["online_count"] is None
    assert json.loads(row["payload_json"])["consultations"] is None


def test_writer(tmp_path):
    with (
        writer(tmp_path / "one"),
        pytest.raises(RuntimeError),
        writer(tmp_path / "one"),
    ):
        pass


def test_requests():
    async def check():
        c = Client(registry()["tower_hamlets"], asyncio.Lock())
        await c.http.aclose()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(503))
        ) as c.http:
            with pytest.raises(ValueError, match="origin"):
                await c.request("https://example.org/")
            with pytest.raises(ValueError, match="busy"):
                await c.request("test")
            assert c.lock.due > 0

    asyncio.run(check())


def test_failed_tab_cancels_other_detail_requests():
    async def check():
        active = set()

        class BrokenPortal:
            async def request(self, url):
                tab = parse_qs(urlsplit(url).query)["activeTab"][0]
                if tab == "summary":
                    raise ValueError("failed summary")
                active.add(tab)
                try:
                    await asyncio.Event().wait()
                finally:
                    active.remove(tab)

        adapter = load(registry()["tower_hamlets"], BrokenPortal())
        with pytest.raises(ValueError, match="failed summary"):
            await asyncio.wait_for(adapter.fetch("K1"), timeout=1)
        assert not active

    asyncio.run(check())
