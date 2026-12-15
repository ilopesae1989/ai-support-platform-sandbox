# E3 Job release promotion

Run from the checkout with Python 3 to assemble a new private Terraform root for the existing E3 consumer. Use a destination outside the repository. File paths in the installation profile resolve relative to the profile.

```sh
python platform/container-apps/promotions/e3_job_release_v1/prepare_root.py --installation /private/profile.json --destination /private/revision
```

The profile supplies the following inputs.

| Field | Source |
|---|---|
| `terraform_dir` | Existing E3 promotion root with `terraform.tf`, `provider.tf`, `backend.tf.json`, `.terraform.lock.hcl`, `plantilla.tf` and `consumidor.tf.json`. |
| `job_body_file` | Reviewed JSON body for this installation, including the container and its environment. |
| `identity_settings` | Array of `identity` and `lifecycle` pairs in the exact representation observed by the provider for this Job and checked against ARM. Membership and lifecycles must match the input body. |
| `container_name`, `repository` | Existing single E3 container and its registry/repository path. |
| `source`, `target` | Each has an OCI `digest` beginning with `sha256:`, a `manifest_file` and its lowercase hexadecimal `manifest_sha256`. |

The generated root preserves the Job's address and passes its body through the shared release module. The module recognizes either end of the reviewed transition, so the same input can be used after promotion. Keep the profile, generated root, plans and state in the installation's private workspace. Review a plan against the installation backend before promotion.
