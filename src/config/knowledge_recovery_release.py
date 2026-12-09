"""An installation-owned, hash-pinned release pairing for one classified checkpoint."""
from dataclasses import dataclass, fields, replace
from hashlib import sha256
import json
from pathlib import Path

from src.config.release_identity import unique_object
from src.persistence.azure_sql.knowledge_recovery_store import KnowledgeRecoveryOrigin
from src.runtime.execution_affinity import ExecutionAffinity, require_digest, require_identifier


@dataclass(frozen=True)
class KnowledgeRecoveryBinding:
    admitted: ExecutionAffinity
    executor_affinity_sha256: str
    execution_id: str
    owner_sha256: str
    origin: KnowledgeRecoveryOrigin

    @classmethod
    def load(cls, path, digest):
        require_digest(digest, "recovery binding")
        with Path(path).open("rb") as source:
            raw = source.read(65537)
        if len(raw) > 65536 or sha256(raw).hexdigest() != digest:
            raise ValueError("Recovery binding digest mismatch.")
        doc = json.loads(raw, object_pairs_hook=unique_object)
        if (type(doc) is not dict or doc.pop("schema_version", None) != "knowledge-recovery-release-v1"
                or set(doc) != {f.name for f in fields(cls)}):
            raise ValueError("Invalid recovery binding.")
        return cls(**{**doc, "admitted": ExecutionAffinity.from_document(doc["admitted"]),
                      "origin": KnowledgeRecoveryOrigin(**doc["origin"])})

    def __post_init__(self):
        if type(self.admitted) is not ExecutionAffinity or type(self.origin) is not KnowledgeRecoveryOrigin:
            raise TypeError("Invalid admitted affinity or recovery origin.")
        require_digest(self.executor_affinity_sha256, "executor affinity")
        require_digest(self.owner_sha256, "original owner")
        require_identifier(self.execution_id, "execution_id")

    def verify_executor(self, executor):
        if (type(executor) is not ExecutionAffinity or executor.fingerprint != self.executor_affinity_sha256
                or replace(self.admitted, release=executor.release) != executor
                or self.admitted.release.environment_sha256 != executor.release.environment_sha256
                or self.admitted.release.source_sha256 == executor.release.source_sha256
                or self.admitted.release.release_id == executor.release.release_id):
            raise ValueError("Executor is outside the approved release pairing.")

    def verify_origin(self, execution_id, origin):
        if execution_id != self.execution_id or origin != self.origin:
            raise ValueError("Recovery request is outside the approved checkpoint.")

    def verify_owner(self, execution_id, owner):
        if (execution_id != self.execution_id or owner is None
                or sha256(str(owner).lower().encode("ascii")).hexdigest() != self.owner_sha256):
            raise ValueError("Recovery admission owner differs from the binding.")
