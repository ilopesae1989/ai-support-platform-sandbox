"""Check the scope of a saved Job plan in its initialized private root."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import tempfile


ADDRESS = "azapi_resource.consumidor_e3"


def verify_scope(plan):
    if (plan.get("format_version", "").split(".")[0] != "1" or plan.get("errored") is not False
            or plan.get("deferred_changes") or plan.get("resource_drift")):
        raise ValueError("Expected a constructed plan with no deferred changes or drift")
    rows = plan.get("resource_changes", [])
    if len(rows) != 1 or rows[0].get("address") != ADDRESS or rows[0].get("mode") != "managed":
        raise ValueError(f"Expected exactly one managed resource at {ADDRESS}")
    row = rows[0]
    change = row["change"]
    actions = change["actions"]
    if (actions not in (["no-op"], ["update"]) or row.get("previous_address") or row.get("deposed")
            or change.get("importing") or not isinstance(change.get("before"), dict)
            or not isinstance(change.get("after"), dict)):
        raise ValueError("Expected the existing Job in place")
    if any(v["actions"] != ["no-op"] for v in plan.get("output_changes", {}).values()):
        raise ValueError("Unexpected root output change")
    if any(item.get("status") != "pass" for item in plan.get("checks", [])):
        raise ValueError("Unresolved plan check")
    return actions[0]


def verify_saved_plan(path):
    # Decode and fingerprint the same private copy even if the original is replaced.
    with tempfile.TemporaryDirectory() as temp:
        copy = Path(temp) / "job.tfplan"
        shutil.copyfile(path, copy)
        result = subprocess.run(["terraform", "show", "-json", str(copy)], check=True,
                                capture_output=True, timeout=180)
        action = verify_scope(json.loads(result.stdout))
        digest = sha256(copy.read_bytes()).hexdigest()
    return action, digest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    args = parser.parse_args()
    action, digest = verify_saved_plan(args.plan)
    print(f"{ADDRESS} {action}\nPLAN_SHA256={digest}")
