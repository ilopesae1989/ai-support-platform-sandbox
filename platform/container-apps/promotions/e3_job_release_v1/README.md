# E3 Job release promotion

Run from the checkout with Python 3 to assemble a new private Terraform root for the existing E3 consumer. Use a destination outside the repository. File paths in the installation profile resolve relative to the profile.

```sh
python platform/container-apps/promotions/e3_job_release_v1/prepare_root.py --installation /private/profile.json --destination /private/revision
```

The preparer accepts the reviewed legacy template in `legacy/plantilla.tf` (LF or CRLF). It stops if the installation has different declarations. It validates both exact release files before publishing the root and rejects destinations inside Git worktrees.

The profile supplies the following inputs.

| Field | Source |
|---|---|
| `terraform_dir` | Existing E3 promotion root with `terraform.tf`, `provider.tf`, `backend.tf.json`, `.terraform.lock.hcl`, `plantilla.tf` and `consumidor.tf.json`. |
| `job_body_file` | Reviewed JSON body for this installation, including the container and its environment. |
| `identity_settings` | Array of `identity` and `lifecycle` pairs in the exact representation observed by the provider for this Job and checked against ARM. Membership and lifecycles must match the input body. |
| `container_name`, `repository` | Existing single E3 container and its registry/repository path. |
| `source`, `target` | Each has an OCI `digest` beginning with `sha256:`, a `manifest_file` and its lowercase hexadecimal `manifest_sha256`. |

The generated root preserves the Job's address and passes its body through the shared release module. The module recognizes either end of the reviewed transition, so the same input can be used after promotion. Keep the profile, generated root, plans and state in the installation's private workspace. On a shared backend this is a partial root for `azapi_resource.consumidor_e3`. A full plan from this root can propose deletion of unrelated resources. Use the complete owning configuration for routine installation-wide plans.

For this Job-only transition, initialize the generated root with the installation's existing locked providers and backend. From that directory, save a targeted plan and inspect its scope:

```sh
terraform plan -target=azapi_resource.consumidor_e3 -out=job.tfplan
python /path/to/checkout/platform/container-apps/promotions/e3_job_release_v1/verify_plan.py job.tfplan
```

The check reads the binary plan, reports its SHA-256, and accepts a single existing Job with a no-op or in-place update. Review the Job ID, its before/after attributes, the OCI digest and release hashes against the installation evidence before using that exact plan. A no-op needs no apply. Keep plan output in the private workspace. [Terraform resource targeting](https://developer.hashicorp.com/terraform/cli/commands/plan#resource-targeting)
