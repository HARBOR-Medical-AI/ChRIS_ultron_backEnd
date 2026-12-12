from django.test import SimpleTestCase

from users.spectacular_hooks import users_get_username


def schema(user):
    """Return an OpenAPI result whose User schema is the given one."""
    return {"components": {"schemas": {"User": user}}}


class UsersGetUsernameTests(SimpleTestCase):
    def test_the_username_becomes_required_and_read_only(self):
        user = {"type": "object", "properties": {"username": {}}, "required": []}

        users_get_username(schema(user))

        self.assertEqual(user["properties"]["username"], {"readOnly": True})
        self.assertEqual(user["required"], ["username"])

    def test_a_user_schema_of_another_shape_is_refused(self):
        for user in (
            {"type": "array", "properties": {"username": {}}, "required": []},
            {"type": "object", "properties": {}, "required": []},
        ):
            with self.subTest(user=user), self.assertRaises(ValueError):
                users_get_username(schema(user))
