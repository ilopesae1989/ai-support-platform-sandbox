# Render the two files consumed by the existing hash-pinned procedure configuration loader.
# Each installation supplies its own catalog and immutable base manifest.
terraform {
  required_version = ">= 1.5.0"
}

variable "base_evidence_json" {
  type     = string
  nullable = false
  validation {
    condition = try(alltrue([
      for key in ["manual_passage_review", "catalog_reference_review"] :
      !contains(keys(jsondecode(var.base_evidence_json)), key)
    ]), false)
    error_message = "Supply the base evidence object. The installation selects the review policy separately."
  }
}

variable "base_manifest_json" {
  type     = string
  nullable = false
}

variable "review_manual_abstentions" {
  type     = bool
  nullable = false
  default  = false
}

variable "review_catalog_references" {
  description = "Permit a separate human review after a rejected catalog-only reference."
  type        = bool
  nullable    = false
  default     = false
}

locals {
  base_evidence  = jsondecode(var.base_evidence_json)
  base_manifest  = jsondecode(var.base_manifest_json)
  review_enabled = var.review_manual_abstentions || var.review_catalog_references
  evidence_json = local.review_enabled ? jsonencode(merge(
    local.base_evidence,
    var.review_manual_abstentions ? { manual_passage_review = "manual_abstention_v1" } : {},
    var.review_catalog_references ? { catalog_reference_review = "catalog_reference_review_v1" } : {}
  )) : var.base_evidence_json

  manifest_json = local.review_enabled ? jsonencode(merge(local.base_manifest, {
    files = merge(local.base_manifest.files, {
      evidence = merge(local.base_manifest.files.evidence, { sha256 = sha256(local.evidence_json) })
    })
  })) : var.base_manifest_json
}

output "profile" {
  description = "Publish these UTF-8 bytes under the manifest filenames and pin the manifest hash in the worker."
  value = {
    evidence_json   = local.evidence_json
    manifest_json   = local.manifest_json
    manifest_sha256 = sha256(local.manifest_json)
  }
  precondition {
    condition     = try(local.base_manifest.schema_version == "1.1" && local.base_manifest.files.evidence.sha256 == sha256(var.base_evidence_json), false)
    error_message = "The base procedure manifest must identify the supplied evidence bytes."
  }
  precondition {
    condition     = !local.review_enabled || try(anytrue([for doc in local.base_evidence.knowledge.documents : try(doc.version != null && doc.version != "" && doc.catalog_step != null, false)]), false)
    error_message = "Manual documentary review needs a versioned catalog step."
  }
}
