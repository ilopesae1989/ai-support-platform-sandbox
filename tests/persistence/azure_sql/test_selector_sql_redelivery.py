"""Concurrent delivery against a disposable SQL Server Express LocalDB instance."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event, local
from time import monotonic, sleep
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
    local = r"Server=(localdb)\MSSQLLocalDB;Trusted_Connection=yes;Encrypt=no;"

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


@pytest.fixture
def sql_selector(sql_database, case, monkeypatch):
    example = case[0]
    seed(sql_database, example)
    original = example.store()
    worker = local()

    def connect():
        return getattr(worker, "connect", sql_database)()

    def sql_store():
        return AzureSqlPassageReviewStore(connection_factory=connect, execution_affinity=original._scope,
                                          deployment=original._deployment, procedures=example.procedures)

    monkeypatch.setattr(example, "store", sql_store)
    return case, worker


def test_redelivery_while_selector_http_is_in_flight(sql_database, sql_selector):
    case, _ = sql_selector
    _, _, _, calls, respond, run, _ = case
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

class LostReservationAck:
    """Pause just before the first transaction commits; the caller observes a lost ACK."""
    def __init__(self, connection, committed, entered, release):
        self.connection = connection
        self.committed = committed
        self.entered = entered
        self.release = release

    def __getattr__(self, key):
        return getattr(self.connection, key)

    def commit(self):
        self.entered.set()
        if not self.release.wait(45):
            raise TimeoutError("Peer did not reach the contested SQL lock")
        if self.committed:
            self.connection.commit()
        raise ConnectionError("Injected reservation acknowledgement loss")


@pytest.mark.parametrize("committed", [False, True], ids=["before-commit", "after-commit"])
def test_two_fresh_workers_contend_for_one_reservation(sql_database, sql_selector, committed):
    case, worker = sql_selector
    _, _, _, calls, _, run, _ = case
    entered, peer_connected, release = Event(), Event(), Event()
    sessions = {}

    def contend(role):
        def connect_first():
            db = sql_database()
            with closing(db.cursor()) as cursor:
                sessions[role] = cursor.execute("SELECT @@SPID").fetchone()[0]
            worker.connect = sql_database
            if role == "owner":
                return LostReservationAck(db, committed, entered, release)
            peer_connected.set()
            return db
        worker.connect = connect_first
        return run()

    with ThreadPoolExecutor(max_workers=2) as pool:
        owner = pool.submit(contend, "owner")
        try:
            assert entered.wait(30), "Initial reservation did not reach COMMIT"
            peer = pool.submit(contend, "peer")
            assert peer_connected.wait(15)
            assert sessions["peer"] != sessions["owner"]
            with closing(sql_database(autocommit=True)) as db, closing(db.cursor()) as cur:
                deadline = monotonic() + 15
                while monotonic() < deadline:
                    blocked = cur.execute(
                        "SELECT wait_type FROM sys.dm_exec_requests WHERE session_id=? AND blocking_session_id=?",
                        (sessions["peer"], sessions["owner"]),
                    ).fetchone()
                    if blocked and blocked[0].startswith("LCK_M_"):
                        break
                    sleep(0.1)
                else:
                    pytest.fail("The SQL engine did not report the peer waiting for the owner")
        finally:
            release.set()
        with pytest.raises(ConnectionError, match="Injected reservation"):
            owner.result(timeout=30)
        result = peer.result(timeout=30)
    assert result.state == ("unconfirmed" if committed else "recorded")
    assert run() == result
    assert calls == ([] if committed else ["POST", "GET"])
    with closing(sql_database()) as db, closing(db.cursor()) as cur:
        assert cur.execute("SELECT COUNT(*) FROM dbo.e3_passage_review_events WHERE stage=1").fetchone()[0] == 1
        assert cur.execute("SELECT COUNT(*) FROM dbo.e3_passage_selector_receipts WHERE event='dispatch'").fetchone()[0] == 1
