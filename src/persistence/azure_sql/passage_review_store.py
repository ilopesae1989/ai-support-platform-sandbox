"""Persist a review-only selection independently of an already recorded triage.

Only a freshly committed reservation returns "reserved". After an uncertain
send, reconcile the original request_id and bind its trusted provider receipt.
Reading a reservation never grants a second send. Fetch the authenticated
documentary response before using the store, outside the SQL transaction.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import json
from uuid import UUID, uuid5

from agent_framework import AgentResponse, ChatResponse

from src.agents import passage_selector as selector
from src.agents.catalog import AgentKey
from src.persistence.azure_sql.first_start_store import AzureSqlFirstStartStore, _decode, _outcome_for_alert
from src.runtime.execution_affinity import require_identifier
from src.workflows.incident_resolution.initial_triage import InitialTriageAssessment
from src.workflows.incident_resolution.passage_review import PassageReview


_EVENTS = """
SELECT attempt_id, agent_name, agent_version, client_request_id, phase,
       response_id, response_status, consumer_state, service_code
FROM dbo.e3_foundry_request_events WITH (HOLDLOCK)
WHERE execution_id=%(execution)s AND agent_role='alert_triage'
  AND phase IN ('respuesta','salida_agente')
"""
_READ = """
SELECT installation_id, attempt_id, request_id, map_sha256, stage, map_json,
       selection_response_id, result_json
FROM dbo.e3_passage_review_events WITH (HOLDLOCK)
WHERE execution_id=%(execution)s ORDER BY stage
"""
_INSERT = """
INSERT INTO dbo.e3_passage_review_events
(execution_id,attempt_id,agent_role,phase,installation_id,request_id,
 stage,previous_stage,map_sha256,map_json,selection_response_id,result_json)
VALUES (%(execution)s,%(attempt)s,'alert_triage','respuesta',%(installation)s,%(request)s,
        %(stage)s,%(previous)s,%(digest)s,%(manifest)s,%(response)s,%(result)s)
"""


def _encode(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


@dataclass(frozen=True)
class ReviewState:
    state: str
    plan: PassageReview
    response_id: str | None = None
    card: dict | None = None


class AzureSqlPassageReviewStore:
    def __init__(self, *, connection_factory, execution_affinity, deployment, procedures):
        self._starts = AzureSqlFirstStartStore(
            connection_factory=connection_factory, execution_affinity=execution_affinity,
        )
        self._deployment = deployment
        self._scope = execution_affinity
        if (deployment.fingerprint != execution_affinity.foundry_sha256
                or procedures.fingerprint != execution_affinity.procedures_sha256):
            raise ValueError("Configuration differs from the admitted release.")
        self._triage = deployment.catalog[AgentKey.ALERT_TRIAGE]
        require_identifier(self._triage.version, "agent version")
        self._policy = procedures.triage_evidence_policy()
        if self._policy is None or self._policy.knowledge is None:
            raise ValueError("A reviewed passage catalog is required.")

    def _documentary_attempt(self, cursor, execution_id):
        cursor.execute(_EVENTS, {"execution": execution_id})
        rows = cursor.fetchall()
        phases = {r[4]: tuple(r) for r in rows}
        if len(rows) != 2 or set(phases) != {"respuesta", "salida_agente"}:
            raise ValueError("Missing or ambiguous documentary attempt.")
        reply, final = phases["respuesta"], phases["salida_agente"]
        attempt, name, version, client, _, response_id, status, _, error = reply
        final_id, final_status, consumer, final_error = final[5:]
        if (final[:4] != (attempt, name, version, client)
                or (name, version) != (self._triage.name, self._triage.version)
                or status != "completed" or error is not None or final_error is not None
                or final_id not in (None, response_id) or final_status not in (None, status)
                or consumer != "validado_por_consumidor"):
            raise ValueError("Documentary response differs from the verified journal.")
        return UUID(str(attempt)), require_identifier(response_id, "documentary response")

    def _admitted_outcome(self, cursor, execution_id):
        admitted, owner, raw = self._starts._admitted(cursor, execution_id)
        if not owner or not raw:
            raise ValueError("A durable triage outcome is required.")
        outcome = _outcome_for_alert(_decode(raw), admitted.alert)
        if outcome["kind"] != "initial_triage":
            raise ValueError("Unexpected outcome kind.")
        return admitted, outcome

    def _documentary_reference(self):
        return dict(type="agent_reference", name=self._triage.name, version=self._triage.version)

    def documentary_response(self, execution_id, credential):
        with self._starts._transaction() as cursor:
            self._admitted_outcome(cursor, execution_id)
            _, rid = self._documentary_attempt(cursor, execution_id)
        reference = self._documentary_reference()
        native = selector.retrieve(self._deployment.project_endpoint, credential, reference, rid, None)
        if native.id != rid or native.status != "completed" or native.error is not None:
            raise ValueError("Original documentary response is unavailable.")
        return AgentResponse(response_id=rid, raw_representation=ChatResponse(response_id=rid, raw_representation=native))

    def inspect_selection(self, execution_id, response):
        with self._context(execution_id, response) as (cursor, _, _, state, alert):
            plan = state.plan
            fingerprint = selector.digest(selector.request_body(plan, alert))
            if state.state not in ("available", "no_options"):
                cursor.execute("""SELECT payload_json FROM dbo.e3_passage_selector_receipts WITH (HOLDLOCK)
                    WHERE request_id=%(request)s AND event='dispatch'""", {"request": plan.request_id})
                row = cursor.fetchone()
                if row is not None:
                    metadata = _decode(row[0])["metadata"]
                    if metadata["request_id"] != plan.request_id or metadata["map_sha256"] != plan.fingerprint:
                        raise ValueError("Dispatch differs from the inspected reservation.")
                    fingerprint = metadata["input_sha256"]
                    selector.verify_recorded_input(plan, alert, fingerprint)
            return dict(state=state.state, options=len(plan.options), installation_id=self._scope.installation_id,
                        affinity_sha256=self._scope.fingerprint, agent_name=self._triage.name,
                        documentary_version=self._triage.version, request=dict(execution_id=execution_id,
                        request_id=plan.request_id, map_sha256=plan.fingerprint,
                        input_sha256=fingerprint))

    def verify_selector_profile(self, task):
        if (task.installation_id != self._scope.installation_id or task.affinity_sha256 != self._scope.fingerprint
                or task.agent_name != self._triage.name or task.documentary_version != self._triage.version):
            raise ValueError("Selector profile differs from the configured worker.")

    @contextmanager
    def _context(self, execution_id, response):
        with self._starts._transaction() as cursor:
            admitted, outcome = self._admitted_outcome(cursor, execution_id)
            attempt, document_id = self._documentary_attempt(cursor, execution_id)
            native = response.raw_representation.raw_representation.model_dump(
                mode="json", include={"id", "agent_reference"}, exclude_unset=True,
            )
            if native.get("agent_reference") != self._documentary_reference() or native.get("id") != document_id:
                raise ValueError("Documentary response differs from the verified journal.")
            assessment = InitialTriageAssessment.model_validate(outcome["request"])
            review_request = assessment.documentary_review_request
            purpose = review_request.purpose if review_request else "passage_review_v1"
            identity = [purpose, self._scope.installation_id, execution_id, document_id]
            request_id = str(uuid5(attempt, _encode(identity)))
            plan = assessment.prepare_passage_review(
                admitted=admitted, affinity=self._scope, policy=self._policy,
                response=response, expected_response_id=document_id, request_id=request_id,
            )
            manifest = _encode({
                **({"purpose": purpose} if review_request else {}),
                "documentary_response_id": document_id,
                "affinity_sha256": plan.affinity_sha256, "policy_sha256": plan.policy_sha256,
                "input_sha256": plan.input_sha256, "assessment_sha256": plan.assessment_sha256,
                "retrieval_sha256": plan.retrieval_sha256, "options": [option.trace() for option in plan.options],
            })
            binding = dict(installation=self._scope.installation_id, execution=execution_id, attempt=str(attempt),
                           request=request_id, digest=plan.fingerprint)
            state = self._restore(cursor, plan, binding, manifest)
            yield cursor, binding, manifest, state, admitted.alert

    @staticmethod
    def _restore(cursor, plan, binding, manifest):
        cursor.execute(_READ, {"execution": plan.execution_id})
        entries = cursor.fetchall()
        for index, (installation, attempt, request, pin, stage, payload, rid, result) in enumerate(entries, 1):
            if (stage != index or installation != binding["installation"] or str(UUID(str(attempt))) != binding["attempt"]
                    or str(UUID(str(request))) != plan.request_id or pin != binding["digest"]
                    or payload != (manifest if stage == 1 else None)
                    or (rid is not None) != (stage == 2) or (result is not None) != (stage == 3)):
                raise ValueError("Review journal does not match the original scope or map.")
        if not entries:
            return ReviewState("available" if plan.options else "no_options", plan)
        if not plan.options:
            raise ValueError("Unexpected reservation for an empty map.")
        if len(entries) == 1:
            return ReviewState("unconfirmed", plan)
        rid = require_identifier(entries[1][6], "selection response")
        if rid == plan.documentary_response_id:
            raise ValueError("Documentary response cannot be used as a selection.")
        if len(entries) == 2:
            return ReviewState("received", plan, rid)
        if len(entries) != 3:
            raise ValueError("Unexpected number of review entries.")
        stored = _decode(entries[2][7])
        card = plan.resolve(recorded_fingerprint=entries[0][3], selection_response_id=rid,
                            selection_json=stored["selection_json"])
        if _encode(dict(selection_json=stored["selection_json"], card=card)) != entries[2][7]:
            raise ValueError("Recorded review card does not reproduce.")
        return ReviewState("recorded", plan, rid, card)

    @staticmethod
    def _append(cursor, binding, stage, *, manifest=None, response=None, result=None):
        cursor.execute(_INSERT, dict(binding, stage=stage, previous=stage - 1 if stage > 1 else None,
                                     manifest=manifest, response=response, result=result))

    def read(self, execution_id, documentary_response):
        with self._context(execution_id, documentary_response) as (_, _, _, state, _):
            return state

    def reserve(self, execution_id, documentary_response):
        with self._context(execution_id, documentary_response) as (cursor, binding, manifest, state, _):
            if state.state != "available":
                return state
            self._append(cursor, binding, 1, manifest=manifest)
            return ReviewState("reserved", state.plan)

    def bind_response(self, execution_id, documentary_response, *, request_id, response_id):
        """The caller has matched this provider receipt to the original request."""
        require_identifier(response_id, "selection response")
        with self._context(execution_id, documentary_response) as (cursor, binding, _, state, _):
            if request_id != state.plan.request_id or response_id == state.plan.documentary_response_id:
                raise ValueError("Wrong selection identity.")
            if state.response_id == response_id:
                return state
            if state.state != "unconfirmed":
                raise ValueError("Missing reservation or conflicting response.")
            self._append(cursor, binding, 2, response=response_id)
            return ReviewState("received", state.plan, response_id)

    def finish(self, execution_id, documentary_response, *, request_id, response_id, selection_json):
        with self._context(execution_id, documentary_response) as (cursor, binding, _, state, _):
            if (state.state not in ("received", "recorded") or request_id != state.plan.request_id
                    or response_id != state.response_id):
                raise ValueError("A matching, committed response ID is required.")
            card = state.plan.resolve(recorded_fingerprint=binding["digest"], selection_response_id=response_id,
                                      selection_json=selection_json)
            if state.card is not None:
                if _encode(card) != _encode(state.card):
                    raise ValueError("Conflicting selection.")
                return state
            self._append(cursor, binding, 3, result=_encode(dict(card=card, selection_json=selection_json)))
            return ReviewState("recorded", state.plan, response_id, card)

    @staticmethod
    def _record_selector(cursor, request, event, payload):
        cursor.execute("""INSERT INTO dbo.e3_passage_selector_receipts
            (request_id,reservation_stage,event,payload_json) VALUES (%(request)s,1,%(event)s,%(payload)s)""",
            {"request": request, "event": event, "payload": _encode(payload)})

    def select_passage(self, execution_id, documentary_response, *, binding, credential, transport_factory=None):
        """Use a verified selector profile to obtain a review-only card. An uncertain request is never resent."""
        endpoint = self._deployment.project_endpoint
        reference = {"type": "agent_reference", "name": self._triage.name, "version": binding.version}
        dispatch = dict(metadata=binding.metadata(), agent=reference, project=endpoint)
        request_id = binding.request_id
        with self._context(execution_id, documentary_response) as (cursor, scope, manifest, state, alert):
            if (request_id, binding.map_sha256) != (state.plan.request_id, state.plan.fingerprint):
                raise ValueError("Wrong selector reservation.")
            if state.state == "no_options":
                return state
            fresh = state.state == "available"
            if fresh:
                body = binding.body(state.plan, alert)
                self._append(cursor, scope, 1, manifest=manifest)
                self._record_selector(cursor, request_id, "dispatch", dispatch)
            else:
                binding.verify_scope(state.plan)
                selector.verify_recorded_input(state.plan, alert, binding.input_sha256)
                cursor.execute("""SELECT event,payload_json FROM dbo.e3_passage_selector_receipts WITH (HOLDLOCK)
                    WHERE request_id=%(request)s""", {"request": request_id})
                entries = {event: _decode(payload) for event, payload in cursor.fetchall()}
                if not entries:
                    return state  # A reservation or card predating the transport journal.
                if entries.get("dispatch") != dispatch:
                    raise ValueError("The selector profile differs from its original reservation.")
                if state.state == "recorded":
                    return state

        def record(event, payload):
            with self._starts._transaction() as cur:
                self._record_selector(cur, request_id, event, payload)

        def transport():
            return transport_factory() if transport_factory else None

        if fresh:
            native = selector.observe_post(endpoint, credential, reference, binding, body, record, transport())
            # Reopen the committed journal. The same resume path handles lost acknowledgments.
            with self._starts._transaction() as cur:
                cur.execute("""SELECT payload_json FROM dbo.e3_passage_selector_receipts WITH (HOLDLOCK)
                    WHERE request_id=%(request)s AND event='body'""", {"request": request_id})
                row = cur.fetchone()
            if row is None:
                raise RuntimeError("Missing committed selector response receipt.")
            receipt = _decode(row[0])
            selector.selection(native.model_dump(mode="json", exclude_unset=True), reference, binding, state.plan, receipt)
        else:
            receipt = entries.get("body") or {}

        rid = receipt.get("response_id")
        if not (rid and rid != state.plan.documentary_response_id and receipt.get("http_status") == 200
                and receipt.get("agent_match") and receipt.get("metadata_match") and receipt.get("has_error") is False
                and receipt.get("native_status") == "completed" and receipt.get("mcp_calls") == 0):
            if fresh:
                raise ValueError("Selector receipt is not attributable.")
            return state
        native = selector.retrieve(endpoint, credential, reference, rid, transport())
        text = selector.selection(native.model_dump(mode="json", exclude_unset=True), reference, binding, state.plan, receipt)
        self.bind_response(execution_id, documentary_response, request_id=request_id, response_id=rid)
        return self.finish(execution_id, documentary_response, request_id=request_id, response_id=rid, selection_json=text)
