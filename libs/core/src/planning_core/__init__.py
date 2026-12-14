from typing import Protocol

from planning_schemas import Application, Model
from pydantic import BaseModel, Field, HttpUrl


class Source(Model):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]+$")
    authority: str | None = None

    @property
    def authority_id(self) -> str:
        return self.authority or self.id

    name: str
    country: str
    provider: str
    base_url: HttpUrl
    enabled: bool = True
    native_version: int = 1
    normaliser_version: int = 1
    delay: float = Field(default=2, ge=0)
    request_concurrency: int = Field(default=1, ge=1, le=2)
    application_timeout: float = Field(default=180, gt=0)
    discovery_hours: int = 24
    active_hours: int = 24
    decided_days: int = 30
    capabilities: dict[str, bool]


class Scraper[T: BaseModel](Protocol):
    source: Source
    model: type[T]

    async def discover(self) -> dict[str, str]: ...
    async def fetch(self, key: str) -> T: ...
    def identity(self, item: T) -> str: ...
    def normalise(self, item: T) -> Application: ...
