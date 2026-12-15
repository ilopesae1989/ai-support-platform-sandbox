"""Concurrent delivery against a disposable SQL Server Express LocalDB instance."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event
from uuid import uuid4
import os

import mssql_python
import pytest

from src.persistence.azure_sql.passage_review_store import AzureSqlPassageReviewStore
from tests.runtime.test_passage_review_store import sample
from tests.runtime.test_passage_selector_receipts import case
from tests.runtime.test_triage_evidence import passage_review

pytestmark = pytest.mark.local_container
DDL = Path(__file__).resolve().parents[3] / "platform" / "azure-sql" / "candidates"


@pytest.fixture
def sql_database():
    if os.environ.get("E3_SELECTOR_LOCALDB") != "1":
        pytest.skip("Set E3_SELECTOR_LOCALDB=1 on Windows with SQL Server Express LocalDB")
    name = "e3_selector_" + uuid4().hex
    local = r"Server=(localdb)\MSSQLLocalDB;Trusted_Connection=yes;Encrypt=no;Connection Timeout=30;"

    def connect(database=name, autocommit=False):
        return mssql_python.connect(local + "Database=" + database, autocommit=autocommit)

    with closing(connect("master", True)) as admin, closing(admin.cursor()) as cursor:
        assert cursor.execute("SELECT CONVERT(int, SERVERPROPERTY('IsLocalDB'))").fetchone()[0] == 1
        cursor.execute(f"CREATE DATABASE [{name}]")
        try:
            yield connect
        finally:
            cursor.execute(f"ALTER DATABASE [{name}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE")
            cursor.execute(f"DROP DATABASE [{name}]")
            assert cursor.execute("SELECT DB_ID(?)", (name,)).fetchone()[0] is None


def seed(connect, source):
    # The upstream triage and admission are synthetic. Run the three product journal DDLs unchanged.
    key = "nvarchar(128) COLLATE Latin1_General_100_BIN2 PRIMARY KEY"
    columns = {
        "incident_executions": f"execution_id {key}, input_sha256 char(64), affinity_sha256 char(64), affinity_json nvarchar(max)",
        "incident_workflow_starts": f"execution_id {key}, conversation_id nvarchar(128), owner_token uniqueidentifier, outcome_json nvarchar(max)",
        "alert_inbox_v1": f"execution_id {key}, installation_id varchar(128), admitted_at_utc nvarchar(32), normalized_json nvarchar(max)",
    }
    with closing(connect(autocommit=True)) as db, closing(db.cursor()) as cur:
        for table, definition in columns.items():
            cur.execute(f"CREATE TABLE dbo.{table} ({definition})")
            for row in source.query(f"SELECT * FROM {table}"):
                marks = ",".join("?" for _ in row)
                cur.execute(f"INSERT INTO dbo.{table} VALUES ({marks})", tuple(row))
        for filename in ("e3_foundry_request_events_v1.sql", "e3_passage_review_v1.sql", "e3_passage_selector_receipts_v1.sql"):
            cur.execute((DDL / filename).read_text(encoding="utf-8-sig"))
        fields = "execution_id,attempt_id,agent_role,phase,agent_name,agent_version,client_request_id,response_id,response_status,consumer_state"
        for row in source.query(f"SELECT {fields} FROM e3_foundry_request_events"):
            cur.execute(f"INSERT INTO dbo.e3_foundry_request_events ({fields}) VALUES (?,?,?,?,?,?,?,?,?,?)", tuple(row))


def test_redelivery_while_selector_http_is_in_flight(sql_database, case, monkeypatch):
    example, _, _, calls, respond, run, _ = case
    seed(sql_database, example)
    original = example.store()

    def sql_store():
        return AzureSqlPassageReviewStore(connection_factory=sql_database, execution_affinity=original._scope,
                                          deployment=original._deployment, procedures=example.procedures)

    monkeypatch.setattr(example, "store", sql_store)
    sending = Event()
    resume = Event()

    def wait_on_post(request):
        if request.method == "POST":
            sending.set()
            assert resume.wait(40), "Peer delivery did not finish in time"
        return respond(request)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(run, wait_on_post)
        try:
            assert sending.wait(30), "Initial delivery did not reach the simulated transport"
            peer = pool.submit(run).result(timeout=30)
            assert peer.state == "unconfirmed"
            with closing(sql_database()) as db, closing(db.cursor()) as cur:
                assert [r[0] for r in cur.execute("SELECT event FROM dbo.e3_passage_selector_receipts").fetchall()] == ["dispatch"]
        finally:
            resume.set()
        result = first.result(timeout=30)
    assert result.state == "recorded" and run() == result and result.card["review_only"] is True
    assert calls == ["POST", "GET"]
    with closing(sql_database()) as db, closing(db.cursor()) as cur:
        stages = cur.execute("SELECT stage FROM dbo.e3_passage_review_events ORDER BY stage").fetchall()
        receipts = cur.execute("SELECT event FROM dbo.e3_passage_selector_receipts ORDER BY event").fetchall()
        assert [r[0] for r in stages] == [1, 2, 3]
        assert [r[0] for r in receipts] == ["body", "dispatch", "headers"]
