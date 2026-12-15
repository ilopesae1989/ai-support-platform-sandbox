locals {
  cuerpo_desplegado = jsondecode(file("${path.module}/cuerpo-desplegado.json"))
  contenedor_actual = one(local.cuerpo_desplegado.properties.template.containers)
  imagen_propuesta  = trimspace(file("${path.module}/imagen-propuesta.txt"))
  release_base64    = filebase64("${path.module}/release.json")
  release_sha256    = filesha256("${path.module}/release.json")

  valores_release = {
    E3_RELEASE_BASE64      = local.release_base64
    RUNTIME_RELEASE_SHA256 = local.release_sha256
  }
  contenedor_propuesto = merge(local.contenedor_actual, {
    image = local.imagen_propuesta
    env = [for variable in local.contenedor_actual.env :
      contains(keys(local.valores_release), variable.name)
      ? merge(variable, { value = local.valores_release[variable.name] })
      : variable
    ]
  })
  cuerpo_propuesto = merge(local.cuerpo_desplegado, {
    properties = merge(local.cuerpo_desplegado.properties, {
      template = merge(local.cuerpo_desplegado.properties.template, {
        containers = [local.contenedor_propuesto]
      })
    })
  })
}
