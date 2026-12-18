package after_resolution

import rego.v1

# input.registry holds only the definitions of this registry, not its dependencies.
# Weaver accepts a local attribute with the key of an upstream one, and the local
# copy then shadows it in every registry that depends on this one.

deny contains finding if {
	some attr in input.registry.attributes
	not startswith(attr.key, "agentevals.")
	finding := {
		"id": "agentevals_owned_namespace",
		"context": {"attribute": attr.key},
		"message": sprintf("Attribute '%s' is defined by agentevals but is not in the agentevals. namespace. Reference the upstream attribute instead.", [attr.key]),
		"level": "violation",
	}
}
