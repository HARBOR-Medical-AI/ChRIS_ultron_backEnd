from typing import override

from rest_framework import permissions


class IsChrisOrFeedOwnerOrHasFeedPermissionOrPublicFeedReadOnly(
    permissions.BasePermission
):
    """Let chris, the feed's owner and users it is shared with change a feed's object.

    The object is a note, for instance. Anyone may read it when the feed is public.
    """

    @override
    def has_object_permission(self, request, view, obj):

        if request.method in permissions.SAFE_METHODS and obj.feed.public:
            return True

        return (
            request.user.username == "chris"
            or obj.feed.owner == request.user
            or obj.feed.has_user_permission(request.user)
        )


class IsOwnerOrChrisOrReadOnly(permissions.BasePermission):
    """Custom permission to let only the owner or superuser 'chris' modify an object.

    Read-only is allowed to other users.
    """

    @override
    def has_object_permission(self, request, view, obj):

        if request.method in permissions.SAFE_METHODS:
            return True

        return obj.owner == request.user or request.user.username == "chris"


class IsOwnerOrChrisOrHasPermissionOrPublicReadOnly(permissions.BasePermission):
    """Let chris, the feed's owner and users it is shared with change a feed.

    Anyone may read the feed when it is public.
    """

    @override
    def has_object_permission(self, request, view, obj):

        if request.method in permissions.SAFE_METHODS and obj.public:
            return True

        return (
            obj.owner == request.user
            or request.user.username == "chris"
            or obj.has_user_permission(request.user)
        )


class IsOwnerOrChrisOrHasPermissionReadOnly(permissions.BasePermission):
    """Let only chris and the feed's owner change a feed.

    Users the feed is shared with may read it.
    """

    @override
    def has_object_permission(self, request, view, obj):

        if obj.owner == request.user or request.user.username == "chris":
            return True

        return request.method in permissions.SAFE_METHODS and obj.has_user_permission(
            request.user
        )


class IsChrisOrFeedOwnerOrHasFeedPermissionReadOnly(permissions.BasePermission):
    """Let only chris and the feed's owner change a feed's object.

    Users the feed is shared with may read it.
    """

    @override
    def has_object_permission(self, request, view, obj):

        if obj.feed.owner == request.user or request.user.username == "chris":
            return True

        return (
            request.method in permissions.SAFE_METHODS
            and obj.feed.has_user_permission(request.user)
        )


class IsOwnerOrChrisOrFeedOwnerOrHasFeedPermissionReadOnlyOrPublicFeedReadOnly(
    permissions.BasePermission
):
    """Let only chris, the object's owner and the feed's owner change a feed's object.

    The object is a comment, for instance. Users the feed is shared with may read it,
    and so may anyone when the feed is public.
    """

    @override
    def has_object_permission(self, request, view, obj):
        user = request.user

        if obj.owner == user or user.username == "chris" or obj.feed.owner == user:
            return True

        return request.method in permissions.SAFE_METHODS and (
            obj.feed.public or obj.feed.has_user_permission(user)
        )
