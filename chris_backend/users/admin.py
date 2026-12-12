from typing import override

from django.contrib import admin
from django.contrib.auth.models import User
from django.contrib.auth.hashers import make_password

from .models import UserProxy


class UserProxyAdmin(admin.ModelAdmin):
    @override
    def get_readonly_fields(self, request, obj=None):
        """Let the username be set when adding a user, and never changed after."""
        return () if obj is None else ("username",)

    @override
    def save_model(self, request, obj, form, change):
        """Overriden to take care of the password hashing and setup groups and home folder."""
        if "password" in form.changed_data:
            obj.password = make_password(obj.password)

        super().save_model(request, obj, form, change)


admin.site.unregister(User)
admin.site.register(UserProxy, UserProxyAdmin)
