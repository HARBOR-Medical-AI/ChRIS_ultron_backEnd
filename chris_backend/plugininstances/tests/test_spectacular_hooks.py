from django.test import SimpleTestCase

from plugininstances.spectacular_hooks import (
    additionalproperties_for_plugins_instances_create as hook,
)


def schema(request):
    """Return an OpenAPI result whose PluginInstanceRequest schema is the given one."""
    return {"components": {"schemas": {"PluginInstanceRequest": request}}}


class AdditionalPropertiesHookTests(SimpleTestCase):
    def test_the_request_takes_any_parameter_and_a_previous_id(self):
        request = {"type": "object", "properties": {}}

        hook(schema(request))

        self.assertEqual(request["additionalProperties"], {})
        self.assertEqual(request["properties"]["previous_id"]["minimum"], 1)

    def test_a_schema_without_the_request_is_left_alone(self):
        result = {"components": {"schemas": {}}}

        self.assertIs(hook(result), result)
        self.assertEqual(result, {"components": {"schemas": {}}})

    def test_a_request_of_another_shape_is_refused(self):
        with self.assertRaises(ValueError):
            hook(schema({"type": "array", "properties": {}}))
