from typing import override

from django.contrib.auth.models import User, Group
from django.shortcuts import get_object_or_404
from django.conf import settings
from rest_framework import generics, permissions, serializers
from rest_framework.reverse import reverse
from rest_framework.response import Response

from collectionjson import services

from .models import GroupFilter, GroupUserFilter
from .serializers import UserSerializer, GroupSerializer, GroupUserSerializer
from .permissions import IsUserOrChrisOrReadOnly, IsAdminOrReadOnly


class UserCreate(generics.ListCreateAPIView):
    http_method_names = (
        ["get"] if settings.DISABLE_USER_ACCOUNT_CREATION else ["get", "post"]
    )
    queryset = User.objects.all()
    serializer_class = UserSerializer

    @override
    def list(self, request, *args, **kwargs):
        """Return an empty list, with a write template if accounts may be created."""
        response = services.get_list_response(self, [])

        if settings.DISABLE_USER_ACCOUNT_CREATION:
            return response

        template_data = {"username": "", "password": "", "email": ""}  # nosec B105 - empty fields
        return services.append_collection_template(response, template_data)


class UserGroupList(generics.ListAPIView):
    """A view for a user-specific collection of groups."""

    http_method_names = ["get"]
    queryset = User.objects.all()
    serializer_class = GroupSerializer
    permission_classes = (permissions.IsAuthenticated, IsUserOrChrisOrReadOnly)

    @override
    def list(self, request, *args, **kwargs):
        """Return the groups of the queried user.

        Document-level link relations are also added to the response.
        """
        queryset = self.get_groups_queryset()
        response = services.get_list_response(self, queryset)
        user = self.get_object()
        links = {
            "user": reverse("user-detail", request=request, kwargs={"pk": user.id})
        }
        return services.append_collection_links(response, links)

    def get_groups_queryset(self):
        """Return the groups of the user."""
        user = self.get_object()
        return user.groups.all()


class UserDetail(generics.RetrieveUpdateAPIView):
    http_method_names = ["get", "put"]
    queryset = User.objects.all()
    serializer_class = UserSerializer
    permission_classes = (permissions.IsAuthenticated, IsUserOrChrisOrReadOnly)

    @override
    def retrieve(self, request, *args, **kwargs):
        """Return the user with a Collection+JSON template."""
        instance = self.get_object()
        serializer = self.get_serializer(instance)
        response = Response(serializer.data)
        template_data = {"password": "", "email": ""}  # nosec B105 - empty fields
        return services.append_collection_template(response, template_data)

    @override
    def perform_update(self, serializer):
        """Save the email and password that the PUT request sends."""
        serializer.save(email=serializer.validated_data.get("email"))
        user = self.get_object()
        password = serializer.validated_data.get("password")
        user.set_password(password)
        user.save()


class GroupList(generics.ListCreateAPIView):
    """A view for the collection of groups.

    ChRIS admins can use it to add a new group through a REST API, an alternative to
    the HTML-based admin site.
    """

    http_method_names = ["get", "post"]
    serializer_class = GroupSerializer
    queryset = Group.objects.all()
    permission_classes = (permissions.IsAuthenticated, IsAdminOrReadOnly)

    @override
    def list(self, request, *args, **kwargs):
        """Append a query list and a Collection+JSON template to the response."""
        response = super(GroupList, self).list(request, *args, **kwargs)

        # append query list
        query_list = [reverse("group-list-query-search", request=request)]
        response = services.append_collection_querylist(response, query_list)

        # append write template
        template_data = {"name": ""}
        return services.append_collection_template(response, template_data)


class GroupListQuerySearch(generics.ListAPIView):
    """A view for the collection of groups resulting from a query search."""

    http_method_names = ["get"]
    serializer_class = GroupSerializer
    queryset = Group.objects.all()
    permission_classes = (permissions.IsAuthenticated,)
    filterset_class = GroupFilter


class GroupDetail(generics.RetrieveDestroyAPIView):
    """A view for one group, which ChRIS admins can delete through the REST API."""

    http_method_names = ["get", "delete"]
    serializer_class = GroupSerializer
    queryset = Group.objects.all()
    permission_classes = (permissions.IsAuthenticated, IsAdminOrReadOnly)


class GroupUserList(generics.ListCreateAPIView):
    """A view for a group-specific collection of group users."""

    http_method_names = ["get", "post"]
    queryset = Group.objects.all()
    serializer_class = GroupUserSerializer
    permission_classes = (permissions.IsAuthenticated, IsAdminOrReadOnly)

    @override
    def perform_create(self, serializer):
        """Save the group membership, refusing a user who is already in the group."""
        user = serializer.validated_data.pop("username")
        group = self.get_object()
        if group.user_set.filter(username=user.username).exists():
            raise serializers.ValidationError(
                {
                    "non_field_errors": [
                        f"User '{user.username}' already in group '{group.name}'."
                    ]
                }
            )
        serializer.save(user=user, group=group)

    @override
    def list(self, request, *args, **kwargs):
        """Return the group users of the queried group.

        A query list, document-level link relations and a Collection+JSON template are
        also added to the response.
        """
        queryset = self.get_users_queryset()
        response = services.get_list_response(self, queryset)
        group = self.get_object()

        query_list = [
            reverse(
                "group-user-list-query-search", request=request, kwargs={"pk": group.id}
            )
        ]
        response = services.append_collection_querylist(response, query_list)

        links = {
            "group": reverse("group-detail", request=request, kwargs={"pk": group.id})
        }
        response = services.append_collection_links(response, links)

        template_data = {"username": ""}
        return services.append_collection_template(response, template_data)

    def get_users_queryset(self):
        """Return the group users of the group."""
        group = self.get_object()
        return User.groups.through.objects.filter(group=group)


class GroupUserListQuerySearch(generics.ListAPIView):
    """A view for the collection of group users resulting from a query search."""

    http_method_names = ["get"]
    serializer_class = GroupUserSerializer
    permission_classes = (permissions.IsAuthenticated, IsAdminOrReadOnly)
    filterset_class = GroupUserFilter

    @override
    def get_queryset(self):
        """Return the group users of the queried group."""
        if getattr(self, "swagger_fake_view", False):
            return User.groups.through.objects.none()
        group = get_object_or_404(Group, pk=self.kwargs["pk"])
        return User.groups.through.objects.filter(group=group)


class GroupUserDetail(generics.RetrieveDestroyAPIView):
    """A view for a group-user relationship.

    ChRIS admins can use it to delete a user from a group through a REST API.
    """

    http_method_names = ["get", "delete"]
    serializer_class = GroupUserSerializer
    queryset = User.groups.through.objects.all()
    permission_classes = (permissions.IsAuthenticated, IsAdminOrReadOnly)
