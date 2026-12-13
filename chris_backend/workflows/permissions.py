from typing import override

from rest_framework import permissions


class IsOwnerOrChrisOrReadOnly(permissions.BasePermission):
    """Custom permission to only let an object's owner or superuser 'chris' edit it.

    Other users get read-only access.
    """

    @override
    def has_object_permission(self, request, view, obj):
        # Read permissions are allowed to any request,
        # so we'll always allow GET, HEAD or OPTIONS requests.
        if request.method in permissions.SAFE_METHODS:
            return True

        # Write permissions are only allowed to the owner and superuser 'chris'.
        return (request.user == obj.owner) or (request.user.username == "chris")
