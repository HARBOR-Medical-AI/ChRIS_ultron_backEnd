from typing import override

from rest_framework import permissions


class IsOwnerOrChrisOrCanWriteOrCanReadOnlyOrPublicReadOnly(permissions.BasePermission):
    """Let only chris, the owner and users with write permission change an object.

    Users with read permission may read it, and so may anyone when it is public.
    """

    @override
    def has_object_permission(self, request, view, obj):
        user = request.user

        if obj.owner == user or user.username == "chris":
            return True

        if request.method in permissions.SAFE_METHODS:
            if obj.public:
                return True
            return user.is_authenticated and obj.has_user_permission(user)

        return user.is_authenticated and obj.has_user_permission(user, "w")


class IsOwnerOrChrisOrHasAnyPermissionReadOnly(permissions.BasePermission):
    """Custom permission to let only superuser 'chris' and the owner modify an object.

    Read-only access is allowed to other users that have been granted any permission.
    """

    @override
    def has_object_permission(self, request, view, obj):
        user = request.user

        if obj.owner == user or user.username == "chris":
            return True

        return request.method in permissions.SAFE_METHODS and obj.has_user_permission(
            user
        )


class IsFolderOwnerOrChrisOrHasAnyFolderPermissionReadOnly(permissions.BasePermission):
    """Let only chris and the folder's owner change an object of the folder.

    Users with any permission on the folder may read the object.
    """

    @override
    def has_object_permission(self, request, view, obj):
        user = request.user

        if obj.folder.owner == user or user.username == "chris":
            return True

        return (
            request.method in permissions.SAFE_METHODS
            and obj.folder.has_user_permission(user)
        )


class IsFileOwnerOrChrisOrHasAnyFilePermissionReadOnly(permissions.BasePermission):
    """Let only chris and the file's owner change an object of the file.

    Users with any permission on the file may read the object.
    """

    @override
    def has_object_permission(self, request, view, obj):
        user = request.user

        if obj.file.owner == user or user.username == "chris":
            return True

        return (
            request.method in permissions.SAFE_METHODS
            and obj.file.has_user_permission(user)
        )


class IsLinkFileOwnerOrChrisOrHasAnyLinkFilePermissionReadOnly(
    permissions.BasePermission
):
    """Let only chris and the link file's owner change an object of the link file.

    Users with any permission on the link file may read the object.
    """

    @override
    def has_object_permission(self, request, view, obj):
        user = request.user

        if obj.link_file.owner == user or user.username == "chris":
            return True

        return (
            request.method in permissions.SAFE_METHODS
            and obj.link_file.has_user_permission(user)
        )
