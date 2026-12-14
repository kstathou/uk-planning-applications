import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from planning_schemas import SCHEMA_VERSION


def now(**delta):
    return (datetime.now(UTC) + timedelta(**delta)).isoformat()


def dump(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def connect(path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA journal_mode=WAL")
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if (
        version == 0
        and db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone()
    ):
        raise ValueError(
            "Choose a fresh database. Legacy pilot files cannot be upgraded in place."
        )
    if version == 0:
        db.executescript(Path(__file__).with_name("001.sql").read_text())
    elif version != 1:
        raise ValueError("Unsupported planning database")
    return db


def register(db, adapter):
    s = adapter.source
    schema = dump(adapter.model.model_json_schema())
    with db:
        db.execute(
            "INSERT INTO ops_authorities VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,country=excluded.country",
            (s.authority_id, s.name, s.country),
        )
        db.execute(
            "INSERT INTO ops_sources(id,authority_id,config) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET config=excluded.config",
            (s.id, s.authority_id, s.model_dump_json()),
        )
        db.execute(
            "INSERT OR IGNORE INTO native_schemas(source_id,version,schema_json) VALUES(?,?,?)",
            (s.id, s.native_version, schema),
        )
        row = db.execute(
            "SELECT * FROM native_schemas WHERE source_id=? AND version=?",
            (s.id, s.native_version),
        ).fetchone()
        if row["schema_json"] != schema:
            raise ValueError("Bump native_version before changing source schema")
        return row["id"]


def discover(db, source, run, items):
    if not items:
        raise ValueError("Refusing empty discovery")
    stamp = now()
    with db:
        for key, ref in items.items():
            app = db.execute(
                "INSERT INTO native_applications(source_id,external_id,reference,first_seen,last_seen) VALUES(?,?,?,?,?) ON CONFLICT(source_id,external_id) DO UPDATE SET last_seen=excluded.last_seen,reference=excluded.reference,listed=1 RETURNING id",
                (source, key, ref, stamp, stamp),
            ).fetchone()[0]
            db.execute("INSERT INTO ops_discoveries VALUES(?,?)", (run, app))
            db.execute(
                "INSERT OR IGNORE INTO ops_jobs(application_id,due) VALUES(?,?)",
                (app, stamp),
            )
        missing = db.execute(
            "UPDATE native_applications SET listed=0 WHERE source_id=? AND listed=1 AND id NOT IN (SELECT application_id FROM ops_discoveries WHERE run_id=?) RETURNING id",
            (source, run),
        ).fetchall()
        db.executemany(
            "UPDATE ops_jobs SET due=? WHERE application_id=?",
            [(stamp, r[0]) for r in missing],
        )


def record(db, app, schema, run, item):
    payload = dump(item.model_dump(mode="json", by_alias=True))
    digest = hashlib.sha256(payload.encode()).hexdigest()
    with db:
        last = db.execute(
            "SELECT * FROM native_versions WHERE application_id=? ORDER BY version DESC LIMIT 1",
            (app,),
        ).fetchone()
        if last and last["content_hash"] == digest and last["schema_id"] == schema:
            return last["id"]
        return db.execute(
            "INSERT INTO native_versions(application_id,schema_id,run_id,version,observed_at,content_hash,payload_json) VALUES(?,?,?,?,?,?,?)",
            (
                app,
                schema,
                run,
                last["version"] + 1 if last else 1,
                now(),
                digest,
                payload,
            ),
        ).lastrowid


def publish(db, adapter, app):
    s = adapter.source
    versions = (SCHEMA_VERSION, s.normaliser_version)
    with db:
        latest = db.execute(
            "SELECT v.id,v.payload_json,n.version FROM canonical_versions v JOIN native_versions n ON n.id=v.native_version_id WHERE v.application_id=? AND canonical_schema_version=? AND normaliser_version=? ORDER BY n.version DESC LIMIT 1",
            (app, *versions),
        ).fetchone()
        prev = json.loads(latest["payload_json"]) if latest else {}
        rows = db.execute(
            "SELECT n.*,a.external_id,k.version AS schema_version FROM native_versions n JOIN native_applications a ON a.id=n.application_id JOIN native_schemas k ON n.schema_id=k.id WHERE n.application_id=? AND a.source_id=? AND n.version>? ORDER BY n.version",
            (app, s.id, latest["version"] if latest else 0),
        )
        for row in rows:
            model = getattr(adapter, "legacy_models", {}).get(
                row["schema_version"], adapter.model
            )
            value = adapter.normalise(model.model_validate_json(row["payload_json"]))
            if (
                value.external_id != row["external_id"]
                or value.authority_id != s.authority_id
            ):
                raise ValueError("Identity mismatch")
            data = value.model_dump(mode="json")
            changes = {
                k: [prev.get(k), v]
                for k, v in data.items()
                if prev and prev.get(k) != v
            }
            db.execute(
                "INSERT OR IGNORE INTO canonical_applications VALUES(?,?)",
                (app, s.authority_id),
            )
            dates = data["dates"]
            vid = db.execute(
                """INSERT INTO canonical_versions(application_id,native_version_id,canonical_schema_version,normaliser_version,normalised_at,reference,proposal,address,postcode,ward,status,decision,application_type,validated_date,decision_date,consultation_end,source_url,online_count,total_count,count_scope,payload_json,changes_json) VALUES("""
                + ",".join("?" * 22)
                + ")",
                (
                    app,
                    row["id"],
                    *versions,
                    now(),
                    value.reference,
                    value.proposal,
                    value.address,
                    value.postcode,
                    value.ward,
                    value.status,
                    value.decision,
                    value.application_type,
                    dates.get("validated_date"),
                    dates.get("decision_date"),
                    dates.get("consultation_end_date"),
                    str(value.source_url),
                    value.comments.online_count,
                    value.comments.total_count,
                    value.comments.count_scope,
                    dump(data),
                    dump(changes),
                ),
            ).lastrowid
            db.executemany(
                "INSERT INTO canonical_dates VALUES(?,?,?)",
                [(vid, k, v) for k, v in dates.items()],
            )
            db.executemany(
                "INSERT INTO canonical_consultations VALUES(?,?,?,?,?)",
                [
                    (
                        vid,
                        c.organisation,
                        str(c.consultation_date) if c.consultation_date else None,
                        str(c.response_date) if c.response_date else None,
                        c.response_text,
                    )
                    for c in value.consultations or []
                ],
            )
            for table, entries in [
                ("canonical_comments", value.comments.entries),
                ("canonical_related_cases", value.related_cases),
            ]:
                db.executemany(
                    f"INSERT INTO {table} VALUES(?,?)",
                    [(vid, dump(e)) for e in entries or []],
                )
            latest = {"id": vid}
            prev = data
        if latest:
            db.execute(
                "INSERT INTO canonical_current VALUES(?,?) ON CONFLICT(application_id) DO UPDATE SET version_id=excluded.version_id",
                (app, latest["id"]),
            )
        return prev.get("status")
