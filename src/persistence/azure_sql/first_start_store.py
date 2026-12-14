"""First-start persistence for already admitted alerts. One short SQL transaction per method."""
from contextlib import closing, contextmanager
import hashlib
import json
from uuid import UUID

from src.persistence.azure_sql.execution_store import AzureSqlExecutionStore
from src.persistence.azure_sql.pending_approval_store import AzureSqlPendingApprovalStore
from src.runtime.incident_continuation_codec import ContinuationPayloadCodec
from src.runtime.procedure.authorized_approval import AuthorizedApprovalInvocation
from src.runtime.execution_affinity import ExecutionAffinity, require_identifier
from src.runtime.incident_first_start import StartDecision, validate_outcome
from src.workflows.incident_resolution.alert_models import NormalizedAlert
from src.workflows.incident_resolution.workflow_input import AdmittedIncidentWorkflowInput, incident_input_fingerprint


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field in durable data.")
        result[key] = value
    return result


def _decode(value):
    return json.loads(value, object_pairs_hook=_unique_pairs)


_PAGE = """
SELECT TOP (32) e.execution_id
FROM dbo.incident_workflow_starts s JOIN dbo.incident_executions e ON e.execution_id=s.execution_id
JOIN dbo.alert_inbox_v1 b ON b.execution_id=e.execution_id
WHERE b.installation_id=%(installation)s AND e.affinity_sha256=%(affinity)s
  AND b.admitted_at_utc IS NOT NULL AND e.execution_id>%(after)s
  AND {condition}
ORDER BY e.execution_id
"""
_INPUT = """
SELECT b.normalized_json, e.input_sha256, e.affinity_sha256, e.affinity_json, s.conversation_id,
       CONVERT(varchar(36),s.owner_token), s.outcome_json
FROM dbo.alert_inbox_v1 b WITH (UPDLOCK,HOLDLOCK)
JOIN dbo.incident_executions e WITH (UPDLOCK,HOLDLOCK) ON e.execution_id=b.execution_id
JOIN dbo.incident_workflow_starts s WITH (UPDLOCK,HOLDLOCK) ON s.execution_id=e.execution_id
WHERE b.installation_id=%(installation)s AND b.execution_id=%(execution)s AND b.admitted_at_utc IS NOT NULL
"""
_CLAIM = """UPDATE dbo.incident_workflow_starts SET owner_token=CONVERT(uniqueidentifier,%(token)s),
reserved_at_utc=SYSUTCDATETIME() OUTPUT inserted.execution_id WHERE execution_id=%(execution)s AND owner_token IS NULL"""
_MARK = """UPDATE b SET admitted_at_utc=SYSUTCDATETIME() OUTPUT inserted.execution_id
FROM dbo.alert_inbox_v1 b JOIN dbo.incident_executions e ON e.execution_id=b.execution_id
WHERE b.execution_id=%(execution)s AND b.installation_id=%(installation)s AND b.admitted_at_utc IS NULL
AND e.input_sha256=%(input_hash)s AND e.affinity_sha256=%(affinity)s"""
_ENQUEUE = """INSERT INTO dbo.incident_workflow_starts(execution_id,conversation_id)
VALUES (%(execution)s,%(conversation)s)"""
_REPLAY = """SELECT s.conversation_id FROM dbo.alert_inbox_v1 b WITH (UPDLOCK,HOLDLOCK)
JOIN dbo.incident_executions e WITH (UPDLOCK,HOLDLOCK) ON e.execution_id=b.execution_id
LEFT JOIN dbo.incident_workflow_starts s WITH (UPDLOCK,HOLDLOCK) ON s.execution_id=b.execution_id
WHERE b.execution_id=%(execution)s AND b.installation_id=%(installation)s AND b.admitted_at_utc IS NOT NULL
AND e.input_sha256=%(input_hash)s AND e.affinity_sha256=%(affinity)s"""


def queue_on_admission(cursor, admitted, scope):
    """Call inside the same transaction that locked/validated the inbox and admitted the E3 ID.

    The caller owns commit and rollback. Only the first pending-to-admitted transition creates
    a work item. A previously marked row without an item needs individual reconciliation.
    """
    if type(admitted) is not AdmittedIncidentWorkflowInput or type(scope) is not ExecutionAffinity:
        raise TypeError("Verified admission and installation affinity required.")
    eid = admitted.execution_id
    params = {"execution": eid, "installation": scope.installation_id, "affinity": scope.fingerprint,
              "input_hash": incident_input_fingerprint(admitted)}
    cursor.execute(_MARK, params)
    marked = cursor.fetchone()
    if marked is not None:
        if marked[0] != eid:
            raise RuntimeError("Unexpected inbox receipt.")
        cursor.execute(_ENQUEUE, {"execution": eid, "conversation": admitted.conversation_id})
        return "queued"
    cursor.execute(_REPLAY, params)
    existing = cursor.fetchone()
    if existing is None:
        raise ValueError("The admission does not match the inbox, input or release.")
    if existing[0] is None:
        return "previously_admitted_without_start_record"
    if existing[0] != admitted.conversation_id:
        raise ValueError("The start record belongs to a different conversation.")
    return "already_queued"


_FINISH = """UPDATE dbo.incident_workflow_starts SET outcome_json=%(outcome)s,outcome_at_utc=SYSUTCDATETIME()
OUTPUT inserted.execution_id WHERE execution_id=%(execution)s
AND owner_token=CONVERT(uniqueidentifier,%(token)s) AND outcome_json IS NULL"""


class _AdmissionOnCursor(AzureSqlExecutionStore):
    """Reuse E3 admission checks under the transaction that also marks and queues the inbox."""
    def __init__(self, cursor, factory, scope):
        super().__init__(connection_factory=factory, execution_affinity=scope,
                         payload_codec=ContinuationPayloadCodec(invocation_type=AuthorizedApprovalInvocation),
                         approval_store=AzureSqlPendingApprovalStore(connection_factory=factory))
        self._cursor = cursor

    @contextmanager
    def _transaction(self):
        yield self._cursor


_INBOX = """SELECT b.event_key,b.identity_json,b.normalized_json,b.admitted_at_utc,e.execution_id
FROM dbo.alert_inbox_v1 b WITH (UPDLOCK,HOLDLOCK)
LEFT JOIN dbo.incident_executions e WITH (UPDLOCK,HOLDLOCK) ON e.execution_id=b.execution_id
WHERE b.installation_id=%(installation)s AND b.execution_id=%(execution)s"""


def _normalized(payload):
    raw = _decode(payload)
    alert = NormalizedAlert.model_validate(raw)
    if alert.model_dump(mode="json") != raw:
        raise ValueError("Stored alert differs from the normalized input contract.")
    return alert


def _outcome_for_alert(doc, alert):
    validated = validate_outcome(doc, alert.alert_id)
    if validated["kind"] == "initial_triage" and validated["request"]["source_severity"] != alert.source_severity:
        raise ValueError("Stored source severity differs from the admitted alert.")
    if validated["kind"] == "initial_triage" and validated["request"].get("uncited_proposal") is not None:
        triage = validated["request"]["triage"]
        if (triage["affected_resource"], triage["affected_service"]) != (alert.affected_resource, alert.service):
            raise ValueError("Manual review target differs from the admitted alert.")
    return validated


class InvalidInboxEvent(ValueError):
    """This persisted event needs correction before it can be admitted."""


def _alert_from_envelope(key, identity_json, payload, installation):
    try:
        identity = _decode(identity_json)
        alert = _normalized(payload)
    except ValueError as exc:
        raise InvalidInboxEvent("Invalid persisted event document.") from exc

    if (not isinstance(identity, dict)
            or bytes(key) != hashlib.sha256(identity_json.encode("utf-16le")).digest()
            or identity.get("installation") != installation or identity.get("source") != alert.source
            or not identity.get("occurrence") or identity.get("transition") != "Fired"
            or not identity.get("source_instance")):
        raise InvalidInboxEvent("Stored event identity does not match the admitted alert.")
    if alert.source == "azure_monitor" and (
        identity["occurrence"] != alert.alert_id.lower()
        or alert.raw_attributes.get("monitorCondition") != identity["transition"]
    ):
        raise InvalidInboxEvent("Azure Monitor occurrence or transition differs from the normalized event.")
    return alert


class AzureSqlFirstStartStore:
    def __init__(self, *, connection_factory, execution_affinity):
        if not callable(connection_factory) or type(execution_affinity) is not ExecutionAffinity:
            raise TypeError("Supply the installation's connection factory and verified execution affinity.")
        self._factory = connection_factory
        self._scope = execution_affinity

    @contextmanager
    def _transaction(self):
        with closing(self._factory()) as connection:
            if connection.autocommit is not False:
                raise RuntimeError("First-start persistence requires autocommit=False.")
            try:
                with closing(connection.cursor()) as cursor:
                    yield cursor
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    def admit_inbox_alert(self, execution_id, *, configured_conversation_id):
        """The caller resolves the conversation from trusted installation configuration."""
        require_identifier(execution_id, "execution_id")
        with self._transaction() as cursor:
            cursor.execute(_INBOX, {"installation": self._scope.installation_id, "execution": execution_id})
            row = cursor.fetchone()
            if row is None:
                raise LookupError("Inbox entry unavailable in this installation.")
            key, identity_json, payload, marked, recorded_id = row
            alert = _alert_from_envelope(key, identity_json, payload, self._scope.installation_id)
            if (marked is None) != (recorded_id is None):
                raise ValueError("Inbox marker and E3 record disagree.")
            admitted = AdmittedIncidentWorkflowInput(alert=alert, conversation_id=configured_conversation_id,
                                                    execution_id=execution_id)
            admission = _AdmissionOnCursor(cursor, self._factory, self._scope)
            admission.admit(execution_id=execution_id, input_sha256=incident_input_fingerprint(admitted))
            return queue_on_admission(cursor, admitted, self._scope)

    def next_pending_admission(self):
        with self._transaction() as cursor:
            cursor.execute("""SELECT TOP (1) execution_id FROM dbo.alert_inbox_v1
                WHERE installation_id=%(installation)s AND admitted_at_utc IS NULL
                ORDER BY execution_id""", {"installation": self._scope.installation_id})
            row = cursor.fetchone()
            return row[0] if row is not None else None

    def last_pending_id(self):
        with self._transaction() as cursor:
            cursor.execute("""SELECT MAX(execution_id) FROM dbo.alert_inbox_v1
                WHERE installation_id=%(installation)s AND admitted_at_utc IS NULL""",
                {"installation": self._scope.installation_id})
            return cursor.fetchone()[0]

    def pending_page(self, after, through):
        with self._transaction() as cursor:
            cursor.execute("""SELECT TOP (32) execution_id FROM dbo.alert_inbox_v1
                WHERE installation_id=%(installation)s AND admitted_at_utc IS NULL
                  AND execution_id>%(after)s AND execution_id<=%(through)s ORDER BY execution_id""",
                {"installation": self._scope.installation_id, "after": after, "through": through})
            return [row[0] for row in cursor.fetchall()]

    def ready(self, after=None):
        """Stable keyset page. A new scan from the beginning sees late admissions."""
        return self._page(after, "s.owner_token IS NULL")

    def unconfirmed(self, after=None):
        """Reserved executions without a durable outcome, including in-progress runs."""
        return self._page(after, "s.owner_token IS NOT NULL AND s.outcome_json IS NULL")

    def _page(self, after, condition):
        if after is not None:
            require_identifier(after, "after")
        with self._transaction() as cursor:
            cursor.execute(_PAGE.format(condition=condition), {"installation": self._scope.installation_id,
                                   "affinity": self._scope.fingerprint, "after": after or ""})
            return [r[0] for r in cursor.fetchall()]

    def _admitted(self, cursor, eid):
        require_identifier(eid, "execution_id")
        cursor.execute(_INPUT, {"installation": self._scope.installation_id, "execution": eid})
        row = cursor.fetchone()
        if row is None:
            raise LookupError("Admitted alert unavailable in this installation.")
        payload, input_hash, affinity_hash, affinity_doc, conversation, owner, outcome = row
        if affinity_hash != self._scope.fingerprint or ExecutionAffinity.from_document(_decode(affinity_doc)) != self._scope:
            raise ValueError("Execution affinity differs from the configured worker.")
        alert = _normalized(payload)
        admitted = AdmittedIncidentWorkflowInput(alert=alert, conversation_id=conversation, execution_id=eid)
        if incident_input_fingerprint(admitted) != input_hash:
            raise ValueError("Alert or trusted conversation differs from admission.")
        return admitted, owner, outcome

    @staticmethod
    def _token(token):
        uid = UUID(token)
        if uid.version != 4 or str(uid) != token:
            raise ValueError("Invalid start token.")
        return token

    def reserve(self, eid, token):
        self._token(token)
        with self._transaction() as cursor:
            admitted, owner, raw = self._admitted(cursor, eid)
            if owner is None:
                cursor.execute(_CLAIM, {"execution": eid, "token": token})
                receipt = cursor.fetchone()
                if receipt is None or receipt[0] != eid:
                    raise RuntimeError("Unable to confirm first-start reservation.")
                return StartDecision("reserved", admitted)
            if raw is None:
                return StartDecision("unconfirmed", admitted)
            outcome = _outcome_for_alert(_decode(raw), admitted.alert)
            return StartDecision("recorded", admitted, outcome)

    def finish(self, eid, token, outcome):
        self._token(token)
        with self._transaction() as cursor:
            admitted, owner, raw = self._admitted(cursor, eid)
            _outcome_for_alert(outcome, admitted.alert)
            if owner is None or str(owner).lower() != token:
                raise ValueError("Different execution owner.")
            if raw is not None:
                if _outcome_for_alert(_decode(raw), admitted.alert) != outcome:
                    raise ValueError("A different outcome is already recorded.")
                return
            encoded = json.dumps(outcome, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            cursor.execute(_FINISH, {"execution": eid, "token": token, "outcome": encoded})
            receipt = cursor.fetchone()
            if receipt is None or receipt[0] != eid:
                raise RuntimeError("Unable to confirm outcome ownership.")
