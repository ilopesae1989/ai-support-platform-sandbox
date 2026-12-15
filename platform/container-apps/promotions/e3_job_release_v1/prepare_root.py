"""Build the E3 promotion root from an installation profile and its existing Job declaration."""
import argparse
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sys
import tempfile

HERE = Path(__file__).resolve().parent
CHECKOUT = HERE.parents[3]
sys.path.insert(0, str(CHECKOUT))
from src.runtime.execution_affinity import ProductReleaseIdentity

MODULE = CHECKOUT / "infra/terraform/azure-recreation/modules/e3_job_release/main.tf"
CONFIG = ("terraform.tf", "provider.tf", "backend.tf.json", ".terraform.lock.hcl")
JOB_FILE = "consumidor.tf.json"
LIFECYCLES = {"All", "Init", "Main", "None"}


def identity_policy(rows):
    if not isinstance(rows, list):
        raise ValueError("identity_settings must be a list")
    result = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"identity", "lifecycle"}:
            raise ValueError("Expected identity and lifecycle for each entry")
        identity = row["identity"]
        if not isinstance(identity, str) or not identity.isascii() or not identity.strip():
            raise ValueError("Expected a non-empty identity")
        key = identity.lower()
        if key in result or row["lifecycle"] not in LIFECYCLES:
            raise ValueError("Duplicate identity or unsupported lifecycle")
        result[key] = row["lifecycle"]
    return result


def aligned_body(body, observed):
    config = body["properties"]["configuration"]
    if identity_policy(config.get("identitySettings", [])) != identity_policy(observed):
        raise ValueError("Identity membership or lifecycle differs from the installation body")
    result = deepcopy(body)
    if "identitySettings" in config:
        result["properties"]["configuration"]["identitySettings"] = observed
    return result


def bind_job(declaration):
    resources = declaration.get("resource", {})
    if set(declaration) != {"resource"} or set(resources) != {"azapi_resource"} or set(resources["azapi_resource"]) != {"consumidor_e3"}:
        raise ValueError("Expected the existing root resource azapi_resource.consumidor_e3")
    result = deepcopy(declaration)
    job = result["resource"]["azapi_resource"]["consumidor_e3"]
    if job.get("type") != "Microsoft.App/jobs@2025-07-01" or job.get("body") not in (
        "${local.cuerpo_propuesto}", "${module.promocion_e4.body}"
    ):
        raise ValueError("Unexpected Job API or body binding")
    job["body"] = "${module.promocion_e4.body}"
    return result


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def unique_members(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate release manifest member")
        result[key] = value
    return result


def read_manifest(path, expected_hash):
    with path.open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536 or sha256(raw).hexdigest() != expected_hash:
        raise ValueError("Release manifest exceeds 65536 bytes or differs from its declared digest")
    doc = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_members)
    fields = {"schema_version", "release_id", "source_sha256", "environment_sha256"}
    if not isinstance(doc, dict) or set(doc) != fields or doc.pop("schema_version") != "product-release-v1":
        raise ValueError("Unsupported release manifest schema")
    ProductReleaseIdentity(**doc)
    return raw


def prepare(profile_path, destination):
    profile_path = Path(profile_path).resolve()
    destination = Path(destination).resolve()
    if destination.is_relative_to(CHECKOUT) or any((p / ".git").exists() for p in (destination, *destination.parents)):
        raise ValueError("Choose a private destination outside the checkout")
    profile = json.loads(profile_path.read_bytes())
    inputs = profile_path.parent
    original = (inputs / profile["terraform_dir"]).resolve()
    if destination.exists() or destination == original or original in destination.parents:
        raise ValueError("Choose a new directory outside the installation root")
    active = {p.name for p in original.iterdir() if p.is_file() and
              (p.name.endswith((".tf", ".tf.json", ".auto.tfvars", ".auto.tfvars.json")) or
               p.name in ("terraform.tfvars", "terraform.tfvars.json")) and not p.name.startswith((".", "~"))}
    if active != {"terraform.tf", "provider.tf", "backend.tf.json", "plantilla.tf", JOB_FILE}:
        raise ValueError("The source root differs from the supported E3 promotion layout")
    template = (original / "plantilla.tf").read_text(encoding="utf-8")
    if template != (HERE / "legacy/plantilla.tf").read_text(encoding="utf-8"):
        raise ValueError("Unrecognized plantilla.tf; review its declarations before migration")
    body = aligned_body(json.loads((inputs / profile["job_body_file"]).read_bytes()), profile["identity_settings"])
    job = bind_job(json.loads((original / JOB_FILE).read_bytes()))
    release = {"container_name": profile["container_name"], "repository": profile["repository"]}
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        root = Path(temp) / "root"
        root.mkdir(mode=0o700)
        modules = root / "modules/promocion_e4"
        modules.mkdir(parents=True)
        for name in CONFIG:
            shutil.copyfile(original / name, root / name)
        shutil.copyfile(MODULE, modules / "main.tf")
        shutil.copyfile(HERE / "release.tf", root / "release.tf")
        write_json(root / JOB_FILE, job)
        write_json(root / "job-body.json", body)
        for role in ("source", "target"):
            artifact = profile[role]
            raw = read_manifest(inputs / artifact["manifest_file"], artifact["manifest_sha256"])
            (root / f"{role}-release.json").write_bytes(raw)
            release[role] = {key: artifact[key] for key in ("digest", "manifest_sha256")}
        write_json(root / "installation.auto.tfvars.json", {"installation_release": release})
        root.rename(destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--installation", required=True, type=Path)
    parser.add_argument("--destination", required=True, type=Path)
    args = parser.parse_args()
    prepare(args.installation, args.destination)
