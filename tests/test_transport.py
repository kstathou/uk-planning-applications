import asyncio

import httpx
import pytest
from planning_scrapers import registry
from planning_scraping import Client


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


def test_gateway_retry_after_date_pauses_the_host():
    from datetime import UTC, datetime, timedelta
    from email.utils import format_datetime

    from planning_scraping import PortalBusy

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
