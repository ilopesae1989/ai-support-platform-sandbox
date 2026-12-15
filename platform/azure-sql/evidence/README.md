# Verify E3 SQL evidence for one installation

Run the following command using Python 3.11 or later. It reads local files and writes the result to standard output. Exit code 1 indicates that a custody or content check failed.

```sh
python platform/azure-sql/evidence/verify_installation.py --anchors /private/custody/installation.json --evidence /private/evidence
```

Obtain the anchors independently from the installation's trusted release and receipt custodian. Recomputing expected hashes from the evidence under review would allow replacement of the evidence together with its anchors. Authentication and distribution of the custody record are the caller's responsibility. Keep anchors, receipts and the resulting report in the installation's private workspace.

| Anchor field | Contents |
| --- | --- |
| `schema_version` | `e3-sql-custody-v1` |
| `target` | Installation ID, database resource ID, Job resource ID, runtime and migration client IDs, and digest-pinned migration image, under the field names used by the Terraform manifests and the example in the test. |
| `manifests` | SHA-256 per Terraform output value for `migration_manifest`, `runtime_access` and `selector_receipt_manifest`. Hash the UTF-8 bytes of sorted-key compact JSON with ASCII escaping. |
| `receipts.recovery` | Original file SHA-256 for each of `instalacion`, `medicion`, `ensayo` and `promocion`. |
| `receipts.selector` | Original file SHA-256 for each of `reversion`, `delegacion`, `plan` and `medicion`. |
| `selector_attestation` | SHA-256 of the selector promotion receipt in `promotion` and of the runtime probe package in `probe`. The runtime measurement references these hashes. |

Save the three reviewed Terraform output values as JSON objects named after their output keys at the root of the evidence directory. Save each original receipt under its family and role, e.g. `selector/medicion.json`. Preserve the original bytes, including newlines. Installation-specific adapters may assemble this input from existing archives.

Both selector rehearsals must record matching before and after snapshots. In each snapshot, `catalogo` must identify the existing parent object and runtime principal by positive integer IDs (`objeto_padre` and `principal_runtime`) and record the absence of the selector table (`objeto_destino` is null). The verifier compares the entire snapshots, including the JSON types of nested values.

The command checks the two distinct SQL migrations against one installation, verifies the receipt hashes and follows the recorded links through the access rehearsal, promotion and independent runtime measurement. Its selector promotion result is explicitly attributed to the runtime probe. Current Azure state, a new SQL transaction, binaries referenced by a receipt, and an independent inspection of the original selector promotion require separate evidence. The repeatable offline test in `tests/platform/test_sql_installation_evidence.py` constructs and checks two synthetic installations.
