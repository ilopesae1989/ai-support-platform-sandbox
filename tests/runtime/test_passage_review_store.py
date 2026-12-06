"""Disk-backed offline tests. BEGIN IMMEDIATE serializes writers in place of SQL Server locks."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from src import alert_worker
from src.config.procedure_configuration import HASH_KEY, PATH_KEY
from src.persistence.azure_sql.passage_review_store import AzureSqlPassageReviewStore
from src.runtime.incident_first_start import triage_outcome
from src.workflows.incident_resolution.workflow_input import incident_input_fingerprint
from tests.runtime.test_alert_worker import configuration
from tests.runtime.test_triage_evidence import passage_review


DDL = Path(__file__).resolve().parents[2] / "platform/azure-sql/candidates"


def sqlite_schema(name):
    ddl = (DDL / name).read_text(encoding="utf-8")
    sql = ddl[ddl.index("CREATE TABLE"):ddl.index("COMMIT TRANSACTION")]
    sql = sql.replace("dbo.", "").replace(" COLLATE Latin1_General_100_BIN2", "")
    sql = sql.replace(" CLUSTERED ", " ").replace("nvarchar(max)", "text")
    sql = sql.replace("SYSUTCDATETIME()", "CURRENT_TIMESTAMP")
    return sql.replace("LEN(", "length(").replace("ISJSON(", "json_valid(")


class Cursor(sqlite3.Cursor):
    def execute(self, sql, parameters):
        sql = sql.replace("dbo.", "").replace(" WITH (UPDLOCK,HOLDLOCK)", "").replace(" WITH (HOLDLOCK)", "")
        sql = sql.replace("CONVERT(varchar(36),s.owner_token)", "s.owner_token")
        return super().execute(re.sub(r"%\((\w+)\)s", r":\1", sql), parameters)


class Connection:
    autocommit = False

    def __init__(self, path, lose_ack=False):
        self.db = sqlite3.connect(path, timeout=10)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("BEGIN IMMEDIATE")
        self.lose_ack = lose_ack

    def cursor(self):
        return self.db.cursor(factory=Cursor)

    def commit(self):
        self.db.commit()
        if self.lose_ack:
            raise OSError("Lost commit ACK")

    def rollback(self):
        self.db.rollback()

    def close(self):
        self.db.close()


@pytest.fixture
def sample(passage_review, tmp_path):
    record, args, *_ = passage_review
    scope = args["affinity"]
    response = args["response"]
    native = response.raw_representation.raw_representation
    native.agent_reference = dict(type="agent_reference", name="triage", version="17")
    native.model_dump = lambda **kwargs: dict(id=native.id, agent_reference=native.agent_reference)
    for row in native.output:
        row.agent_reference = native.agent_reference
        row.response_id = response.response_id
    deployment = SimpleNamespace(fingerprint=scope.foundry_sha256,
                                 catalog={"alert_triage": SimpleNamespace(name="triage", version="17")})
    procedures = SimpleNamespace(fingerprint=scope.procedures_sha256, triage_evidence_policy=lambda: args["policy"])
    path = tmp_path / "review.db"
    outcome = json.dumps(triage_outcome(record, args["admitted"].alert.alert_id))
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE incident_executions(execution_id TEXT PRIMARY KEY, input_sha256, affinity_sha256, affinity_json);
            CREATE TABLE incident_workflow_starts(execution_id TEXT PRIMARY KEY, conversation_id, owner_token, outcome_json);
            CREATE TABLE alert_inbox_v1(execution_id TEXT PRIMARY KEY, installation_id, admitted_at_utc, normalized_json);
        """)
        db.executescript(sqlite_schema("e3_foundry_request_events_v1.sql"))
        db.executescript(sqlite_schema("e3_passage_review_v1.sql"))
        for eid in ("wf-1", "wf-2"):
            admitted = replace(args["admitted"], execution_id=eid)
            db.execute("INSERT INTO incident_executions VALUES (?,?,?,?)",
                       (eid, incident_input_fingerprint(admitted), scope.fingerprint, json.dumps(scope.to_document())))
            db.execute("INSERT INTO incident_workflow_starts VALUES (?,?,?,?)",
                       (eid, admitted.conversation_id, str(uuid4()), outcome))
            db.execute("INSERT INTO alert_inbox_v1 VALUES (?,?,?,?)",
                       (eid, scope.installation_id, "now", admitted.alert.model_dump_json()))
            attempt, client = str(uuid4()), str(uuid4())
            for phase, rid, status, consumer in (
                ("respuesta", response.response_id, "completed", None),
                ("salida_agente", None, None, "validado_por_consumidor"),
            ):
                db.execute("""
                    INSERT INTO e3_foundry_request_events
                      (execution_id, attempt_id, agent_role, phase, agent_name, agent_version,
                       client_request_id, response_id, response_status, consumer_state)
                    VALUES (?, ?, 'alert_triage', ?, 'triage', '17', ?, ?, ?, ?)
                """, (eid, attempt, phase, client, rid, status, consumer))

    def store(lose_ack=False):
        return AzureSqlPassageReviewStore(
            connection_factory=lambda: Connection(path, lose_ack),
            execution_affinity=scope, deployment=deployment, procedures=procedures,
        )

    def query(sql):
        with closing(sqlite3.connect(path)) as db, db:
            return db.execute(sql).fetchall()

    return SimpleNamespace(store=store, query=query, params=("wf-1", response), outcome=outcome, procedures=procedures)


def selection(state):
    label, = state.plan.choices()
    return dict(request_id=state.plan.request_id, response_id="selection-1"), json.dumps({"pasaje": label})


def test_worker_exposes_reviews_only_with_a_catalog_without_io(passage_review, tmp_path, monkeypatch):
    env = configuration(tmp_path)
    connect = Mock(side_effect=AssertionError("unexpected connection"))
    monkeypatch.setattr(alert_worker, "build_mssql_python_connection_factory", lambda _: connect)
    assert alert_worker.build_alert_worker(env).passage_reviews is None

    policy = passage_review[1]["policy"].model_dump()
    policy["knowledge"].update(agent="agent-a-knowledge", version="3")
    policy["knowledge"]["documents"][0]["catalog_step"] = None
    manifest = Path(env[PATH_KEY])
    content = json.loads(manifest.read_bytes())
    evidence = manifest.parent / "evidence.json"
    evidence.write_bytes(json.dumps(policy).encode())
    content["schema_version"] = "1.1"
    content["files"]["evidence"] = {"name": evidence.name, "sha256": sha256(evidence.read_bytes()).hexdigest()}
    manifest.write_bytes(json.dumps(content).encode())
    env[HASH_KEY] = sha256(manifest.read_bytes()).hexdigest()
    assert isinstance(alert_worker.build_alert_worker(env).passage_reviews, AzureSqlPassageReviewStore)
    connect.assert_not_called()


def test_race_grants_one_reservation(sample):
    assert sample.store().read(*sample.params).state == "available"
    with ThreadPoolExecutor(2) as pool:
        states = list(pool.map(lambda _: sample.store().reserve(*sample.params).state, range(2)))
    assert sorted(states) == ["reserved", "unconfirmed"]
    assert sample.store().reserve(*sample.params).state == "unconfirmed"
    assert sample.query("SELECT count(*) FROM e3_passage_review_events") == [(1,)]


@pytest.mark.parametrize("abstain", [True, False])
def test_card_and_redelivery(sample, abstain):
    binding, selector = selection(sample.store().reserve(*sample.params))
    if abstain:
        selector = '{"pasaje":"ninguno"}'
    assert sample.store().bind_response(*sample.params, **binding).state == "received"
    assert sample.store().reserve(*sample.params).state == "received"

    def finish(_):
        return sample.store().finish(*sample.params, **binding, selection_json=selector)

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(finish, range(2))
    assert first == second == sample.store().read(*sample.params)
    assert first == sample.store().bind_response(*sample.params, **binding)
    assert first.card["review_only"] is True and (first.card["match"] is None) == abstain
    assert sample.query("SELECT count(*) FROM e3_passage_review_events") == [(3,)]
    assert sample.query("SELECT outcome_json FROM incident_workflow_starts WHERE execution_id='wf-1'") == [(sample.outcome,)]
    with pytest.raises(ValueError):
        sample.store().finish(*sample.params, **binding, selection_json=selector + " ")
    with pytest.raises(ValueError):
        sample.store().bind_response(*sample.params, **dict(binding, response_id="other"))


def test_lost_commit_ack_at_each_stage(sample):
    with pytest.raises(OSError):
        sample.store(True).reserve(*sample.params)
    recovered = sample.store().reserve(*sample.params)
    assert recovered.state == "unconfirmed"
    binding, selector = selection(recovered)
    with pytest.raises(OSError):
        sample.store(True).bind_response(*sample.params, **binding)
    assert sample.store().read(*sample.params).state == "received"
    with pytest.raises(OSError):
        sample.store(True).finish(*sample.params, **binding, selection_json=selector)
    assert sample.store().read(*sample.params).state == "recorded"


def test_bad_receipts_and_malformed_selection(sample):
    binding, selector = selection(sample.store().reserve(*sample.params))
    for wrong in (dict(binding, request_id="other"), dict(binding, response_id=sample.params[1].response_id)):
        with pytest.raises(ValueError):
            sample.store().bind_response(*sample.params, **wrong)
    with pytest.raises(ValueError):
        sample.store().finish(*sample.params, **binding, selection_json=selector)
    sample.store().bind_response(*sample.params, **binding)
    for bad in ("{}", "not json", '{"pasaje":"B"}', '{"pasaje":"ninguno","pasaje":"ninguno"}'):
        with pytest.raises(ValueError):
            sample.store().finish(*sample.params, **binding, selection_json=bad)
    assert sample.store().read(*sample.params).state == "received"


def test_no_cross_execution_selection_id(sample):
    binding, _ = selection(sample.store().reserve(*sample.params))
    sample.store().bind_response(*sample.params, **binding)
    args = ("wf-2", sample.params[1])
    other = sample.store().reserve(*args)
    with pytest.raises(sqlite3.IntegrityError):
        sample.store().bind_response(*args, **dict(binding, request_id=other.plan.request_id))
    assert sample.store().read(*args).state == "unconfirmed"


@pytest.mark.parametrize("alteration", [
    "UPDATE alert_inbox_v1 SET installation_id='other'",
    "UPDATE incident_executions SET affinity_sha256='wrong'",
    "UPDATE incident_executions SET input_sha256='wrong'",
    "UPDATE incident_workflow_starts SET outcome_json=NULL",
    "UPDATE e3_foundry_request_events SET response_id='old' WHERE phase='respuesta'",
    "UPDATE e3_foundry_request_events SET response_id='other' WHERE phase='salida_agente'",
    "UPDATE e3_foundry_request_events SET agent_version='18'",
    "UPDATE e3_foundry_request_events SET response_status='incomplete'",
    "UPDATE e3_foundry_request_events SET consumer_state='error'",
    "UPDATE e3_foundry_request_events SET service_code='error' WHERE phase='salida_agente'",
    "UPDATE e3_foundry_request_events SET attempt_id='other' WHERE phase='respuesta'",
    "UPDATE e3_passage_review_events SET map_json='{}'",
    "DELETE FROM e3_foundry_request_events WHERE phase='respuesta'",
    """INSERT INTO e3_foundry_request_events
       (execution_id, attempt_id, agent_role, phase, agent_name, agent_version, client_request_id)
       VALUES ('wf-1','other','alert_triage','respuesta','triage','17','other')""",
])
def test_mismatches_block_reservation(sample, alteration):
    sample.store().reserve(*sample.params)
    sample.query(alteration)
    with pytest.raises((ValueError, LookupError)):
        sample.store().reserve(*sample.params)


def test_wrong_policy(sample):
    sample.procedures.fingerprint = "f" * 64
    with pytest.raises(ValueError):
        sample.store()


def test_empty_map_has_no_side_effects(sample, passage_review):
    policy = passage_review[1]["policy"]
    document = policy.knowledge.documents[0].model_copy(update={"catalog_step": None})
    profile = policy.knowledge.model_copy(update={"documents": (document,)})
    sample.procedures.triage_evidence_policy = lambda: policy.model_copy(update={"knowledge": profile})
    assert sample.store().reserve(*sample.params).state == "no_options"
    assert sample.query("SELECT count(*) FROM e3_passage_review_events") == [(0,)]


def test_card_corruption(sample):
    binding, selector = selection(sample.store().reserve(*sample.params))
    sample.store().bind_response(*sample.params, **binding)
    sample.store().finish(*sample.params, **binding, selection_json=selector)
    sample.query("""UPDATE e3_passage_review_events
        SET result_json=replace(result_json,'"review_only":true','"review_only":false') WHERE stage=3""")
    with pytest.raises(ValueError):
        sample.store().read(*sample.params)
