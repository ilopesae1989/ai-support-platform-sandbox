terraform {
  required_version = ">= 1.5.0"
}

variable "profile" {
  description = "Installation affinity, admitted triage agent and approved selector publication."
  type = object({
    installation_id     = string
    affinity_sha256     = string
    agent_name          = string
    documentary_version = string
    selector_version    = string
    definition_sha256   = string
  })
  nullable = false
  validation {
    condition = alltrue(concat(
      [for v in [var.profile.agent_name, var.profile.installation_id] : can(regex("^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$", v)) && !contains(["default", "latest"], lower(v))],
      [for v in [var.profile.documentary_version, var.profile.selector_version] : can(regex("^[1-9][0-9]{0,15}$", v))],
      [for v in [var.profile.affinity_sha256, var.profile.definition_sha256] : can(regex("^[a-f0-9]{64}$", v))]
    ))
    error_message = "Supply exact installation and agent identifiers, numeric versions and lowercase SHA-256 values."
  }
}

variable "published_definition_sha256" {
  description = "Normalized definition digest independently read from the published selector version."
  type        = string
  nullable    = false
}

variable "request" {
  description = "The request object returned by the worker's --inspect-passage command."
  type = object({
    execution_id = string
    request_id   = string
    map_sha256   = string
    input_sha256 = string
  })
  nullable = false
  validation {
    condition = (
      can(regex("^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$", var.request.execution_id)) &&
      !contains(["default", "latest"], lower(var.request.execution_id)) &&
      can(regex("^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", var.request.request_id)) &&
      alltrue([for v in [var.request.map_sha256, var.request.input_sha256] : can(regex("^[0-9a-f]{64}$", v))])
    )
    error_message = "Supply the inspected execution, canonical request UUID, map and selector input digests."
  }
}

locals {
  task_json = jsonencode({ schema_version = "passage-selector-task-v1", profile = var.profile, request = var.request })
}

output "selector_task" {
  description = "Mount task_json as exact UTF-8 bytes and pin task_sha256 on the explicit worker invocation. Scope PASSAGE_SELECTOR_PROFILE_SHA256 to the approved installation profile."
  value = {
    task_json      = local.task_json
    task_sha256    = sha256(local.task_json)
    profile_sha256 = sha256(jsonencode(var.profile))
  }
  precondition {
    condition     = var.published_definition_sha256 == var.profile.definition_sha256
    error_message = "The approved and published selector definition digests must match."
  }
}
