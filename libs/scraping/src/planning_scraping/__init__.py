import asyncio
import random
import time
from urllib.parse import urljoin, urlsplit

import httpx


class Client:
    def __init__(self, source, lock):
        self.source = source
        self.lock = lock
        self.http = httpx.AsyncClient(
            timeout=30,
            headers={
                "User-Agent": "UKPlanning/1.0 (+https://github.com/kstathou/uk-planning-applications)"
            },
        )

    async def request(self, url, method="GET", **kwargs):
        base = str(self.source.base_url)
        url = urljoin(base, url)
        for _ in range(6):
            if urlsplit(url)[:2] != urlsplit(base)[:2]:
                raise ValueError("Unexpected portal origin")
            async with self.lock:
                await asyncio.sleep(
                    max(0, getattr(self.lock, "due", 0) - time.monotonic())
                )
                try:
                    r = await self.http.request(method, url, **kwargs)
                finally:
                    self.lock.due = (
                        time.monotonic() + self.source.delay * random.uniform(1, 2)
                    )
                if (
                    r.status_code in (429, 503)
                    or r.status_code >= 500
                    or "Server Problem" in r.text
                ):
                    retry = r.headers.get("retry-after", "")
                    self.lock.due = time.monotonic() + max(
                        1200, int(retry) if retry.isdigit() else 0
                    )
                    raise ValueError("Portal busy, cooldown scheduled")
            if not r.is_redirect:
                return r.raise_for_status()
            url = urljoin(url, r.headers["location"])
            if r.status_code in (301, 302, 303):
                method = "GET"
                kwargs = {}
        raise ValueError("Redirect loop")
