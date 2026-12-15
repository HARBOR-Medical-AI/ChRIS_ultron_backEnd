from unittest import mock

from django.conf import settings
from django.contrib import admin
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from users.models import UserProxy


# The pages link static files, whose manifest only collectstatic writes.
@override_settings(
    STORAGES={
        **settings.STORAGES,
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        },
    }
)
class UserProxyAdminTests(TestCase):
    """Render the admin pages of users."""

    def setUp(self):
        self.chris = User.objects.get(username="chris")
        self.client.force_login(self.chris)

    def readonly_fields(self, url):
        """Return the read-only fields an admin page shows."""
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return response.context["adminform"].readonly_fields

    def test_the_username_is_set_when_adding_a_user_and_read_only_after(self):
        change = reverse("admin:users_userproxy_change", args=[self.chris.id])
        add = reverse("admin:users_userproxy_add")

        self.assertIn("username", self.readonly_fields(change))
        self.assertNotIn("username", self.readonly_fields(add))
        self.assertIn("username", self.readonly_fields(change))

    def test_a_page_leaves_what_the_other_page_shows_alone(self):
        """Test that rendering one page does not change the other's read-only fields."""
        user_admin = admin.site.get_model_admin(UserProxy)
        change = reverse("admin:users_userproxy_change", args=[self.chris.id])
        add = reverse("admin:users_userproxy_add")

        self.readonly_fields(change)
        self.assertNotIn("username", user_admin.get_readonly_fields(mock.Mock()))
        self.readonly_fields(add)
        self.assertIn(
            "username", user_admin.get_readonly_fields(mock.Mock(), self.chris)
        )
