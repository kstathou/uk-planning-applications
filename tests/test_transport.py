import asyncio
from types import SimpleNamespace

import httpx
import planning_scraping
import pytest
from planning_scrapers import registry
from planning_scraping import ApplicationDeferred, Client, PortalBusy


def test_retries_read_error():
    async def check():
        calls = 0

        async def respond(request):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise httpx.ReadError("connection dropped", request=request)
            return httpx.Response(200, text="complete response")

        source = registry()["tower_hamlets"].model_copy(update={"delay": 0})
        client = Client(source, asyncio.Lock())
        await client.http.aclose()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond)
        ) as client.http:
            response = await client.request("applicationDetails.do")
        assert response.text == "complete response"
        assert calls == 2

    asyncio.run(check())


def test_retry_limit_and_shared_cooldown():
    async def check():
        calls = 0

        async def dropped(request):
            nonlocal calls
            calls += 1
            raise httpx.ReadError("still disconnected", request=request)

        source = registry()["tower_hamlets"].model_copy(update={"delay": 0})
        client = Client(source, asyncio.Lock())
        await client.http.aclose()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(dropped)
        ) as client.http:
            with pytest.raises(httpx.ReadError, match="still disconnected"):
                await client.request("page")
        assert calls == 3

        calls = 0

        async def busy(request):
            nonlocal calls
            calls += 1
            return httpx.Response(429, headers={"Retry-After": "1800"})

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(busy)
        ) as client.http:
            outcomes = await asyncio.gather(
                *(client.request(f"page/{n}") for n in range(4)),
                return_exceptions=True,
            )
        assert calls == 1
        assert all("cooldown scheduled" in str(outcome) for outcome in outcomes)

    asyncio.run(check())


def test_two_requests_overlap_but_a_third_waits():
    async def check():
        active = peak = 0
        two_started = asyncio.Event()
        release = asyncio.Event()

        async def respond(request):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active == 2:
                two_started.set()
            await release.wait()
            active -= 1
            return httpx.Response(200)

        source = registry()["tower_hamlets"].model_copy(
            update={"delay": 0, "request_concurrency": 2}
        )
        client = Client(source, asyncio.Lock())
        await client.http.aclose()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond)
        ) as client.http:
            tasks = [asyncio.create_task(client.request(f"page/{n}")) for n in range(3)]
            try:
                await asyncio.wait_for(two_started.wait(), timeout=1)
                assert active == 2
            finally:
                release.set()
                await asyncio.gather(*tasks)
        assert peak == 2

    asyncio.run(check())


@pytest.mark.parametrize("response_seconds", [0.25, 2.0])
def test_response_completion_does_not_delay_next_start(monkeypatch, response_seconds):
    async def check():
        clock = 0.0
        starts = []

        async def advance(seconds):
            nonlocal clock
            clock += seconds

        async def respond(request):
            nonlocal clock
            starts.append(clock)
            clock += response_seconds
            return httpx.Response(200, text="complete response")

        monkeypatch.setattr(
            planning_scraping, "time", SimpleNamespace(monotonic=lambda: clock)
        )
        monkeypatch.setattr(
            planning_scraping, "random", SimpleNamespace(uniform=lambda low, high: 1.5)
        )
        monkeypatch.setattr(
            planning_scraping,
            "asyncio",
            SimpleNamespace(Semaphore=asyncio.Semaphore, sleep=advance),
        )
        source = registry()["tower_hamlets"].model_copy(update={"delay": 1})
        client = Client(source, asyncio.Lock())
        await client.http.aclose()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond)
        ) as client.http:
            for page in ("first", "second"):
                response = await client.request(page)
                assert response.text == "complete response"
        assert starts == [0.0, max(1.5, response_seconds)]

    asyncio.run(check())


@pytest.mark.parametrize("status", [500, 502, 504])
def test_gateway_timeout_does_not_block_other_pages(status):
    async def check():
        failed_calls = 0

        async def respond(request):
            nonlocal failed_calls
            if request.url.path.endswith("broken"):
                failed_calls += 1
                return httpx.Response(status, text="<title>Server Problem</title>")
            return httpx.Response(200, text="healthy page")

        source = registry()["tower_hamlets"].model_copy(update={"delay": 0})
        client = Client(source, asyncio.Lock())
        await client.http.aclose()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond)
        ) as client.http:
            with pytest.raises(httpx.HTTPStatusError):
                await client.request("broken")
            assert (await client.request("healthy")).text == "healthy page"
        assert failed_calls == 3

    asyncio.run(check())


@pytest.mark.parametrize(
    ("status", "retry_after", "expected_seconds"),
    [
        (429, "5", 5),
        (504, "5", 5),
        (503, "0", 1),
        (503, "Thu, 01 Jan 1970 00:00:00 GMT", 1),
        (503, None, 60),
        (503, "not a date or delay", 60),
        (503, "-5", 60),
    ],
)
def test_retry_after_deadline(status, retry_after, expected_seconds):
    async def check():
        calls = 0

        async def respond(request):
            nonlocal calls
            calls += 1
            headers = {"Retry-After": retry_after} if retry_after is not None else {}
            return httpx.Response(status, headers=headers)

        source = registry()["tower_hamlets"].model_copy(update={"delay": 0})
        client = Client(source, asyncio.Lock())
        await client.http.aclose()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond)
        ) as client.http:
            with pytest.raises(PortalBusy) as error:
                await client.request("busy")
            assert error.value.retry_after == expected_seconds
            with pytest.raises(PortalBusy) as subsequent:
                await client.request("another-page")
            assert 0 < subsequent.value.retry_after <= expected_seconds
        assert calls == 1

    asyncio.run(check())


def test_gateway_retry_after_date_pauses_the_host():
    from datetime import UTC, datetime, timedelta
    from email.utils import format_datetime

    async def check():
        source = registry()["tower_hamlets"].model_copy(update={"delay": 0})
        client = Client(source, asyncio.Lock())
        await client.http.aclose()
        until = datetime.now(UTC) + timedelta(hours=2)
        transport = httpx.MockTransport(
            lambda request: httpx.Response(
                504, headers={"Retry-After": format_datetime(until)}
            )
        )
        async with httpx.AsyncClient(transport=transport) as client.http:
            with pytest.raises(PortalBusy) as error:
                await client.request("page")
        assert 7100 < error.value.retry_after <= 7200

    asyncio.run(check())


@pytest.mark.parametrize("status", [500, 502, 504])
def test_gateway_retry_defers_only_affected_application(status):
    async def check():
        calls = []

        async def respond(request):
            key = request.url.params["keyVal"]
            calls.append(key)
            if key == "K1":
                return httpx.Response(status, headers={"Retry-After": "120"})
            return httpx.Response(200, text="healthy application")

        source = registry()["tower_hamlets"].model_copy(update={"delay": 0})
        client = Client(source, asyncio.Lock())
        await client.http.aclose()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond)
        ) as client.http:
            with pytest.raises(ApplicationDeferred) as error:
                await client.request(
                    "applicationDetails.do?keyVal=K1&activeTab=summary"
                )
            assert error.value.retry_after == 120
            response = await client.request(
                "applicationDetails.do?keyVal=K2&activeTab=summary"
            )
            assert response.text == "healthy application"
        assert calls == ["K1", "K2"]

    asyncio.run(check())


def test_queued_sibling_tabs_observe_application_deadline():
    async def check():
        calls = []
        summary_started = asyncio.Event()
        release_summary = asyncio.Event()

        async def respond(request):
            key, tab = request.url.params["keyVal"], request.url.params["activeTab"]
            calls.append((key, tab))
            if (key, tab) == ("K1", "summary"):
                summary_started.set()
                await release_summary.wait()
                return httpx.Response(504, headers={"Retry-After": "120"})
            return httpx.Response(200, text="healthy application")

        source = registry()["tower_hamlets"].model_copy(
            update={"delay": 0, "request_concurrency": 1}
        )
        client = Client(source, asyncio.Lock())
        await client.http.aclose()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond)
        ) as client.http:
            tasks = [
                asyncio.create_task(
                    client.request("applicationDetails.do?keyVal=K1&activeTab=summary")
                )
            ]
            try:
                await asyncio.wait_for(summary_started.wait(), timeout=1)
                tasks.extend(
                    asyncio.create_task(
                        client.request(
                            f"applicationDetails.do?keyVal={key}&activeTab={tab}"
                        )
                    )
                    for key, tab in [
                        ("K1", "details"),
                        ("K1", "dates"),
                        ("K2", "summary"),
                    ]
                )
                await asyncio.sleep(0)
                release_summary.set()
                outcomes = await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True), timeout=1
                )
            finally:
                release_summary.set()
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        assert calls == [("K1", "summary"), ("K2", "summary")]
        assert all(isinstance(outcome, ApplicationDeferred) for outcome in outcomes[:3])
        assert all(0 < outcome.retry_after <= 120 for outcome in outcomes[:3])
        assert outcomes[3].status_code == 200
        assert outcomes[3].text == "healthy application"

    asyncio.run(check())


@pytest.mark.parametrize("retry_after", [None, "not a date or delay", "-5"])
def test_invalid_gateway_retry_after_uses_bounded_retries(retry_after):
    async def check():
        calls = []

        async def respond(request):
            key = request.url.params["keyVal"]
            calls.append(key)
            if key == "K1":
                headers = (
                    {"Retry-After": retry_after} if retry_after is not None else {}
                )
                return httpx.Response(504, headers=headers, text="Server Problem")
            return httpx.Response(200, text="healthy application")

        source = registry()["tower_hamlets"].model_copy(update={"delay": 0})
        client = Client(source, asyncio.Lock())
        await client.http.aclose()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond)
        ) as client.http:
            with pytest.raises(httpx.HTTPStatusError):
                await client.request(
                    "applicationDetails.do?keyVal=K1&activeTab=summary"
                )
            assert (
                await client.request(
                    "applicationDetails.do?keyVal=K2&activeTab=summary"
                )
            ).text == "healthy application"
        assert calls == ["K1", "K1", "K1", "K2"]

    asyncio.run(check())


@pytest.mark.parametrize(
    ("status", "url"),
    [
        (429, "applicationDetails.do?keyVal=K1&activeTab=summary"),
        (503, "applicationDetails.do?keyVal=K1&activeTab=summary"),
        (504, "applicationDetails.do?activeTab=summary"),
        (504, "search.do?keyVal=K1"),
    ],
)
def test_retry_after_outside_application_gateway_scope_pauses_host(status, url):
    async def check():
        calls = 0

        async def respond(request):
            nonlocal calls
            calls += 1
            return httpx.Response(status, headers={"Retry-After": "5"})

        source = registry()["tower_hamlets"].model_copy(update={"delay": 0})
        client = Client(source, asyncio.Lock())
        await client.http.aclose()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond)
        ) as client.http:
            with pytest.raises(PortalBusy) as error:
                await client.request(url)
            assert error.value.retry_after == 5
            with pytest.raises(PortalBusy):
                await client.request(
                    "applicationDetails.do?keyVal=K2&activeTab=summary"
                )
        assert calls == 1

    asyncio.run(check())
