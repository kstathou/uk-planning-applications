from datetime import date, timedelta

from planning_normalisation import category, day, decision, postcode, status
from planning_schemas import Application
from pydantic import BaseModel, ConfigDict, Field


class CamdenRecord(BaseModel):
    model_config = ConfigDict(extra="allow")
    pk: str = Field(pattern=r"^\d+$")
    application_number: str = Field(min_length=1)
    development_description: str = ""
    development_address: str | None = None
    system_status: str | None = None
    decision_type: str | None = None
    application_type: str | None = None
    registered_date: str | None = None
    valid_from_date: str | None = None
    decision_date: str | None = None
    full_application: dict | None = None
    case_officer: str | None = None


class Adapter:
    model = CamdenRecord

    def __init__(self, source, client):
        self.source = source
        self.client = client
        self.cache = {}

    async def query(self, **params):
        return (
            await self.client.request(str(self.source.base_url), params=params)
        ).json()

    async def discover(self):
        since = (date.today() - timedelta(days=30)).isoformat()
        where = f"system_status in ('Registered','Appeal Lodged') OR system_status IS NULL OR decision_date >= '{since}T00:00:00' OR valid_from_date >= '{since}T00:00:00'"

        async def total():
            return (
                await self.query(
                    **{
                        "$where": where,
                        "$select": "count(distinct pk) as total,max(last_uploaded) as watermark",
                    }
                )
            )[0]

        before = await total()
        self.cache.clear()
        offset = 0
        while True:
            rows = await self.query(
                **{
                    "$where": where,
                    "$order": "pk, :id",
                    "$limit": 1000,
                    "$offset": offset,
                }
            )
            for row in rows:
                record = self.parse(row)
                if self.cache.setdefault(record.pk, record) != record:
                    raise ValueError("Conflicting Camden records")
            offset += len(rows)
            if len(rows) < 1000:
                break
        if (
            not self.cache
            or len(self.cache) != int(before["total"])
            or before != await total()
        ):
            raise ValueError("Incomplete Camden listing")
        return {key: r.application_number for key, r in self.cache.items()}

    def parse(self, row):
        return self.model.model_validate(
            {k: v for k, v in row.items() if k not in ("last_uploaded", "socrata_id")}
        )

    async def fetch(self, key):
        if key in self.cache:
            return self.cache[key]
        if not key.isdigit():
            raise ValueError("Invalid Camden ID")
        rows = await self.query(pk=key)
        first = self.parse(rows[0])
        if first.pk != key or any(first != self.parse(row) for row in rows):
            raise ValueError("Ambiguous Camden ID")
        return first

    def identity(self, item):
        return item.pk

    def normalise(self, row):
        return Application(
            authority_id=self.source.authority_id,
            external_id=row.pk,
            reference=row.application_number,
            source_url=(row.full_application or {}).get("url")
            or f"{self.source.base_url}?pk={row.pk}",
            proposal=row.development_description,
            address=row.development_address,
            postcode=postcode(row.development_address),
            status=status(row.system_status),
            status_raw=row.system_status,
            decision=decision(row.decision_type),
            decision_raw=row.decision_type,
            case_officer=row.case_officer,
            application_type=category(row.application_type),
            application_type_raw=row.application_type,
            dates=dict(
                validated_date=day(row.valid_from_date),
                decision_date=day(row.decision_date),
                registered_date=day(row.registered_date),
            ),
        )
