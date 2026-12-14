"""Use an isolated local SQL Server Developer instance (LAB_SQL_PORT and LAB_SQL_PASSWORD).
Each test creates one uniquely named temporary database and removes only that database.
Run with pytest -m local_container tests/persistence/azure_sql/test_uncited_proposal_sql_server.py
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import mssql_python
import pytest

from src.alert_worker import first_start_checkpoint_types
from src.ingestion.azure_monitor import AzureMonitorAlertSourceAdapter
from src.persistence.azure_sql.checkpoint_storage import AzureSqlCheckpointStorage
from src.persistence.azure_sql.execution_store import AzureSqlExecutionStore
from src.persistence.azure_sql.first_start_store import AzureSqlFirstStartStore
from src.persistence.azure_sql.pending_approval_store import AzureSqlPendingApprovalStore
from src.runtime.incident_continuation_codec import ContinuationPayloadCodec
from src.runtime.incident_first_start import run_first_triage
from src.runtime.procedure.authorized_approval import AuthorizedApprovalInvocation
from tests.functions.test_azure_monitor_http_ingress import _payload
from tests.runtime.test_incident_execution_queue import affinity
from tests.runtime.test_uncited_proposal import check_record, original_text, passage_review, workflow

pytestmark = pytest.mark.local_container
DDL = Path(__file__).resolve().parents[3] / "platform" / "azure-sql"


@pytest.fixture
def sql_alert():
    return AzureMonitorAlertSourceAdapter().normalize(_payload())


@pytest.fixture
def sql_case(sql_alert):
    password = os.environ.get("LAB_SQL_PASSWORD")
    port = os.environ.get("LAB_SQL_PORT")
    if not password or not port:
        pytest.skip("Set LAB_SQL_PORT and LAB_SQL_PASSWORD for an isolated local SQL Server Developer.")
    port = int(port)
    assert 1 <= port <= 65535
    dbname = "e3_test_" + uuid4().hex
    # Fixed loopback endpoint. Database names never come from the environment.
    escaped = password.replace("}", "}}")
    connection = f"Server=127.0.0.1,{port};UID=sa;PWD={{{escaped}}};Encrypt=yes;TrustServerCertificate=yes;"
    def connect(database=dbname, *, autocommit=False):
        return mssql_python.connect(connection + f"Database={database};", autocommit=autocommit)

    with closing(connect("master", autocommit=True)) as admin, closing(admin.cursor()) as cursor:
        edition = cursor.execute("SELECT CAST(SERVERPROPERTY('Edition') AS nvarchar(128))").fetchone()[0]
        assert "Developer" in edition
        cursor.execute(f"CREATE DATABASE [{dbname}]")
        try:
            scope = affinity()
            eid = "wf-" + str(uuid4())
            alert = sql_alert
            identity = json.dumps(dict(installation=scope.installation_id, source_instance="monitor-local",
                                  source=alert.source, occurrence=alert.alert_id.lower(), transition="Fired"))
            with closing(connect(autocommit=True)) as db, closing(db.cursor()) as setup:
                for filename in ("migrations/001_persistence.sql", "migrations/002_workflow_checkpoints.sql",
                                 "candidates/e3_execution_affinity_v1.sql", "candidates/e3_admission_drain_v1.sql",
                                 "candidates/e3_first_workflow_start_v1.sql"):
                    setup.execute((DDL / filename).read_text(encoding="utf-8-sig"))
                # The ingress adapter is external to this test. Seed a pending inbox event.
                setup.execute("""CREATE TABLE dbo.alert_inbox_v1 (
                    execution_id nvarchar(128) COLLATE Latin1_General_100_BIN2 PRIMARY KEY,
                    installation_id nvarchar(128), normalized_json nvarchar(max), identity_json nvarchar(max),
                    event_key binary(32), admitted_at_utc datetime2(7) NULL)""")
                setup.execute("""INSERT dbo.alert_inbox_v1
                    (execution_id,installation_id,normalized_json,identity_json,event_key)
                    VALUES (%(eid)s,%(installation)s,%(alert)s,%(identity)s,%(digest)s)""",
                    dict(eid=eid, installation=scope.installation_id, alert=alert.model_dump_json(),
                         identity=identity, digest=sha256(identity.encode("utf-16le")).digest()))
            ledger = AzureSqlExecutionStore(connection_factory=connect, execution_affinity=scope,
                    payload_codec=ContinuationPayloadCodec(invocation_type=AuthorizedApprovalInvocation),
                    approval_store=AzureSqlPendingApprovalStore(connection_factory=connect))
            worker = AzureSqlFirstStartStore(connection_factory=connect, execution_affinity=scope)
            assert worker.admit_inbox_alert(eid, configured_conversation_id="test-chat") == "queued"
            yield SimpleNamespace(scope=scope, alert=alert, eid=eid, factory=connect, worker=worker, ledger=ledger)
        finally:
            cursor.execute(f"ALTER DATABASE [{dbname}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE")
            cursor.execute(f"DROP DATABASE [{dbname}]")


class InterruptedCommit:
    """Fail after the UPDATE has returned its receipt, on either side of the real COMMIT."""
    def __init__(self, connection, committed):
        self.connection = connection
        self.committed = committed

    def __getattr__(self, name):
        return getattr(self.connection, name)

    def commit(self):
        if self.committed:
            self.connection.commit()
        raise ConnectionError("Injected loss of commit acknowledgement")


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [False, True], ids=["before-commit", "after-commit"])
async def test_manual_outcome_is_atomic_and_owned(sql_case, original_text, passage_review, monkeypatch, committed):
    case = sql_case
    factory, agents = workflow(case, original_text, passage_review[1]["policy"])
    checkpoints = AzureSqlCheckpointStorage(connection_factory=case.factory, allowed_checkpoint_types=sorted(first_start_checkpoint_types()))
    run = partial(run_first_triage, execution_id=case.eid, workflow_factory=factory, checkpoint_storage=checkpoints)
    captured = []
    interrupted = AzureSqlFirstStartStore(connection_factory=lambda: InterruptedCommit(case.factory(), committed),
                                          execution_affinity=case.scope)
    def finish(eid, owner, outcome):
        captured.append((eid, owner, outcome))
        interrupted.finish(eid, owner, outcome)

    monkeypatch.setattr(case.worker, "finish", finish)
    with pytest.raises(ConnectionError, match="Injected loss"):
        await run(store=case.worker)
    (eid, owner, outcome), = captured
    check_record(case, outcome, original_text)
    fresh = AzureSqlFirstStartStore(connection_factory=case.factory, execution_affinity=case.scope)
    def read_row():
        with closing(case.factory()) as db, closing(db.cursor()) as cursor:
            rows = cursor.execute("""SELECT CONVERT(varchar(36),owner_token), outcome_at_utc, outcome_json
                FROM dbo.incident_workflow_starts WHERE execution_id=%(eid)s""", {"eid": eid}).fetchall()
            row, = rows
            return str(row[0]).lower(), row[1], json.loads(row[2]) if row[2] is not None else None
    token, timestamp, stored = read_row()
    assert token == owner
    assert (timestamp is not None) == committed and stored == (outcome if committed else None)
    replay = await run(store=fresh)
    assert replay.state == ("recorded" if committed else "unconfirmed")
    assert replay.outcome == stored
    with pytest.raises(ValueError, match="Different execution owner"):
        fresh.finish(eid, str(uuid4()), outcome)
    # A worker with custody of the original token and decision may retry the same write.
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _: fresh.finish(eid, owner, outcome), range(2)))
    wrong_target = deepcopy(outcome)
    wrong_target["request"]["triage"]["affected_resource"] = "another-admission"
    with pytest.raises(ValueError, match="target differs"):
        fresh.finish(eid, owner, wrong_target)
    confirmed_row = read_row()
    if committed:
        assert confirmed_row[1] == timestamp
    assert confirmed_row[2] == outcome
    altered = deepcopy(outcome)
    audit = altered["request"]["uncited_proposal"]
    audit["original_text"] += " "
    audit["message_sha256"] = sha256(audit["original_text"].encode()).hexdigest()
    with pytest.raises(ValueError, match="different outcome"):
        fresh.finish(eid, owner, altered)
    assert (await run(store=fresh)).outcome == outcome
    assert read_row() == confirmed_row
    with closing(case.factory()) as db, closing(db.cursor()) as cur:
        ids = cur.execute("SELECT checkpoint_id FROM dbo.workflow_checkpoints").fetchall()
    assert ids
    for (checkpoint_id,) in ids:
        assert await checkpoints.load(checkpoint_id) is not None
    for agent in (agents.run_classification, agents.run_knowledge_with_response, agents.run_alert_triage_with_response):
        agent.assert_awaited_once()
