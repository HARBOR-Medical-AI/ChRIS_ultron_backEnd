from __future__ import annotations

from typing import override

from django.contrib.auth.models import User, Group
from rest_framework import serializers
from rest_framework.validators import UniqueValidator

from .models import UserProxy


class UserSerializer(serializers.HyperlinkedModelSerializer):
    username = serializers.CharField(
        min_length=4,
        max_length=32,
        required=False,
        validators=[UniqueValidator(queryset=User.objects.all())],
    )
    email = serializers.EmailField(
        required=True, validators=[UniqueValidator(queryset=User.objects.all())]
    )
    password = serializers.CharField(min_length=8, max_length=100, write_only=True)
    is_staff = serializers.ReadOnlyField()
    groups = serializers.HyperlinkedIdentityField(view_name="user-group-list")

    class Meta:
        model = User
        fields = ("url", "id", "username", "email", "password", "is_staff", "groups")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        if self.instance is not None:  # on update
            self.fields["username"].read_only = True

    @override
    def create(self, validated_data):
        """Create the user with a hashed password, default groups and a home folder."""
        return UserProxy.objects.create_user(**validated_data)

    def validate_username(self, username):
        """Check that the username contains no commas or forward slashes."""
        if "/" in username or "," in username:
            raise serializers.ValidationError(
                ["This field may not contain commas or forward slashes."]
            )
        return username

    @override
    def validate(self, data):
        """Check that the required fields are in the data when creating a new user."""
        if not self.instance:  # on create
            if "username" not in data:
                raise serializers.ValidationError(
                    {"username": ["This field is required."]}
                )
        return data


class GroupSerializer(serializers.HyperlinkedModelSerializer):
    users = serializers.HyperlinkedIdentityField(view_name="group-user-list")

    class Meta:
        model = Group
        fields = ("url", "id", "name", "users")

    def validate_name(self, name):
        """Check that the group name has no forward slashes."""
        if "/" in name:
            raise serializers.ValidationError(
                ["This field may not contain forward slashes."]
            )
        return name


class GroupUserSerializer(serializers.HyperlinkedModelSerializer):
    username = serializers.CharField(write_only=True, min_length=4, max_length=32)
    group_id = serializers.ReadOnlyField(source="group.id")
    group_name = serializers.ReadOnlyField(source="group.name")
    user_id = serializers.ReadOnlyField(source="user.id")
    user_username = serializers.ReadOnlyField(source="user.username")
    user_email = serializers.ReadOnlyField(source="user.email")
    group: serializers.HyperlinkedRelatedField[Group] = (
        serializers.HyperlinkedRelatedField(view_name="group-detail", read_only=True)
    )
    user: serializers.HyperlinkedRelatedField[User] = (
        serializers.HyperlinkedRelatedField(view_name="user-detail", read_only=True)
    )

    class Meta:
        model = User.groups.through
        fields = (
            "url",
            "id",
            "group_id",
            "group_name",
            "user_id",
            "user_username",
            "user_email",
            "group",
            "user",
            "username",
        )

    def validate_username(self, username):
        """Return the user with that username, or refuse one not in the DB."""
        try:
            user = User.objects.get(username=username)
        except User.DoesNotExist:
            raise serializers.ValidationError(
                {"username": [f"Couldn't find any user with username '{username}'."]}
            )
        return user
