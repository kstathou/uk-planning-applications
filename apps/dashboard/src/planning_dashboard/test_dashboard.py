import sqlite3
from contextlib import closing

from starlette.testclient import TestClient

from planning_dashboard.main import create_app


def test_canonical_explorer(tmp_path):
    path = tmp_path / "example.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
        CREATE VIRTUAL TABLE canonical_search USING fts5(reference,address,proposal,postcode,tokenize='trigram');
        CREATE VIEW v_application_history AS
        SELECT 1 AS id, 7 AS application_id,'Example' AS authority_name,'PA123' AS reference,
          'London' AS address,'N4' AS postcode, 'East' AS ward, '<b>Test</b>' AS proposal,
          'full' AS application_type,'validated' AS status,null AS decision,
          '2026-10-03' AS validated_date,null AS decision_date,null AS consultation_end,
          0 AS online_count,null AS total_count,'online_only' AS count_scope,
          'javascript:alert(1)' AS source_url,'2026-12-01' AS observed_at,1 AS version,
          '{}' AS changes_json, '{"online":0}' AS payload_json,'a' AS authority_id
        UNION ALL SELECT 2,7,'Example','PA123','London','N4','East','=SUM(1,2)','full',
          'validated',null,'2026-10-03',null,null,3,null,'online_only','javascript:alert(1)',
          '2026-12-02',2,'{"online":[0,3]}','{"online":3}','a';
        CREATE VIEW v_current_applications AS SELECT * FROM v_application_history WHERE id=2;
        CREATE VIEW v_recent_changes AS SELECT * FROM v_current_applications;
        CREATE VIEW v_data_coverage AS SELECT 'Example' AS authority_name,
          '{"comments":false}' AS capabilities_json,NULL AS last_success_at;
        """)
    with TestClient(create_app(path)) as client:
        assert "PA123" in client.get("/").text
        assert "PA123" in client.get("/applications?q=n4&min_comments=3").text
        assert "PA123" not in client.get("/applications?min_comments=4").text
        assert "PA123" not in client.get("/applications?q=' OR 1=1").text
        assert "PA123" in client.get("/changes?event=online").text
        assert "PA123" not in client.get("/changes?event=other").text
        assert "Example" in client.get("/coverage").text
        assert "'=SUM" in client.get("/applications.csv").text
        detail = client.get("/applications/7?old=1&new=2").text
        assert "Version 1" in detail and "Version 2" in detail
        assert 'href="javascript:' not in detail
        assert client.get("/applications/7?old=3").status_code == 404
        assert client.get("/applications/8").status_code == 404
        assert client.get("/applications?page=bad").status_code == 400
