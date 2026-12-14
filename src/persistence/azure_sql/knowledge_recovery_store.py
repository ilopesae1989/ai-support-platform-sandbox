"""One durable authorization to retry Knowledge after a recorded terminal tool error.

The operator supplies the independently verified checkpoint and message hashes. Only
the invocation whose INSERT commits successfully receives 'reserved'. A reader of an
existing row must reconcile that attempt, including when a COMMIT acknowledgement
was lost. This store does not invoke an agent or transfer first-start ownership.
"""
from dataclasses import dataclass
from hashlib import sha256
import json
from uuid import UUID, uuid5

from src.agents.catalog import AgentKey
from src.persistence.azure_sql.first_start_store import AzureSqlFirstStartStore, _FINISH, _decode, _outcome_for_alert
from src.persistence.azure_sql.knowledge_recovery_claim import access_claim
from src.persistence.checkpoint_codec import WorkflowCheckpointCodec
from src.runtime.execution_affinity import AFFINITY_STATE_KEY, ExecutionAffinity, require_digest, require_identifier
from src.workflows.incident_resolution.executors.knowledge import KnowledgeExecutor
from src.workflows.incident_resolution.models import ClassifiedAlertContext
from src.workflows.incident_resolution.workflow_input import INCIDENT_CONVERSATION_ID_STATE_KEY


@dataclass(frozen=True)
class KnowledgeRecoveryOrigin:
    original_attempt_id: str
    checkpoint_id: str
    checkpoint_sha256: str
    graph_sha256: str
    prompt_sha256: str

    def __post_init__(self):
        if str(UUID(self.original_attempt_id)) != self.original_attempt_id:
            raise ValueError("A canonical original attempt ID is required.")
        require_identifier(self.checkpoint_id, "checkpoint_id")
        for field in ("checkpoint_sha256", "graph_sha256", "prompt_sha256"):
            require_digest(getattr(self, field), field)


_EVENTS = """
SELECT attempt_id,agent_role,agent_name,agent_version,phase,client_request_id,http_status,
       response_id,response_status,service_code,consumer_state
FROM dbo.e3_foundry_request_events WITH (HOLDLOCK) WHERE execution_id=%(execution)s
"""
_CHECKPOINT = """
SELECT TOP (2) checkpoint_id,payload_json FROM dbo.workflow_checkpoints WITH (HOLDLOCK)
WHERE workflow_name=N'incident-initial-triage'
AND JSON_VALUE(payload_json,'$.state.incident_execution_id') COLLATE Latin1_General_100_BIN2=%(execution)s
"""


class AzureSqlKnowledgeRecoveryStore:
    def __init__(self, *, connection_factory, execution_affinity, deployment, allowed_checkpoint_types, release_binding=None):
        self._starts = AzureSqlFirstStartStore(connection_factory=connection_factory, execution_affinity=execution_affinity)
        self._binding = release_binding
        self._scope = execution_affinity
        if deployment.fingerprint != execution_affinity.foundry_sha256:
            raise ValueError("Agent deployment differs from admission.")
        self._roles = {key.value: deployment.catalog[key] for key in (AgentKey.CLASSIFICATION, AgentKey.KNOWLEDGE)}
        self._triage = deployment.catalog.get(AgentKey.ALERT_TRIAGE)
        self._codec = WorkflowCheckpointCodec(allowed_types=frozenset(allowed_checkpoint_types))

    def _admission(self, cursor, eid):
        admitted, owner, raw = self._starts._admitted(cursor, eid)
        if self._binding is not None:
            self._binding.verify_owner(eid, owner)
        return admitted, owner, raw

    def _check_events(self, cursor, execution_id, origin):
        cursor.execute(_EVENTS, {"execution":execution_id})
        rows = cursor.fetchall()
        events = {}
        clients = {}
        phases = {"entrada_agente","envio_reservado","cabeceras","respuesta","salida_agente"}
        for attempt,role,name,version,phase,client,status,response_id,response_status,code,state in rows:
            definition = self._roles.get(role)
            if (str(attempt).lower() != origin.original_attempt_id or definition is None
                    or (definition.name,definition.version) != (name,version)
                    or clients.setdefault(role, str(client).lower()) != str(client).lower()
                    or phase not in phases or (role,phase) in events):
                raise ValueError("Unexpected attempt, role or request identity.")
            events[role,phase] = (status,response_id,response_status,code,state)
        if len(events) != 10 or len(set(clients.values())) != 2:
            raise ValueError("Incomplete original request journal.")
        c = events["classification","respuesta"]
        k = events["knowledge","respuesta"]
        if (events["classification","cabeceras"][0] != 200 or not c[1] or c[2] != "completed" or c[3] is not None
                or events["classification","salida_agente"][4] != "validado_por_consumidor"
                or events["knowledge","cabeceras"][0] != 400 or k[1:4] != (None,None,"tool_user_error")
                or events["knowledge","salida_agente"][4] != "FOUNDRY_HTTP_400"):
            raise ValueError("Knowledge did not end at the supported failure boundary.")

    def _check_checkpoint(self, cursor, admitted, origin):
        cursor.execute(_CHECKPOINT, {"execution":admitted.execution_id})
        rows = cursor.fetchall()
        if len(rows) != 1 or rows[0][0] != origin.checkpoint_id:
            raise ValueError("Expected the single classified checkpoint.")
        raw = rows[0][1]
        if sha256(raw.encode()).hexdigest() != origin.checkpoint_sha256:
            raise ValueError("Different classified checkpoint bytes.")
        cp = self._codec.decode(raw)
        key = "first-start-" + self._scope.fingerprint
        if (cp.checkpoint_id != origin.checkpoint_id or cp.workflow_name != "incident-initial-triage"
                or cp.iteration_count != 1 or cp.graph_signature_hash != origin.graph_sha256
                or cp.state.get("incident_execution_id") != admitted.execution_id
                or cp.state.get(INCIDENT_CONVERSATION_ID_STATE_KEY) != admitted.conversation_id
                or ExecutionAffinity.from_document(cp.state[AFFINITY_STATE_KEY]) != self._scope
                or set(cp.messages) != {key} or len(cp.messages[key]) != 1):
            raise ValueError("Checkpoint does not match the admitted workflow.")
        context = cp.messages[key][0].data
        if (not isinstance(context, ClassifiedAlertContext) or context.alert != admitted.alert
                or context.classification.alert_id != admitted.alert.alert_id
                or sha256(KnowledgeExecutor._build_prompt(context).encode()).hexdigest() != origin.prompt_sha256):
            raise ValueError("Checkpoint does not match the admitted alert or Knowledge input.")

        return cp

    def inspect(self, execution_id, origin):
        return self._access(execution_id, origin, reserve=False)

    def reserve(self, execution_id, origin):
        return self._access(execution_id, origin, reserve=True)

    def _access(self, execution_id, origin, *, reserve):
        if not isinstance(origin, KnowledgeRecoveryOrigin):
            raise TypeError("An explicit recovery origin is required.")
        with self._starts._transaction() as cursor:
            if self._binding is not None:
                self._binding.verify_origin(execution_id, origin)
            admitted, owner, outcome = self._admission(cursor, execution_id)
            if owner is None:
                raise ValueError("Original workflow start was not reserved.")
            owner = str(owner).lower()
            def verify_origin():
                if outcome is not None:
                    raise ValueError("Original workflow already has an outcome.")
                self._check_events(cursor, execution_id, origin)
                self._check_checkpoint(cursor, admitted, origin)

            return access_claim(cursor, execution_id, origin, self._scope.fingerprint, owner,
                                verify_origin, reserve=reserve)

    @property
    def deployment_fingerprint(self):
        return self._scope.foundry_sha256

    def record_event(self, execution_id, receipt, phase, *, role=AgentKey.KNOWLEDGE, **fields):
        """Commit each observation against the exact recovery row before returning."""
        if (role == AgentKey.ALERT_TRIAGE and phase == "salida_agente"
                and fields.get("consumer_state") in ("validado_por_consumidor", "invalid_json")):
            raise ValueError("A terminal Triage response must commit with its outcome.")
        with self._starts._transaction() as cursor:
            if self._binding is not None:
                self._admission(cursor, execution_id)
            self._write_event(cursor, execution_id, receipt, phase, role, fields)

    def _write_event(self, cursor, execution_id, receipt, phase, role, fields):
        if role not in (AgentKey.KNOWLEDGE, AgentKey.ALERT_TRIAGE):
            raise ValueError("Unexpected recovery role.")
        triage = role == AgentKey.ALERT_TRIAGE
        definition = self._triage if triage else self._roles[AgentKey.KNOWLEDGE.value]
        if definition is None:
            raise ValueError("Missing versioned recovery agent.")
        optional = ("http_status", "apim_request_id", "x_request_id", "x_ms_request_id",
                    "response_id", "response_status", "service_code", "body_format",
                    "consumer_state", "input_tokens", "output_tokens")
        if (receipt.state != "reserved" or set(fields).difference(optional)
                or phase not in ("entrada_agente", "envio_reservado", "cabeceras", "respuesta", "salida_agente")):
            raise ValueError("Invalid recovery event.")
        params = dict(execution=execution_id, attempt=receipt.recovery_attempt_id, client=receipt.client_request_id,
                      name=definition.name, version=definition.version, phase=phase, affinity=self._scope.fingerprint,
                      role=role.value, event_client=str(uuid5(UUID(receipt.client_request_id), "alert_triage")) if triage else receipt.client_request_id)
        params.update({key: fields.get(key) for key in optional})
        cursor.execute("""
            INSERT INTO dbo.e3_foundry_request_events
            (execution_id,attempt_id,agent_role,agent_name,agent_version,phase,client_request_id,
             http_status,apim_request_id,x_request_id,x_ms_request_id,response_id,response_status,
             service_code,body_format,consumer_state,input_tokens,output_tokens)
            SELECT execution_id,recovery_attempt_id,%(role)s,%(name)s,%(version)s,%(phase)s,%(event_client)s,
             %(http_status)s,%(apim_request_id)s,%(x_request_id)s,%(x_ms_request_id)s,%(response_id)s,%(response_status)s,
             %(service_code)s,%(body_format)s,%(consumer_state)s,%(input_tokens)s,%(output_tokens)s
            FROM dbo.e3_knowledge_recoveries WHERE execution_id=%(execution)s AND recovery_attempt_id=%(attempt)s
              AND client_request_id=%(client)s AND affinity_sha256=%(affinity)s
            """, params)
        count = cursor.rowcount
        if count == -1:
            cursor.execute("SELECT @@ROWCOUNT")
            count = cursor.fetchone()[0]
        if count != 1:
            raise ValueError("Recovery event lacks its matching reservation.")

    def _current(self, cursor, eid, origin):
        if not isinstance(origin, KnowledgeRecoveryOrigin):
            raise TypeError("An explicit recovery origin is required.")
        if self._binding is not None:
            self._binding.verify_origin(eid, origin)
        admitted, owner, raw = self._admission(cursor, eid)
        if owner is None:
            raise ValueError("Missing start owner.")
        owner = str(owner).lower()
        def verify():
            if raw is not None:
                raise ValueError("A different outcome already exists.")
            self._check_events(cursor, eid, origin)
        claim = access_claim(cursor, eid, origin, self._scope.fingerprint, owner, verify, reserve=False)
        return admitted, owner, raw, claim

    def _observed(self, cursor, eid, claim, outcome, *, terminal_state=None):
        terminal = terminal_state is not None
        cursor.execute(_EVENTS + " AND attempt_id=%(attempt)s", {"execution":eid, "attempt":claim.recovery_attempt_id})
        rows = cursor.fetchall()
        expected = {"entrada_agente", "envio_reservado", "cabeceras", "respuesta", "salida_agente"}
        ids = {}
        for role, definition, client in (
            ("knowledge", self._roles["knowledge"], claim.client_request_id),
            ("alert_triage", self._triage, str(uuid5(UUID(claim.client_request_id), "alert_triage"))),
        ):
            group = [row for row in rows if row[1] == role]
            phases = {row[4]: row for row in group}
            wanted = expected if role == "knowledge" or terminal else expected - {"salida_agente"}
            if (definition is None or set(phases) != wanted or len(group) != len(wanted)
                    or any((row[2], row[3], str(row[5]).lower()) != (definition.name, definition.version, client) for row in group)
                    or phases["cabeceras"][6] != 200 or tuple(phases["respuesta"][8:10]) != ("completed", None)):
                raise ValueError("Incomplete or inconsistent recovery response evidence.")
            rid = phases["respuesta"][7]
            if not isinstance(rid, str) or not rid.startswith("resp_"):
                raise ValueError("Missing native response ID.")
            if role == "knowledge" and phases["salida_agente"][10] != "validado_por_consumidor":
                raise ValueError("Unconfirmed Knowledge consumption.")
            if role == "alert_triage" and terminal:
                last = phases["salida_agente"]
                if last[7] != rid or last[10] != terminal_state:
                    raise ValueError("Unconfirmed terminal receipt.")
            ids[role] = rid
        if len(set(ids.values())) != 2 or len(rows) != (10 if terminal else 9):
            raise ValueError("Ambiguous recovery journal.")
        proposal = outcome["request"].get("uncited_proposal")
        if proposal is not None and (
            proposal["agent"], proposal["version"], proposal["response_id"]
        ) != (self._triage.name, self._triage.version, ids["alert_triage"]):
            raise ValueError("Uncited proposal attribution differs from the recovery journal.")
        return ids

    def resume_state(self, eid, origin):
        with self._starts._transaction() as cursor:
            admitted, _, raw, claim = self._current(cursor, eid, origin)
            if claim.state == "available":
                return "available", self._check_checkpoint(cursor, admitted, origin)
            if raw is None:
                return "reconcile", None
            outcome = _outcome_for_alert(_decode(raw), admitted.alert)
            if outcome["kind"] != "initial_triage":
                raise ValueError("Expected the recovered Triage outcome.")
            state = "invalid_json" if outcome["request"].get("triage_error") == "invalid_json" else "validado_por_consumidor"
            self._observed(cursor, eid, claim, outcome, terminal_state=state)
            return "recorded", outcome

    def finish_recovery(self, eid, origin, winner, knowledge_id, triage_id, status, outcome):
        with self._starts._transaction() as cursor:
            admitted, owner, raw, claim = self._current(cursor, eid, origin)
            if (winner.state != "reserved" or claim.state != "reconcile"
                    or (winner.recovery_attempt_id, winner.client_request_id) != (claim.recovery_attempt_id, claim.client_request_id)):
                raise ValueError("Terminal output belongs to another recovery.")
            outcome = _outcome_for_alert(outcome, admitted.alert)
            if (outcome["kind"] != "initial_triage" or status not in ("validated", "invalid_json")
                    or (outcome["request"].get("triage_error") == "invalid_json") != (status == "invalid_json")):
                raise ValueError("Unexpected terminal outcome.")
            terminal_state = "invalid_json" if status == "invalid_json" else "validado_por_consumidor"
            ids = self._observed(cursor, eid, claim, outcome, terminal_state=terminal_state if raw is not None else None)
            if ids["knowledge"] != knowledge_id or ids["alert_triage"] != triage_id:
                raise ValueError("Consumer response IDs do not match the journal.")
            if raw is not None:
                if _outcome_for_alert(_decode(raw), admitted.alert) != outcome:
                    raise ValueError("Conflicting recorded recovery outcome.")
                return outcome
            self._write_event(cursor, eid, winner, "salida_agente", AgentKey.ALERT_TRIAGE,
                              {"response_id":ids["alert_triage"], "consumer_state": terminal_state})
            cursor.execute(_FINISH, {"execution":eid, "token":owner,
                           "outcome":json.dumps(outcome, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)})
            row = cursor.fetchone()
            if row is None or row[0] != eid:
                raise RuntimeError("The recovery outcome was not confirmed.")
            return outcome
