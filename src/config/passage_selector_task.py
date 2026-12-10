"""One exact documentary review, bound to an installation-owned selector profile."""
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
from uuid import UUID

from src.agents.passage_selector import SelectorBinding
from src.config.release_identity import unique_object
from src.runtime.execution_affinity import canonical_digest, require_digest, require_identifier


PROFILE_HASH_KEY = "PASSAGE_SELECTOR_PROFILE_SHA256"


@dataclass(frozen=True)
class PassageSelectorTask:
    installation_id: str
    affinity_sha256: str
    agent_name: str
    documentary_version: str
    execution_id: str
    binding: SelectorBinding

    @classmethod
    def load(cls, path, task_sha256, profile_sha256):
        require_digest(task_sha256, "selector task")
        require_digest(profile_sha256, "installed selector profile")
        with Path(path).open("rb") as stream:
            raw = stream.read(16385)
        if len(raw) > 16384 or sha256(raw).hexdigest() != task_sha256:
            raise ValueError("Selector task digest mismatch.")
        doc = json.loads(raw, object_pairs_hook=unique_object)
        if (type(doc) is not dict or set(doc) != {"schema_version", "profile", "request"}
                or doc["schema_version"] != "passage-selector-task-v1"):
            raise ValueError("Invalid selector task.")
        profile, request = doc["profile"], doc["request"]
        if (type(profile) is not dict or set(profile) != {"installation_id", "affinity_sha256", "agent_name",
                "documentary_version", "selector_version", "definition_sha256"}
                or canonical_digest(profile) != profile_sha256):
            raise ValueError("Selector profile differs from the installation.")
        if type(request) is not dict or set(request) != {"execution_id", "request_id", "map_sha256", "input_sha256"}:
            raise ValueError("Invalid selector request.")
        for field in ("documentary_version", "selector_version"):
            if type(profile[field]) is not str or not re.fullmatch(r"[1-9][0-9]{0,15}", profile[field]):
                raise ValueError("Expected an explicit agent version.")
        rid = require_identifier(request["request_id"], "request_id")
        if str(UUID(rid)) != rid:
            raise ValueError("Expected a canonical request UUID.")
        return cls(require_identifier(profile["installation_id"], "installation_id"),
                   require_digest(profile["affinity_sha256"], "affinity_sha256"),
                   require_identifier(profile["agent_name"], "agent_name"), profile["documentary_version"],
                   require_identifier(request["execution_id"], "execution_id"),
                   SelectorBinding(rid, require_digest(request["map_sha256"], "map_sha256"),
                                   require_digest(request["input_sha256"], "input_sha256"),
                                   require_digest(profile["definition_sha256"], "definition_sha256"),
                                   profile["selector_version"]))
