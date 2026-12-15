from typing import override

from rest_framework import permissions


class IsOwnerOrChrisOrHasFeedPermissionReadOnlyOrPublicFeedReadOnly(
    permissions.BasePermission
):
    """Let only the owner or superuser 'chris' change an object.

    Other users may read it when its feed is public or shared with them. The object is
    a plugin instance, or one with a ``plugin_inst``.
    """

    @override
    def has_object_permission(self, request, view, obj):
        user = request.user

        if hasattr(obj, "plugin_inst"):
            obj = obj.plugin_inst

        if user.username == "chris" or user == obj.owner:
            return True

        return request.method in permissions.SAFE_METHODS and (
            obj.feed.public or obj.feed.has_user_permission(user)
        )


class IsNotDeleteFSPluginInstance(permissions.BasePermission):
    """Refuse the deletion of a plugin instance of type 'fs'."""

    @override
    def has_object_permission(self, request, view, obj):
        return request.method != "DELETE" or obj.plugin.meta.type != "fs"
