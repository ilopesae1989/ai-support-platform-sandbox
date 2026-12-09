terraform {
  required_version = ">= 1.5, < 2.0"
}

variable "installation_id" {
  type     = string
  nullable = false
  validation {
    condition     = can(regex("^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$", var.installation_id))
    error_message = "Supply an installation ID."
  }
}

variable "database_resource_id" {
  type     = string
  nullable = false
  validation {
    condition     = can(regex("(?i)^/subscriptions/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/resourcegroups/[^/]+/providers/microsoft[.]sql/servers/[^/]+/databases/[^/]+$", var.database_resource_id))
    error_message = "Supply the full Azure SQL Database resource ID."
  }
}

locals {
  sql_sha256 = filesha256("${path.module}/../../candidates/e3_knowledge_recovery_v1.sql")
  module_sql = templatefile("${path.module}/modulo.sql.tftpl", { ddl = file("${path.module}/../../candidates/e3_knowledge_recovery_v1.sql") })
}

variable "job_resource_id" {
  type     = string
  nullable = false
  validation {
    condition     = can(regex("(?i)^/subscriptions/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/resourcegroups/[^/]+/providers/microsoft[.]app/jobs/[^/]+$", var.job_resource_id))
    error_message = "Supply the full migration Job resource ID."
  }
}

variable "migration_client_id" {
  type     = string
  nullable = false
  validation {
    condition     = can(regex("(?i)^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", var.migration_client_id))
    error_message = "Supply the client ID of the migration managed identity."
  }
}

variable "image" {
  type     = string
  nullable = false
  validation {
    condition     = can(regex("^[^@ ]+/[^@ ]+@sha256:[0-9a-f]{64}$", var.image))
    error_message = "Supply a registry image reference pinned by SHA-256 digest."
  }
}

output "migration_manifest" {
  description = "Versioned SQL artifact and installation target consumed by the SQL migration job."
  value = {
    installation_id      = var.installation_id
    database_resource_id = var.database_resource_id
    migration_id         = "e3_knowledge_recovery_v1"
    table                = "dbo.e3_knowledge_recoveries"
    ddl_sha256           = local.sql_sha256
    job_resource_id      = var.job_resource_id
    migration_client_id  = var.migration_client_id
    image                = var.image
    module_sha256        = sha256(local.module_sql)
    policy_sha256        = filesha256("${path.module}/delegacion.json")
    runner_sha256        = filesha256("${path.module}/aplicar.py")
    source_commit        = "d99adce16d7261f648dcaf72b78d0de4f091f41d"
  }
  precondition {
    condition     = sha256(local.module_sql) == "460c77742a4d031b14904c7f8c669e03d2d7aa52d5812f1990346d32d9797317" && local.sql_sha256 == "edfa388efe5ddcc9145a1ed9fe05b072fdabbc1fc4cb956b07280c28ba1bec73"
    error_message = "The versioned migration content has changed."
  }
}
