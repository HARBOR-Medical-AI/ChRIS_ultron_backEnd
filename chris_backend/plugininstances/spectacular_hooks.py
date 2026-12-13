def additionalproperties_for_plugins_instances_create(result, **_kwargs):
    """Set ``additionalProperties: {}`` on the plugins_instances_create request body.

    The hook is needed because ``[POST] api/v1/plugins/N/instances/`` takes the plugin's
    parameters as arbitrary properties. drf-spectacular's ``@extend_schema`` cannot set
    ``additionalProperties``.

    :param result: an OpenAPI specification
    """
    if "PluginInstanceRequest" not in result["components"]["schemas"]:
        return result
    plugin_instance_request = result["components"]["schemas"]["PluginInstanceRequest"]
    if plugin_instance_request["type"] != "object":
        raise ValueError("the PluginInstanceRequest schema is not an object")
    plugin_instance_request["additionalProperties"] = {}
    plugin_instance_request["properties"]["previous_id"] = {
        "type": "integer",
        "minimum": 1,
        "maximum": 2147483647,
        "nullable": True,
    }
    return result
