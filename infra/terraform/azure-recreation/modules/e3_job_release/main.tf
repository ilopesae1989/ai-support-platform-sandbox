terraform {
  required_version = ">= 1.9.6, < 2.0"
}

variable "job_body_json" {
  description = "Existing Microsoft.App/jobs body for the installation's single-container E3 consumer."
  type        = string
  nullable    = false
}

variable "container_name" {
  type     = string
  nullable = false
}

variable "repository" {
  description = "Registry host and OCI repository path for this installation, without a tag or digest."
  type        = string
  nullable    = false
  validation {
    condition     = can(regex("^[A-Za-z0-9.-]+(:[0-9]+)?/[a-z0-9._/-]+$", var.repository))
    error_message = "Supply a registry and repository path."
  }
}

variable "transition" {
  description = "Source and target artifacts approved by the caller. The manifest is the exact UTF-8 product release file in Base64."
  type = object({
    source = object({ digest = string, manifest_base64 = string, manifest_sha256 = string })
    target = object({ digest = string, manifest_base64 = string, manifest_sha256 = string })
  })
  nullable = false
  validation {
    condition = try(alltrue([for r in [var.transition.source, var.transition.target] : (
      can(regex("^sha256:[0-9a-f]{64}$", r.digest)) &&
      sha256(base64decode(r.manifest_base64)) == r.manifest_sha256 &&
      base64encode(base64decode(r.manifest_base64)) == r.manifest_base64 &&
      jsondecode(base64decode(r.manifest_base64)).schema_version == "product-release-v1" &&
      # Every allowed key and value is a string without colons. Each extra member
      # adds a separator even if jsondecode collapses a duplicate key.
      length(regexall(":", base64decode(r.manifest_base64))) == 4 &&
      length(r.manifest_base64) / 4 * 3 - length(regexall("=", r.manifest_base64)) <= 65536 &&
      length(keys(jsondecode(base64decode(r.manifest_base64)))) == 4 &&
      jsondecode(base64decode(r.manifest_base64)).release_id == tostring(jsondecode(base64decode(r.manifest_base64)).release_id) &&
      can(regex("^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$", jsondecode(base64decode(r.manifest_base64)).release_id)) &&
      !contains(["latest", "default"], lower(jsondecode(base64decode(r.manifest_base64)).release_id)) &&
      jsondecode(base64decode(r.manifest_base64)).source_sha256 == tostring(jsondecode(base64decode(r.manifest_base64)).source_sha256) &&
      can(regex("^[0-9a-f]{64}$", jsondecode(base64decode(r.manifest_base64)).source_sha256)) &&
      jsondecode(base64decode(r.manifest_base64)).environment_sha256 == tostring(jsondecode(base64decode(r.manifest_base64)).environment_sha256) &&
      can(regex("^[0-9a-f]{64}$", jsondecode(base64decode(r.manifest_base64)).environment_sha256))
    )]), false)
    error_message = "Each OCI digest and exact manifest must match its declared release fingerprints."
  }
}

locals {
  body      = jsondecode(var.job_body_json)
  container = one(local.body.properties.template.containers)
  target    = var.transition.target
  release_values = {
    E3_RELEASE_BASE64      = local.target.manifest_base64
    RUNTIME_RELEASE_SHA256 = local.target.manifest_sha256
  }
  # Compare the image and both variables together before adopting any new release.
  current_release = {
    for k in keys(local.release_values) : k => [
      for e in local.container.env : e if e.name == k
    ]
  }
  known_release = try(anytrue([for r in [var.transition.source, local.target] : (
    local.container.image == "${var.repository}@${r.digest}" &&
    one(local.current_release.E3_RELEASE_BASE64).value == r.manifest_base64 &&
    one(local.current_release.RUNTIME_RELEASE_SHA256).value == r.manifest_sha256
  )]), false)
  promoted = merge(local.container, {
    image = "${var.repository}@${local.target.digest}"
    env = [for e in local.container.env :
      contains(keys(local.release_values), e.name) ? merge(e, { value = local.release_values[e.name] }) : e
    ]
  })
  result = merge(local.body, {
    properties = merge(local.body.properties, {
      template = merge(local.body.properties.template, { containers = [local.promoted] })
    })
  })
}

output "body" {
  value = local.result
  precondition {
    condition = try(local.container.name == var.container_name && alltrue([
      for rows in values(local.current_release) :
      length(rows) == 1 && try(one(rows).secretRef, null) == null
    ]), false)
    error_message = "Expected the named E3 container and exactly one inline value for each release variable."
  }
  precondition {
    condition     = local.known_release
    error_message = "The current image and manifest do not match one approved release for this repository."
  }
}
