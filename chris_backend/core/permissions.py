from typing import override

from django.contrib.auth.models import User
from rest_framework import permissions
from rest_framework.exceptions import NotAuthenticated
from rest_framework.request import Request


def request_user(request: Request) -> User:
    """Return the request's user, or raise NotAuthenticated for an anonymous one."""
    user = request.user
    if not isinstance(user, User):
        raise NotAuthenticated()
    return user


class IsOwnerOrChris(permissions.BasePermission):
    """Let only the object's owner and the superuser 'chris' read or change it."""

    @override
    def has_object_permission(self, request, view, obj):
        # Access and write permissions are only allowed to the authenticated owner and
        # superuser 'chris'.
        return (obj.owner == request.user) or (request.user.username == "chris")
