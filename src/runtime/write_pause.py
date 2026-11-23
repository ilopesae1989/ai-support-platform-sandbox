"""Private observation of an approved VM Start pause. Contains no right to resume."""
from dataclasses import asdict, dataclass
from datetime import datetime
import hashlib
import json
import re

from src.runtime.execution_affinity import require_digest, require_identifier


@dataclass(frozen=True, kw_only=True)
class WritePause:
    installation_id: str
    release_id: str
    affinity_sha256: str
    execution_id: str
    operation_id: str
    approval_id: str
    procedure_id: str
    step_id: str
    binding_sha256: str
    trusted_scope: str
    agent_name: str
    agent_version: str
    server_label: str
    pause_response_id: str
    mcp_request_id: str
    arguments_hmac: str
    fingerprint_key_ref: str
    revision_hmac: str
    image_hmac: str
    observed_at: str
    schema: str = "admitted-vm-start-pause-v1"
    capability: str = "azure.vm.start"
    tool: str = "compute_vm_power-state"

    def __post_init__(self):
        if (self.schema, self.capability, self.tool) != (
                "admitted-vm-start-pause-v1", "azure.vm.start", "compute_vm_power-state"):
            raise ValueError("Unexpected WRITE pause contract.")
        for field, value in asdict(self).items():
            if type(value) is not str or not value or value != value.strip() or len(value) > 512:
                raise ValueError(f"Invalid WRITE pause field {field}.")
        for field in ("installation_id", "release_id", "execution_id"):
            require_identifier(getattr(self, field), field)
        for field in ("binding_sha256", "affinity_sha256", "fingerprint_key_ref"):
            require_digest(getattr(self, field), field)
        for value in (self.pause_response_id, self.mcp_request_id):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", value):
                raise ValueError("Invalid native pause identifier.")
        if not all(re.fullmatch(r"hmac:[0-9a-f]{64}", value) for value in (
                self.arguments_hmac, self.revision_hmac, self.image_hmac)):
            raise ValueError("Invalid WRITE pause fingerprint.")
        if datetime.fromisoformat(self.observed_at).utcoffset() is None:
            raise ValueError("Expected an offset-aware observation.")

    def encode(self):
        return json.dumps(asdict(self), sort_keys=True, ensure_ascii=True, separators=(",", ":"))

    @classmethod
    def decode(cls, raw, digest):
        if type(raw) is not str or len(raw) > 16384 or hashlib.sha256(raw.encode()).hexdigest() != digest:
            raise ValueError("WRITE pause integrity check failed.")
        pause = cls(**json.loads(raw))
        if pause.encode() != raw:
            raise ValueError("Noncanonical WRITE pause.")
        return pause
