import asyncio
import re
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup
from planning_normalisation import category, day, decision, postcode, status
from planning_schemas import Application, Comments, Consultation
from pydantic import BaseModel, ConfigDict, Field


class Fields(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)


class Summary(Fields):
    reference: str = Field(alias="Reference", min_length=1)
    proposal: str = Field(alias="Proposal")
    address: str = Field(alias="Address")
    status: str = Field(alias="Status")
    decision: str | None = Field(None, alias="Decision")


class Details(Fields):
    application_type: str = Field(alias="Application Type")
    case_officer: str | None = Field(None, alias="Case Officer")
    ward: str | None = Field(None, alias="Ward")
    level: str | None = Field(None, alias="Expected Decision Level")
    applicant: str | None = Field(None, alias="Applicant Name")
    agent: str | None = Field(None, alias="Agent Name")
    agent_company: str | None = Field(None, alias="Agent Company Name")
    agent_address: str | None = Field(None, alias="Agent Address")
    environmental_assessment: str | None = Field(
        None, alias="Environmental Assessment Requested"
    )


class Dates(Fields):
    validated: str = Field(alias="Application Validated Date")
    actual_committee_date: str | None = Field(None, alias="Actual Committee Date")
    latest_neighbour_consultation_date: str | None = Field(
        None, alias="Latest Neighbour Consultation Date"
    )
    neighbour_consultation_expiry_date: str | None = Field(
        None, alias="Neighbour Consultation Expiry Date"
    )
    consultation_end_date: str | None = Field(None, alias="Consultation End Date")
    standard_consultation_expiry_date: str | None = Field(
        None, alias="Standard Consultation Expiry Date"
    )
    last_advertised_in_press_date: str | None = Field(
        None, alias="Last Advertised In Press Date"
    )
    latest_advertisement_expiry_date: str | None = Field(
        None, alias="Latest Advertisement Expiry Date"
    )
    last_site_notice_posted_date: str | None = Field(
        None, alias="Last Site Notice Posted Date"
    )
    latest_site_notice_expiry_date: str | None = Field(
        None, alias="Latest Site Notice Expiry Date"
    )
    internal_target_date: str | None = Field(None, alias="Internal Target Date")
    agreed_expiry_date: str | None = Field(None, alias="Agreed Expiry Date")
    environmental_impact_assessment_received: str | None = Field(
        None, alias="Environmental Impact Assessment Received"
    )
    temporary_permission_expiry_date: str | None = Field(
        None, alias="Temporary Permission Expiry Date"
    )


class IdoxRecord(BaseModel):
    key: str
    summary: Summary
    details: Details
    dates: Dates
    online_count: int = Field(ge=0)
    comments_open: bool | None
    total: int
    responded: int
    consultations: list[dict]
    related_cases: list[dict]
    public_comments: list[str] | None = None


def text(el):
    return " ".join(" ".join(el.stripped_strings).split())


def param(link, name):
    return parse_qs(urlsplit(link).query).get(name, [""])[0]


def fields(page):
    data = {}
    for row in page.select("tr"):
        label, value = row.find("th"), row.find("td")
        if label and value:
            data[text(label).rstrip(":")] = text(value)
    return data


def page_range(page):
    match = re.search(
        r"Showing\s+(\d+)\s*[-–]\s*(\d+)\s+of\s+([\d,]+)", text(page), re.IGNORECASE
    )
    if not match:
        raise ValueError("Missing results range")
    return tuple(int(x.replace(",", "")) for x in match.groups())


def next_page(page):
    for a in page.select("a[href]"):
        if text(a).startswith("Next"):
            return a["href"]
    raise ValueError("Missing pagination link")


def count(page, label):
    m = re.search(label + r"\s*[:(]\s*(\d+)", text(page), re.IGNORECASE)
    if not m:
        raise ValueError(f"Missing {label}")
    return int(m[1])


def parse_consultations(page):
    rows = []
    for tag in page.select("#comments > .comment") or page.select(
        "li, article, .consultee"
    ):
        if "Consultation Date:" not in text(tag) or (
            tag.name == "li" and tag.find("li")
        ):
            continue
        org, rest = text(tag).split("Consultation Date:", 1)
        match = re.match(r"\s*(\w{3} \d{1,2} \w{3} \d{4}|Not Available)(.*)", rest)
        if not match or not org.strip():
            raise ValueError("Incomplete consultation")
        response = re.search(
            r"(?:Response Date|Responded):\s*(\w{3} \d{1,2} \w{3} \d{4})", rest
        )
        rows.append(
            dict(
                organisation=org.strip(),
                consultation_date=match[1],
                response_date=response[1] if response else None,
                response_text=match[2].strip() or None,
            )
        )
    return rows


class Idox:
    model = IdoxRecord

    def __init__(self, source, client):
        self.source = source
        self.client = client

    async def page(self, url, **kw):
        response = await self.client.request(url, **kw)
        return BeautifulSoup(response.text, "html.parser")

    async def submit(self, form, url):
        data = {
            t["name"]: t.get("value", "")
            for t in form.select("input[name]")
            if t.get("type") not in ("checkbox", "radio") or t.has_attr("checked")
        }
        for select in form.select("select[name]"):
            option = select.select_one("option[selected]") or select.find("option")
            if option:
                data[select["name"]] = option.get("value", text(option))
            if select["name"] == "searchCriteria.resultsPerPage" and select.select_one(
                'option[value="100"]'
            ):
                data[select["name"]] = "100"
        method = form.get("method", "get").upper()
        return await self.page(
            urljoin(url, form.get("action") or url),
            method=method,
            **({"data": data} if method == "POST" else {"params": data}),
        )

    async def discover(self):
        url = urljoin(str(self.source.base_url), "search.do?action=currentList")
        page = await self.page(url)
        form = next(
            (
                f
                for f in page.select("form")
                if "currentlist" in f.get("action", "").lower()
                or f.select_one('[value*="Current Applications"]')
                or "Get Current Applications" in text(f)
            ),
            None,
        )
        if not form:
            raise ValueError("Missing current-list form")
        page = await self.submit(form, url)
        found = {}
        total = page_range(page)[2]
        size = page.select_one('select[name="searchCriteria.resultsPerPage"]')
        if total > 10 and size and size.select_one('option[value="100"]'):
            page = await self.submit(size.find_parent("form"), url)
        while True:
            start, end, n = page_range(page)
            if n != total or start != len(found) + 1 or end < start:
                raise ValueError("Unstable pagination")
            for a in page.select('a[href*="applicationDetails.do"]'):
                key = param(a["href"], "keyVal")
                if key:
                    parent = a.find_parent("li") or a.parent
                    m = re.search(r"Ref\. No:\s*([^|\s]+)", text(parent))
                    found[key] = m[1] if m else key
            if len(found) != end:
                raise ValueError("Listing count mismatch")
            if end == total:
                return found
            page = await self.page(next_page(page))

    def link(self, key, tab):
        return urljoin(
            str(self.source.base_url),
            "applicationDetails.do?" + urlencode(dict(keyVal=key, activeTab=tab)),
        )

    async def fetch(self, key):
        async def get(tab, url=None):
            for _ in range(2):
                p = await self.page(url or self.link(key, tab))
                if any(
                    param(a["href"], "keyVal") == key
                    for a in p.select('a[href*="applicationDetails.do"]')
                ):
                    return p
            raise ValueError(f"Wrong application or missing {tab}")

        tasks = [
            asyncio.create_task(get(tab))
            for tab in (
                "summary",
                "details",
                "dates",
                "makeComment",
                "consulteeComments",
            )
        ]
        try:
            summary, detail_page, date_page, comments, consult = await asyncio.gather(
                *tasks
            )
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        info = fields(detail_page)
        dates = fields(date_page)
        tab = next(
            (
                a
                for a in comments.select("a[href]")
                if param(a["href"], "activeTab") == "makeComment" and "(" in text(a)
            ),
            comments,
        )
        online = count(tab, r"\bComments")
        if not re.search(
            r"Make a Comment|comments may not be submitted",
            text(comments),
            re.IGNORECASE,
        ):
            raise ValueError("Missing comments section")
        opened = (
            False
            if "may not be submitted" in text(comments)
            else True
            if "Login and make a comment" in text(comments)
            else None
        )
        entries = None
        public = next(
            (
                a["href"]
                for a in comments.select("a[href]")
                if param(a["href"], "activeTab")
                in ("neighbourComments", "publicComments")
            ),
            None,
        )
        if public:
            entries = []
            while public:
                p = await get("public", public)
                items = [
                    text(li)
                    for li in p.select(
                        "#commentsList > li, .comment, .commentsList > li"
                    )
                ]
                entries.extend(items)
                if not items and online:
                    raise ValueError("Unrecognised public comments")
                if "Showing" not in text(p):
                    break
                start, end, n = page_range(p)
                if end != len(entries) or not items:
                    raise ValueError("Incomplete comments")
                public = next_page(p) if end < n else None
        total = count(consult, "Total Consulted")
        responded = count(consult, "Consultees Responded")
        rows = []
        while len(rows) < total:
            items = parse_consultations(consult)
            if not items:
                raise ValueError("Empty consultation page")
            if "Showing" in text(consult):
                start, end, n = page_range(consult)
                if (
                    n != total
                    or start != len(rows) + 1
                    or end != len(rows) + len(items)
                ):
                    raise ValueError("Incomplete consultations")
            rows.extend(items)
            if len(rows) < total:
                consult = await get("consulteeComments", next_page(consult))
        if len(rows) != total or responded > total:
            raise ValueError("Invalid consultation totals")
        related = []
        tab = next(
            (
                a
                for a in summary.select("a[href]")
                if param(a["href"], "activeTab") == "relatedCases"
            ),
            summary,
        )
        expected = count(tab, "Related Cases")
        if expected:
            page = await get("relatedCases")
            for li in page.select("#relatedItems li") or page.select("li"):
                a = li.select_one('a[href*="keyVal="]')
                if not a or li.find("li") or param(a["href"], "keyVal") == key:
                    continue
                related.append(
                    dict(
                        external_id=param(a["href"], "keyVal"),
                        description=text(a),
                        metadata=text(li).partition("Ref. No:")[2].strip(),
                    )
                )
            if len(related) != expected:
                raise ValueError("Incomplete related cases")
        return self.model(
            key=key,
            summary=fields(summary),
            details=info,
            dates=dates,
            online_count=online,
            comments_open=opened,
            total=total,
            responded=responded,
            consultations=sorted(rows, key=str),
            related_cases=sorted(related, key=str),
            public_comments=sorted(entries) if entries is not None else None,
        )

    def identity(self, item):
        return item.key

    def normalise(self, item):
        s = item.summary
        d = item.details.model_dump(by_alias=True)
        dates = {
            re.sub("[^a-z0-9]+", "_", k.lower()).strip("_"): day(v)
            for k, v in item.dates.model_dump(by_alias=True, exclude_unset=True).items()
            if k not in item.dates.model_extra
        }
        extra = s.model_extra
        dates["validated_date"] = dates.pop("application_validated_date")
        dates["decision_date"] = day(extra.get("Decision Issued Date"))
        rows = [
            Consultation(
                **{
                    **r,
                    "consultation_date": day(r["consultation_date"]),
                    "response_date": day(r["response_date"]),
                }
            )
            for r in item.consultations
        ]
        return Application(
            authority_id=self.source.authority_id,
            external_id=item.key,
            reference=s.reference,
            source_url=self.link(item.key, "summary"),
            proposal=s.proposal,
            address=s.address,
            postcode=postcode(s.address),
            ward=d.get("Ward"),
            application_type=category(item.details.application_type),
            application_type_raw=item.details.application_type,
            status=status(s.status),
            status_raw=s.status,
            decision=decision(s.decision),
            decision_raw=s.decision,
            dates=dates,
            applicant=d.get("Applicant Name"),
            agent=d.get("Agent Name"),
            agent_company=d.get("Agent Company Name"),
            agent_address=d.get("Agent Address"),
            case_officer=d.get("Case Officer"),
            decision_level=d.get("Expected Decision Level"),
            environmental_assessment_requested={"Yes": True, "No": False}.get(
                d.get("Environmental Assessment Requested")
            ),
            appeal_decision=extra.get("Appeal Decision"),
            comments=Comments(
                count_scope="online_only",
                online_count=item.online_count,
                consultation_open=item.comments_open,
                total_consultees=item.total,
                consultees_responded=item.responded,
                entries=None
                if item.public_comments is None
                else [{"text": t} for t in item.public_comments],
            ),
            consultations=rows,
            related_cases=item.related_cases,
        )
