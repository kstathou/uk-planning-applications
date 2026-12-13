import csv
import io
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from jinja2 import Environment, FileSystemLoader
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

ROOT = Path(__file__).parent
PAGES = {
    "/": "Overview",
    "/applications": "Applications",
    "/changes": "Recent changes",
    "/coverage": "Coverage",
}
OPTIONS = {
    "authority_name": "Authority",
    "status": "Status",
    "decision": "Decision",
    "ward": "Ward",
    "application_type": "Type",
    "count_scope": "Comment scope",
}
DATES = {
    "validated_date": "Validation",
    "decision_date": "Decision",
    "consultation_end": "Consultation end",
}
ORDER = {
    "Latest update": "observed_at DESC",
    "Latest validation": "validated_date DESC",
    "Oldest validation": "validated_date ASC NULLS LAST",
    "Deadline": "consultation_end ASC NULLS LAST",
    "Most comments": "coalesce(total_count,online_count) DESC",
    "Reference": "reference",
}
FIELDS = "application_id,reference,authority_name,address,postcode,ward,proposal,application_type,status,decision,validated_date,decision_date,consultation_end,online_count,total_count,count_scope,source_url,observed_at"
SIZE = 25


def label(value):
    return str(value).replace("_", " ").title()


def display(value):
    if value is None or value == "":
        return "Unavailable"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False, indent=2)
    return value


def safe_url(value):
    try:
        if (
            value
            and urlsplit(value).scheme in ("http", "https")
            and urlsplit(value).hostname
        ):
            return value
    except ValueError:
        pass
    return None


templates = Environment(loader=FileSystemLoader(ROOT / "templates"), autoescape=True)
templates.filters.update(
    label=label, display=display, decode=json.loads, safe_url=safe_url
)
templates.globals.update(pages=PAGES, options=OPTIONS, dates=DATES, orders=ORDER)


def query(params):
    conditions = []
    values = []
    for field in OPTIONS:
        if params.get(field):
            conditions.append(f"{field}=?")
            values.append(params[field])
    for field in DATES:
        for suffix, op in (("_from", ">="), ("_to", "<=")):
            if value := params.get(field + suffix):
                conditions.append(f"{field} {op} ?")
                values.append(value)
    text = params.get("q", "").strip()
    if len(text) >= 3:
        conditions.append(
            "id IN (SELECT rowid FROM canonical_search WHERE canonical_search MATCH ?)"
        )
        values.append('"' + text.replace('"', '""') + '"')
    elif text:
        fields = ("reference", "address", "proposal", "postcode")
        conditions.append(
            "(" + " OR ".join(f"instr(lower({key}),lower(?))" for key in fields) + ")"
        )
        values.extend([text] * len(fields))
    if minimum := params.get("min_comments"):
        conditions.append("coalesce(total_count,online_count)>=?")
        values.append(integer(minimum, 0))
    if event := params.get("event"):
        conditions.append(
            "EXISTS (SELECT 1 FROM json_each(changes_json) WHERE instr(lower(key),lower(?)))"
        )
        values.append(event)
    return (" WHERE " + " AND ".join(conditions) if conditions else ""), values


def integer(value, minimum=1):
    try:
        return min(max(int(value), minimum), 2**31 - 1)
    except ValueError as exc:
        raise HTTPException(400, "Expected an integer") from exc


def export(uri, sql, params):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(FIELDS.split(","))
    with closing(sqlite3.connect(uri, uri=True, check_same_thread=False)) as db:
        for row in db.execute(sql, params):
            writer.writerow(
                "'" + v
                if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@"))
                else v
                for v in row
            )
            if output.tell() > 32768:
                yield output.getvalue()
                output.seek(0)
                output.truncate()
        yield output.getvalue()


def summary(db, source, values):
    stats = db.execute(
        f"""SELECT count(*) AS total,count(distinct authority_id) AS authorities,
        count(*) FILTER (WHERE status IN ('received','validated','under_consideration')) AS pending,
        count(*) FILTER (WHERE decision_date BETWEEN date('now','-6 days') AND date('now')) AS decided,
        count(*) FILTER (WHERE consultation_end >= date('now')) AS upcoming,
        count(*) FILTER (WHERE validated_date BETWEEN date('now','-6 days') AND date('now')) AS validated,
        count(coalesce(total_count,online_count)) AS reporting
        FROM {source}""",
        values,
    ).fetchone()
    median = db.execute(
        f"""WITH elapsed AS (
              SELECT julianday(decision_date)-julianday(validated_date) AS days FROM {source}
            ), ranked AS (
              SELECT days,row_number() OVER (ORDER BY days) AS rn,count(*) OVER () AS n
              FROM elapsed WHERE days>=0
            )
            SELECT avg(days),max(n) FROM ranked WHERE rn IN ((n+1)/2,(n+2)/2)""",
        values,
    ).fetchone()
    charts = {}

    for heading, field, ordering in [
        ("Validations by month", "substr(validated_date,1,7)", "1 DESC"),
        ("Decisions", "decision", "2 DESC"),
        ("Authorities", "authority_name", "2 DESC"),
        ("Application types", "application_type", "2 DESC"),
    ]:
        rows = db.execute(
            f"SELECT {field},count(*) FROM {source} GROUP BY 1 HAVING {field} IS NOT NULL ORDER BY {ordering} LIMIT 6",
            values,
        ).fetchall()
        charts[heading] = (rows, max((count for _, count in rows), default=1))
    return {"stats": stats, "charts": charts, "median": median}


def create_app(db_path):
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"

    def render(template, path, **context):
        return HTMLResponse(
            templates.get_template(template + ".html").render(path=path, **context)
        )

    def browse(request: Request):
        path = request.url.path
        params = {k: v for k, v in request.query_params.items() if v}
        if path != "/changes":
            params.pop("event", None)
        view = "v_recent_changes" if path == "/changes" else "v_current_applications"
        where, values = query(params)
        source = view + where
        order = ORDER.get(params.get("sort"), "observed_at DESC")
        selection = f"FROM {source} ORDER BY {order},id DESC"
        if path == "/applications.csv":
            return StreamingResponse(
                export(uri, f"SELECT {FIELDS} {selection}", values),
                media_type="text/csv",
                headers={
                    "Content-Disposition": "attachment; filename=applications.csv"
                },
            )
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            choices = {
                key: [
                    r[0]
                    for r in db.execute(
                        f"SELECT DISTINCT {key} FROM {view} WHERE {key} IS NOT NULL ORDER BY 1"
                    )
                ]
                for key in OPTIONS
            }
            page = integer(params.pop("page", "1"))
            count = db.execute(f"SELECT count(*) FROM {source}", values).fetchone()[0]
            page = min(page, max(1, (count + SIZE - 1) // SIZE))
            limit = 5 if path == "/" else SIZE
            rows = db.execute(
                f"SELECT {FIELDS},changes_json,version {selection} LIMIT ? OFFSET ?",
                [*values, limit, (page - 1) * limit],
            ).fetchall()
            return render(
                "browse",
                path,
                params=params,
                qs=urlencode(params),
                choices=choices,
                rows=rows,
                page=page,
                limit=limit,
                count=count,
                **(summary(db, source, values) if path == "/" else {}),
            )

    def detail(request: Request):
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            history = db.execute(
                "SELECT * FROM v_application_history WHERE application_id=? ORDER BY version DESC",
                (request.path_params["application_id"],),
            ).fetchall()
        if not history:
            raise HTTPException(404, "Application not found")
        versions = {str(r["version"]): json.loads(r["payload_json"]) for r in history}
        old = request.query_params.get(
            "old", str(history[min(1, len(history) - 1)]["version"])
        )
        new = request.query_params.get("new", str(history[0]["version"]))
        if old not in versions or new not in versions:
            raise HTTPException(404, "Version not found")
        return render(
            "detail",
            "/applications",
            row=history[0],
            history=history,
            versions=versions,
            old=old,
            new=new,
            fields=sorted(versions[old].keys() | versions[new].keys()),
        )

    def coverage(request: Request):
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                "SELECT * FROM v_data_coverage ORDER BY authority_name"
            ).fetchall()
        return render("coverage", "/coverage", rows=rows)

    return Starlette(
        routes=[
            Route("/", browse),
            Route("/applications", browse),
            Route("/applications.csv", browse),
            Route("/applications/{application_id:int}", detail),
            Route("/changes", browse),
            Route("/coverage", coverage),
            Mount("/static", StaticFiles(directory=ROOT / "static")),
        ]
    )
