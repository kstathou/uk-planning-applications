import asyncio
import math
import random
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit

import httpx


class PortalBusy(ValueError):
    def __init__(self, retry_after, detail=""):
        self.retry_after = math.ceil(retry_after)
        super().__init__(
            f"Portal busy{detail}, cooldown scheduled for {self.retry_after} seconds"
        )


class Client:
    def __init__(self, source, lock):
        self.source = source
        self.lock = lock
        if not hasattr(lock, "slots"):
            lock.slots = asyncio.Semaphore(
                getattr(lock, "request_limit", source.request_concurrency)
            )
        lock.delay = max(getattr(lock, "delay", 0), source.delay)
        self.http = httpx.AsyncClient(
            timeout=30,
            headers={
                "User-Agent": "UKPlanning/1.0 (+https://github.com/kstathou/uk-planning-applications)"
            },
        )

    @asynccontextmanager
    async def slot(self):
        async with self.lock.slots:
            while True:
                async with self.lock:
                    current = time.monotonic()
                    if getattr(self.lock, "cooldown_until", 0) > current:
                        raise PortalBusy(self.lock.cooldown_until - current)
                    pause = max(0, getattr(self.lock, "due", 0) - current)
                    if not pause:
                        self.lock.due = current + self.lock.delay * random.uniform(1, 2)
                        break
                await asyncio.sleep(pause)
            yield

    async def request(self, url, method="GET", **kwargs):
        base = str(self.source.base_url)
        url = urljoin(base, url)
        for _ in range(6):
            if urlsplit(url)[:2] != urlsplit(base)[:2]:
                raise ValueError("Unexpected portal origin")
            for attempt in range(3):
                try:
                    async with self.slot():
                        r = await self.http.request(method, url, **kwargs)
                        if (
                            r.status_code in (429, 503)
                            or (r.is_error and "retry-after" in r.headers)
                            or (r.is_success and "Server Problem" in r.text)
                        ):
                            retry = r.headers.get("retry-after", "")
                            try:
                                seconds = int(retry)
                                if seconds < 0:
                                    seconds = None
                            except ValueError:
                                try:
                                    seconds = max(
                                        0,
                                        (
                                            parsedate_to_datetime(retry)
                                            - datetime.now(UTC)
                                        ).total_seconds(),
                                    )
                                except (TypeError, ValueError, OverflowError):
                                    seconds = None
                            retry_after = max(1, seconds) if seconds is not None else 60
                            self.lock.cooldown_until = time.monotonic() + retry_after
                            self.lock.due = self.lock.cooldown_until
                            reason = (
                                f"Retry-After={retry!r}"
                                if "retry-after" in r.headers
                                else "HTTP status"
                                if r.is_error
                                else "portal error page"
                            )
                            raise PortalBusy(
                                retry_after,
                                f" ({reason}, HTTP {r.status_code} at {url})",
                            )
                    if r.status_code in (500, 502, 504) and attempt < 2:
                        self.lock.due = max(
                            self.lock.due,
                            time.monotonic() + self.lock.delay * 2**attempt,
                        )
                        continue
                    break
                except httpx.TransportError:
                    if attempt == 2:
                        raise
                    self.lock.due = max(
                        self.lock.due,
                        time.monotonic() + self.lock.delay * 2**attempt,
                    )
            if not r.is_redirect:
                return r.raise_for_status()
            url = urljoin(url, r.headers["location"])
            if r.status_code in (301, 302, 303):
                method = "GET"
                kwargs = {}
        raise ValueError("Redirect loop")
