"""Single-transaction claim for a verified Knowledge recovery.

The caller locks and validates the admission in the same SQL transaction.
Only commit success permits delivery of the returned reserved receipt.
"""
from dataclasses import dataclass
from hashlib import sha256
from uuid import uuid4


@dataclass(frozen=True)
class KnowledgeRecoveryReceipt:
    state: str
    recovery_attempt_id: str | None = None
    client_request_id: str | None = None


_READ = """
SELECT original_attempt_id, checkpoint_id, checkpoint_sha256, graph_sha256, prompt_sha256,
       affinity_sha256, owner_sha256, recovery_attempt_id, client_request_id
FROM dbo.e3_knowledge_recoveries WITH (UPDLOCK,HOLDLOCK) WHERE execution_id=%(execution)s
"""
_INSERT = """
INSERT INTO dbo.e3_knowledge_recoveries
(execution_id,original_attempt_id,original_role,original_phase,checkpoint_id,checkpoint_sha256,
 graph_sha256,prompt_sha256,affinity_sha256,owner_sha256,recovery_attempt_id,client_request_id)
VALUES (%(execution)s,%(original_attempt_id)s,'knowledge','salida_agente',%(checkpoint_id)s,
        %(checkpoint_sha256)s,%(graph_sha256)s,%(prompt_sha256)s,%(affinity)s,%(owner)s,
        %(attempt)s,%(client)s)
"""


def access_claim(cursor, execution_id, origin, affinity, owner, verify_origin, *, reserve):
    owner_hash = sha256(owner.encode("ascii")).hexdigest()
    cursor.execute(_READ, {"execution":execution_id})
    row = cursor.fetchone()
    if row:
        if ((str(row[0]).lower(), *row[1:7]) !=
                (origin.original_attempt_id, origin.checkpoint_id, origin.checkpoint_sha256,
                 origin.graph_sha256, origin.prompt_sha256, affinity, owner_hash)):
            raise ValueError("A different recovery origin is recorded.")
        # A recorded start outcome alone does not establish which request produced it.
        return KnowledgeRecoveryReceipt("reconcile", str(row[7]).lower(), str(row[8]).lower())
    verify_origin()
    if not reserve:
        return KnowledgeRecoveryReceipt("available")
    attempt, client = str(uuid4()), str(uuid4())
    cursor.execute(_INSERT, dict(execution=execution_id,original_attempt_id=origin.original_attempt_id,
                  checkpoint_id=origin.checkpoint_id,checkpoint_sha256=origin.checkpoint_sha256,
                  graph_sha256=origin.graph_sha256,prompt_sha256=origin.prompt_sha256,
                  affinity=affinity,owner=owner_hash,attempt=attempt,client=client))
    return KnowledgeRecoveryReceipt("reserved", attempt, client)
