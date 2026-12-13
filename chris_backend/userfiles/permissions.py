from typing import override

from rest_framework import permissions


class IsOwnerOrChris(permissions.BasePermission):
    """Let only the object's owner and the superuser 'chris' read or change it."""

    @override
    def has_object_permission(self, request, view, obj):
        # Read and write permissions are only allowed to
        # the owner and superuser 'chris'.
        if hasattr(obj.owner, "all"):
            return (request.user in obj.owner.all()) or (
                request.user.username == "chris"
            )
        return (obj.owner == request.user) or (request.user.username == "chris")
