variable "installation_release" {
  type = object({
    container_name = string
    repository     = string
    source         = object({ digest = string, manifest_sha256 = string })
    target         = object({ digest = string, manifest_sha256 = string })
  })
  nullable = false
}

module "promocion_e4" {
  source         = "./modules/promocion_e4"
  container_name = var.installation_release.container_name
  repository     = var.installation_release.repository
  job_body_json  = file("${path.module}/job-body.json")
  transition = {
    source = merge(var.installation_release.source, { manifest_base64 = filebase64("${path.module}/source-release.json") })
    target = merge(var.installation_release.target, { manifest_base64 = filebase64("${path.module}/target-release.json") })
  }
}
