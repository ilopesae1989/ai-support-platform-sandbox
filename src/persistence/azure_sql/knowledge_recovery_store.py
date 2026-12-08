"""One durable authorization to retry Knowledge after a recorded terminal tool error.

The operator supplies the independently verified checkpoint and message hashes. Only
the invocation whose INSERT commits successfully receives 'reserved'. A reader of an
existing row must reconcile that attempt, including when a COMMIT acknowledgement
was lost. This store does not invoke an agent or transfer first-start ownership.
"""
from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID

from src.agents.catalog import AgentKey
from src.persistence.azure_sql.first_start_store import AzureSqlFirstStartStore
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
    def __init__(self, *, connection_factory, execution_affinity, deployment, allowed_checkpoint_types):
        self._starts = AzureSqlFirstStartStore(connection_factory=connection_factory, execution_affinity=execution_affinity)
        self._scope = execution_affinity
        if deployment.fingerprint != execution_affinity.foundry_sha256:
            raise ValueError("Agent deployment differs from admission.")
        self._roles = {key.value: deployment.catalog[key] for key in (AgentKey.CLASSIFICATION, AgentKey.KNOWLEDGE)}
        self._codec = WorkflowCheckpointCodec(allowed_types=frozenset(allowed_checkpoint_types))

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

    def inspect(self, execution_id, origin):
        return self._access(execution_id, origin, reserve=False)

    def reserve(self, execution_id, origin):
        return self._access(execution_id, origin, reserve=True)

    def _access(self, execution_id, origin, *, reserve):
        if not isinstance(origin, KnowledgeRecoveryOrigin):
            raise TypeError("An explicit recovery origin is required.")
        with self._starts._transaction() as cursor:
            admitted, owner, outcome = self._starts._admitted(cursor, execution_id)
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

    def record_event(self, execution_id, receipt, phase, **fields):
        """Commit each observation against the exact recovery row before returning."""
        definition = self._roles[AgentKey.KNOWLEDGE.value]
        optional = ("http_status", "apim_request_id", "x_request_id", "x_ms_request_id",
                    "response_id", "response_status", "service_code", "body_format",
                    "consumer_state", "input_tokens", "output_tokens")
        if (receipt.state != "reserved" or set(fields).difference(optional)
                or phase not in ("entrada_agente", "envio_reservado", "cabeceras", "respuesta", "salida_agente")):
            raise ValueError("Invalid recovery event.")
        params = dict(execution=execution_id, attempt=receipt.recovery_attempt_id, client=receipt.client_request_id,
                      name=definition.name, version=definition.version, phase=phase, affinity=self._scope.fingerprint)
        params.update({key: fields.get(key) for key in optional})
        with self._starts._transaction() as cursor:
            cursor.execute("""
                INSERT INTO dbo.e3_foundry_request_events
                (execution_id,attempt_id,agent_role,agent_name,agent_version,phase,client_request_id,
                 http_status,apim_request_id,x_request_id,x_ms_request_id,response_id,response_status,
                 service_code,body_format,consumer_state,input_tokens,output_tokens)
                SELECT execution_id,recovery_attempt_id,'knowledge',%(name)s,%(version)s,%(phase)s,client_request_id,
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
