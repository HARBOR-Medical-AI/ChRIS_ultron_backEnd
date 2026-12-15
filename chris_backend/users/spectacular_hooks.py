def users_get_username(result, **_kwargs):
    """Mutate the OpenAPI schema to mark ``username`` as required and readOnly."""
    user = result["components"]["schemas"]["User"]
    if user["type"] != "object" or "username" not in user["properties"]:
        raise ValueError("the User schema is not an object with a username")

    user["properties"]["username"]["readOnly"] = True
    if "username" not in user["required"]:
        user["required"].append("username")
    return result
