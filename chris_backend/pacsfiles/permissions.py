from typing import override

from rest_framework import permissions


class IsChrisOrIsPACSUserReadOnly(permissions.BasePermission):
    """Let only chris write; pacs_users members may read."""

    @override
    def has_permission(self, request, view):
        user = request.user

        if user.username == "chris":
            return True

        return (
            request.method in permissions.SAFE_METHODS
            and user.groups.filter(name="pacs_users").exists()
        )


class IsChrisOrIsPACSUserOrReadOnly(permissions.BasePermission):
    """Let only chris and pacs_users members create objects; anyone may read."""

    @override
    def has_permission(self, request, view):
        user = request.user

        if request.method in permissions.SAFE_METHODS:
            return True

        return (
            user.username == "chris" or user.groups.filter(name="pacs_users").exists()
        )


class IsChrisOrOwnerOrIsPACSUserReadOnly(permissions.BasePermission):
    """Custom permission to allow superuser 'chris' and the owner any action.

    Other users in the pacs_users group may only read.
    """

    @override
    def has_object_permission(self, request, view, obj):
        user = request.user

        if user.username == "chris" or user == obj.owner:
            return True

        return (
            request.method in permissions.SAFE_METHODS
            and user.groups.filter(name="pacs_users").exists()
        )
