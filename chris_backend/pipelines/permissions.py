from typing import override

from rest_framework import permissions


class IsChrisOrOwnerOrNotLockedReadOnly(permissions.BasePermission):
    """Custom permission to only let a pipeline's owner or superuser 'chris' edit it.

    Other users get read-only access, and only while the pipeline is not locked.
    """

    @override
    def has_object_permission(self, request, view, obj):
        pipeline = obj.pipeline if hasattr(obj, "pipeline") else obj

        if (request.method in permissions.SAFE_METHODS) and not pipeline.locked:
            # Read permissions are allowed to any user if object is not locked
            return True

        # superuser 'chris' and owner always have read/write access
        return (request.user == pipeline.owner) or (request.user.username == "chris")


class IsChrisOrOwnerAndLockedOrNotLockedReadOnly(permissions.BasePermission):
    """Custom permission for an object of a pipeline that may be locked.

    Superuser chris can always read and write the object. While the pipeline is
    locked, its owner can too and other users get no access. While it is unlocked,
    everyone but chris can only read the object.
    """

    @override
    def has_object_permission(self, request, view, obj):
        pipeline = (
            obj.plugin_piping.pipeline
            if hasattr(obj, "plugin_piping")
            else obj.pipeline
        )

        if request.user.username == "chris":
            # superuser 'chris' always has read/write access
            return True

        if pipeline.locked:
            # owner has read/write access
            return request.user == pipeline.owner

        # only allow read access (GET, HEAD or OPTIONS requests.)
        return request.method in permissions.SAFE_METHODS
