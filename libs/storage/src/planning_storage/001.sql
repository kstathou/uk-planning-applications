BEGIN;
CREATE TABLE ops_authorities(id TEXT PRIMARY KEY, name TEXT NOT NULL, country TEXT NOT NULL);
CREATE TABLE ops_sources(id TEXT PRIMARY KEY, authority_id TEXT NOT NULL REFERENCES ops_authorities, config TEXT NOT NULL CHECK(json_valid(config)), last_success_at TEXT);
CREATE TABLE ops_runs(id INTEGER PRIMARY KEY,source_id TEXT REFERENCES ops_sources,started_at TEXT,finished_at TEXT,kind TEXT,error TEXT);
CREATE TABLE native_schemas(id INTEGER PRIMARY KEY,source_id TEXT REFERENCES ops_sources,version INTEGER,schema_json TEXT CHECK(json_valid(schema_json)),UNIQUE(source_id,version));
CREATE TABLE native_applications(id INTEGER PRIMARY KEY,source_id TEXT REFERENCES ops_sources,external_id TEXT,reference TEXT,first_seen TEXT,last_seen TEXT,listed INTEGER DEFAULT 1,UNIQUE(source_id,external_id));
CREATE TABLE ops_discoveries(run_id INTEGER REFERENCES ops_runs,application_id INTEGER REFERENCES native_applications,PRIMARY KEY(run_id,application_id));
CREATE TABLE ops_jobs(application_id INTEGER PRIMARY KEY REFERENCES native_applications,due TEXT NOT NULL,failures INTEGER DEFAULT 0);
CREATE INDEX due ON ops_jobs(due);
CREATE TABLE native_versions(id INTEGER PRIMARY KEY,application_id INTEGER REFERENCES native_applications,schema_id INTEGER REFERENCES native_schemas,run_id INTEGER REFERENCES ops_runs,version INTEGER,observed_at TEXT,content_hash TEXT,payload_json TEXT CHECK(json_valid(payload_json)),UNIQUE(application_id,version));
CREATE TABLE ops_checks(id INTEGER PRIMARY KEY,run_id INTEGER REFERENCES ops_runs,application_id INTEGER REFERENCES native_applications,checked_at TEXT,native_version_id INTEGER REFERENCES native_versions,error TEXT);
CREATE TABLE canonical_applications(id INTEGER PRIMARY KEY REFERENCES native_applications,authority_id TEXT REFERENCES ops_authorities);
CREATE TABLE canonical_versions(id INTEGER PRIMARY KEY,application_id INTEGER REFERENCES canonical_applications,native_version_id INTEGER REFERENCES native_versions,canonical_schema_version INTEGER,normaliser_version INTEGER,normalised_at TEXT,reference TEXT,proposal TEXT,address TEXT,postcode TEXT,ward TEXT,status TEXT,decision TEXT,application_type TEXT,validated_date TEXT,decision_date TEXT,consultation_end TEXT,source_url TEXT,online_count INTEGER,total_count INTEGER,count_scope TEXT,payload_json TEXT CHECK(json_valid(payload_json)),changes_json TEXT CHECK(json_valid(changes_json)),UNIQUE(native_version_id,canonical_schema_version,normaliser_version));
CREATE INDEX canonical_lookup ON canonical_versions(application_id,canonical_schema_version,normaliser_version);
CREATE TABLE canonical_current(application_id INTEGER PRIMARY KEY REFERENCES canonical_applications,version_id INTEGER REFERENCES canonical_versions);
CREATE TABLE canonical_dates(version_id INTEGER REFERENCES canonical_versions,name TEXT,value TEXT,PRIMARY KEY(version_id,name));
CREATE TABLE canonical_consultations(version_id INTEGER REFERENCES canonical_versions,organisation TEXT,consultation_date TEXT,response_date TEXT,response_text TEXT);
CREATE TABLE canonical_comments(version_id INTEGER REFERENCES canonical_versions,entry TEXT CHECK(json_valid(entry)));
CREATE TABLE canonical_related_cases(version_id INTEGER REFERENCES canonical_versions,entry TEXT CHECK(json_valid(entry)));
CREATE VIEW v_application_history AS
 SELECT v.*,a.authority_id,s.name AS authority_name,n.observed_at,n.version
 FROM canonical_versions v JOIN canonical_applications a ON a.id=v.application_id
 JOIN ops_authorities s ON s.id=a.authority_id JOIN native_versions n ON n.id=v.native_version_id
 JOIN canonical_current p ON p.application_id=a.id JOIN canonical_versions c ON c.id=p.version_id
 WHERE v.canonical_schema_version=c.canonical_schema_version AND v.normaliser_version=c.normaliser_version;
CREATE VIEW v_current_applications AS SELECT h.* FROM v_application_history h JOIN canonical_current p ON h.id=p.version_id;
CREATE VIEW v_recent_changes AS SELECT * FROM v_application_history WHERE version>1 AND changes_json!='{}';
CREATE VIEW v_data_coverage AS SELECT s.authority_id,a.name as authority_name,s.last_success_at,json_extract(s.config,'$.capabilities') as capabilities_json FROM ops_sources s JOIN ops_authorities a ON a.id=s.authority_id;
CREATE VIEW v_open_consultations AS SELECT * FROM v_current_applications WHERE json_extract(payload_json,'$.comments.consultation_open')=1;
CREATE VIEW v_recent_decisions AS SELECT * FROM v_current_applications WHERE decision_date>=date('now','-30 days');
CREATE VIEW v_authority_statistics AS SELECT authority_id,status,count(*) AS n FROM v_current_applications GROUP BY authority_id,status;
CREATE VIEW v_comment_activity AS SELECT * FROM v_recent_changes WHERE json_type(changes_json,'$.comments') IS NOT NULL;
CREATE VIRTUAL TABLE canonical_search USING fts5(reference,address,proposal,postcode,tokenize='trigram');
CREATE TRIGGER index_application AFTER INSERT ON canonical_versions BEGIN
    INSERT INTO canonical_search(rowid,reference,address,proposal,postcode)
    VALUES(new.id,new.reference,new.address,new.proposal,new.postcode);
END;
CREATE INDEX by_source ON ops_runs(source_id,kind,finished_at);
CREATE INDEX by_status ON canonical_versions(status);
CREATE INDEX by_date ON canonical_versions(validated_date);
CREATE VIEW canonical_comment_summaries AS SELECT id AS version_id,json_extract(payload_json,'$.comments') AS summary FROM canonical_versions;
CREATE VIEW canonical_parties AS SELECT id AS version_id,json_extract(payload_json,'$.applicant') AS applicant,json_extract(payload_json,'$.agent') AS agent,json_extract(payload_json,'$.agent_company') AS agent_company FROM canonical_versions;
PRAGMA user_version=1;
COMMIT;
