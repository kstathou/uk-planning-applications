from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, NonNegativeInt


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Comments(Model):
    count_scope: Literal["online_only", "all", "unknown"] = "unknown"
    online_count: NonNegativeInt | None = None
    total_count: NonNegativeInt | None = None
    support_count: NonNegativeInt | None = None
    objection_count: NonNegativeInt | None = None
    neutral_count: NonNegativeInt | None = None
    consultation_open: bool | None = None
    total_consultees: NonNegativeInt | None = None
    consultees_responded: NonNegativeInt | None = None
    entries: list[dict] | None = None


class Consultation(Model):
    organisation: str
    consultation_date: date | None = None
    response_date: date | None = None
    response_text: str | None = None


class Application(Model):
    authority_id: str
    external_id: str = Field(min_length=1)
    reference: str = Field(min_length=1)
    source_url: HttpUrl
    proposal: str
    address: str | None = None
    postcode: str | None = None
    ward: str | None = None
    application_type: str = "unknown"
    application_type_raw: str | None = None
    status: Literal[
        "received",
        "validated",
        "under_consideration",
        "decided",
        "withdrawn",
        "invalid",
        "closed",
        "unknown",
    ]
    status_raw: str | None = None
    decision: (
        Literal[
            "approved",
            "approved_with_conditions",
            "refused",
            "unknown",
            "prior_approval_required",
            "prior_approval_not_required",
        ]
        | None
    ) = None
    decision_raw: str | None = None
    dates: dict[str, date | None]
    applicant: str | None = None
    agent: str | None = None
    agent_company: str | None = None
    agent_address: str | None = None
    case_officer: str | None = None
    decision_level: str | None = None
    environmental_assessment_requested: bool | None = None
    appeal_decision: str | None = None
    comments: Comments = Comments()
    consultations: list[Consultation] | None = None
    related_cases: list[dict] | None = None


SCHEMA_VERSION = 1
