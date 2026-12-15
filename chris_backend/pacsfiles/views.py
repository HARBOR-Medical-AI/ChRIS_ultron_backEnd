from pathlib import Path
from typing import override

from django.http import FileResponse
from django.contrib.auth.models import User, Group
from django.shortcuts import get_object_or_404
from rest_framework import generics, permissions, status
from rest_framework.response import Response
from rest_framework.reverse import reverse
from rest_framework.authentication import BasicAuthentication, SessionAuthentication
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema, extend_schema_view, OpenApiResponse

from collectionjson import services
from core.permissions import request_user
from core.renderers import BinaryFileRenderer
from core.models import ChrisFolder
from core.views import TokenAuthSupportQueryString

from .models import (
    PACS,
    PACSFilter,
    PACSQuery,
    PACSQueryFilter,
    PACSRetrieve,
    PACSRetrieveFilter,
    PACSSeries,
    PACSSeriesFilter,
    PACSFile,
    PACSFileFilter,
)
from .tasks import send_pacs_query, delete_pacs_series
from .serializers import (
    PACSSerializer,
    PACSQuerySerializer,
    PACSRetrieveSerializer,
    PACSSeriesSerializer,
    PACSFileSerializer,
)
from .services import PfdcmClient
from .permissions import (
    IsChrisOrIsPACSUserReadOnly,
    IsChrisOrIsPACSUserOrReadOnly,
    IsChrisOrOwnerOrIsPACSUserReadOnly,
)


class PACSList(generics.ListAPIView):
    """A view for the collection of registered PACS."""

    http_method_names = ["get"]
    serializer_class = PACSSerializer
    permission_classes = (
        permissions.IsAuthenticated,
        IsChrisOrIsPACSUserReadOnly,
    )

    @override
    def list(self, request, *args, **kwargs):
        """Append a query list to the response."""
        response = super(PACSList, self).list(request, *args, **kwargs)

        # append query list
        query_list = [reverse("pacs-list-query-search", request=request)]
        return services.append_collection_querylist(response, query_list)

    @override
    def get_queryset(self):
        """Sync the PACS with pfdcm's list, then return all of them.

        New PACS in pfdcm get registered, and each PACS's active flag follows pfdcm. A
        POST may create PACS in the future. This first version needs no change in other
        services, such as oxidicom.
        """
        if getattr(self, "swagger_fake_view", False):
            return PACS.objects.none()

        queryset = PACS.objects.all()
        existing_pacs_names_set = {pacs.identifier for pacs in queryset}

        pfdcm_cl = PfdcmClient()
        pfdcm_pacs_names_set = set(pfdcm_cl.get_pacs_list())

        active_pacs_set = existing_pacs_names_set.intersection(pfdcm_pacs_names_set)

        # handle differences between the set of PACS in CUBE and PFDCM

        for pacs in queryset:
            if pacs.identifier in active_pacs_set and not pacs.active:
                pacs.active = True
                pacs.save()
            elif pacs.identifier not in active_pacs_set and pacs.active:
                pacs.active = False
                pacs.save()

        new_pacs_names = pfdcm_pacs_names_set.difference(existing_pacs_names_set)

        if new_pacs_names:
            (pacs_grp, _) = Group.objects.get_or_create(name="pacs_users")
            chris_user = User.objects.get(username="chris")

            for name in new_pacs_names:
                folder_path = f"SERVICES/PACS/{name}"
                (pacs_folder, tf) = ChrisFolder.objects.get_or_create(
                    path=folder_path, owner=chris_user
                )
                if tf:
                    pacs_folder.grant_group_permission(pacs_grp, "r")

                PACS.objects.create(folder=pacs_folder, identifier=name)
        return PACS.objects.all()


class PACSListQuerySearch(generics.ListAPIView):
    """A view for the collection of PACS resulting from a query search."""

    http_method_names = ["get"]
    serializer_class = PACSSerializer
    queryset = PACS.objects.all()
    permission_classes = (permissions.IsAuthenticated, IsChrisOrIsPACSUserReadOnly)
    filterset_class = PACSFilter


class PACSDetail(generics.RetrieveAPIView):
    """A PACS view."""

    http_method_names = ["get"]
    queryset = PACS.objects.all()
    serializer_class = PACSSerializer
    permission_classes = (permissions.IsAuthenticated, IsChrisOrIsPACSUserReadOnly)


@extend_schema_view(get=extend_schema(operation_id="pacs_series_list"))
class PACSSpecificSeriesList(generics.ListAPIView):
    """A view for the collection of PACS-specific series."""

    http_method_names = ["get"]
    queryset = PACS.objects.all()
    serializer_class = PACSSeriesSerializer
    permission_classes = (permissions.IsAuthenticated, IsChrisOrIsPACSUserReadOnly)

    @override
    def list(self, request, *args, **kwargs):
        """Return the filtered series of the queried PACS, with a link to the PACS."""
        queryset = self.get_pacs_series_queryset()
        response = services.get_list_response(self, queryset)
        pacs = self.get_object()
        links = {
            "pacs": reverse("pacs-detail", request=request, kwargs={"pk": pacs.id})
        }
        return services.append_collection_links(response, links)

    def get_pacs_series_queryset(self):
        """Return the filtered series of the queried PACS."""
        pacs = self.get_object()
        return self.filter_queryset(pacs.series_list.all())


@extend_schema_view(get=extend_schema(operation_id="pacs_query_list"))
class PACSQueryList(generics.ListCreateAPIView):
    """A view for the collection of PACS-specific queries."""

    http_method_names = ["get", "post"]
    queryset = PACS.objects.all()
    serializer_class = PACSQuerySerializer
    permission_classes = (
        permissions.IsAuthenticated,
        IsChrisOrIsPACSUserOrReadOnly,
    )

    @override
    def list(self, request, *args, **kwargs):
        """Return the queries of the queried PACS.

        A document-level link relation and a Collection+JSON template are added too.
        """
        queryset = self.get_pacs_queries_queryset()
        response = services.get_list_response(self, queryset)
        pacs = self.get_object()

        # append document-level link relations
        links = {
            "pacs": reverse("pacs-detail", request=request, kwargs={"pk": pacs.id})
        }
        response = services.append_collection_links(response, links)

        # append write template
        template_data = {"title": "", "query": "", "description": "", "execute": ""}
        return services.append_collection_template(response, template_data)

    def get_pacs_queries_queryset(self):
        """Return the PACS queries, or only the user's own if they left pacs_users."""
        user = self.request.user
        pacs = self.get_object()

        if user.username == "chris" or user.groups.filter(name="pacs_users").exists():
            return pacs.query_list.all()
        return pacs.query_list.filter(owner=self.request.user)

    @override
    def perform_create(self, serializer):
        """Save the query with its owner and PACS, and send it if execute is true."""
        pacs = self.get_object()
        pacs_query = serializer.save(owner=self.request.user, pacs=pacs)
        if pacs_query.execute:
            send_pacs_query.delay(pacs_query.id)  # call async task


@extend_schema_view(get=extend_schema(operation_id="all_pacs_query_list"))
class AllPACSQueryList(generics.ListAPIView):
    """A view for the collection of all pacs queries."""

    http_method_names = ["get"]
    serializer_class = PACSQuerySerializer
    permission_classes = (permissions.IsAuthenticated,)

    @override
    def list(self, request, *args, **kwargs):
        """Add a query list and a document-level link relation to the response."""
        response = super(AllPACSQueryList, self).list(request, *args, **kwargs)
        # append query list
        query_list = [reverse("allpacsquery-list-query-search", request=request)]
        response = services.append_collection_querylist(response, query_list)
        # append document-level link relations
        links = {"pacs": reverse("pacs-list", request=request)}
        return services.append_collection_links(response, links)

    @override
    def get_queryset(self):
        """Return all PACS queries, or only the user's own if they left pacs_users."""
        if getattr(self, "swagger_fake_view", False):
            return PACSQuery.objects.none()

        user = request_user(self.request)

        if user.username == "chris" or user.groups.filter(name="pacs_users").exists():
            return PACSQuery.objects.all()
        return PACSQuery.objects.filter(owner=user)


class AllPACSQueryListQuerySearch(generics.ListAPIView):
    """A view for the collection of PACS queries resulting from a query search."""

    http_method_names = ["get"]
    serializer_class = PACSQuerySerializer
    permission_classes = (permissions.IsAuthenticated,)
    filterset_class = PACSQueryFilter

    @override
    def get_queryset(self):
        """Return all PACS queries, or only the user's own if they left pacs_users."""
        if getattr(self, "swagger_fake_view", False):
            return PACSQuery.objects.none()

        user = request_user(self.request)

        if user.username == "chris" or user.groups.filter(name="pacs_users").exists():
            return PACSQuery.objects.all()
        return PACSQuery.objects.filter(owner=user)


class PACSQueryDetail(generics.RetrieveUpdateDestroyAPIView):
    """A PACS query view."""

    http_method_names = ["get", "put", "delete"]
    queryset = PACSQuery.objects.all()
    serializer_class = PACSQuerySerializer
    permission_classes = (
        permissions.IsAuthenticated,
        IsChrisOrOwnerOrIsPACSUserReadOnly,
    )

    @override
    def retrieve(self, request, *args, **kwargs):
        """Append a Collection+JSON template to the response."""
        response = super(PACSQueryDetail, self).retrieve(request, *args, **kwargs)
        template_data = {"title": "", "description": "", "execute": ""}
        return services.append_collection_template(response, template_data)

    @override
    def perform_update(self, serializer):
        """Update the query, and run it if execute changes from False to True."""
        data = self.request.data
        if isinstance(data, dict) and "execute" in data:
            instance = self.get_object()

            if data["execute"] and not instance.execute:
                send_pacs_query.delay(instance.id)  # call async task

        super(PACSQueryDetail, self).perform_update(serializer)


class PACSRetrieveList(generics.ListCreateAPIView):
    """A view for the collection of PACS query-specific retrieves."""

    http_method_names = ["get", "post"]
    queryset = PACSQuery.objects.all()
    serializer_class = PACSRetrieveSerializer
    permission_classes = (
        permissions.IsAuthenticated,
        IsChrisOrOwnerOrIsPACSUserReadOnly,
    )

    @override
    def list(self, request, *args, **kwargs):
        """Return the retrieves of the PACS query.

        A query list and a document-level link relation are added too.
        """
        queryset = self.get_pacs_retrieves_queryset()
        response = services.get_list_response(self, queryset)
        pacs_query = self.get_object()

        # append query list
        query_list = [
            reverse(
                "pacsretrieve-list-query-search",
                request=request,
                kwargs={"pk": pacs_query.id},
            )
        ]
        response = services.append_collection_querylist(response, query_list)

        # append document-level link relations
        links = {
            "pacs_query": reverse(
                "pacsquery-detail", request=request, kwargs={"pk": pacs_query.id}
            )
        }

        return services.append_collection_links(response, links)

    def get_pacs_retrieves_queryset(self):
        """Return the retrieves of the PACS query."""
        pacs_query = self.get_object()
        return pacs_query.retrieve_list.all()

    @override
    def perform_create(self, serializer):
        """Save the retrieve with its owner and PACS query, then send it to the PACS."""
        pacs_query = self.get_object()
        pacs_retrieve = serializer.save(owner=self.request.user, pacs_query=pacs_query)
        pacs_retrieve.send()


class PACSRetrieveListQuerySearch(generics.ListAPIView):
    """A view for the collection of a PACS query's retrieves found by a search."""

    http_method_names = ["get"]
    serializer_class = PACSRetrieveSerializer
    permission_classes = (
        permissions.IsAuthenticated,
        IsChrisOrOwnerOrIsPACSUserReadOnly,
    )
    filterset_class = PACSRetrieveFilter

    @override
    def get_queryset(self):
        """Return the retrieves of the PACS query."""
        if getattr(self, "swagger_fake_view", False):
            return PACSRetrieve.objects.none()

        pacs_query = self.get_object()
        return pacs_query.retrieve_list.all()

    @override
    def get_object(self):
        """Return the URL's PACS query, refusing a user who may not access it."""
        pacs_query = get_object_or_404(PACSQuery, pk=self.kwargs["pk"])
        self.check_object_permissions(self.request, pacs_query)
        return pacs_query


class PACSRetrieveDetail(generics.RetrieveDestroyAPIView):
    """A PACS retrieve view."""

    http_method_names = ["get", "delete"]
    queryset = PACSRetrieve.objects.all()
    serializer_class = PACSRetrieveSerializer
    permission_classes = (
        permissions.IsAuthenticated,
        IsChrisOrOwnerOrIsPACSUserReadOnly,
    )


@extend_schema_view(get=extend_schema(operation_id="all_pacs_series_list"))
class PACSSeriesList(generics.ListCreateAPIView):
    """A view for the collection of all PACS Series."""

    http_method_names = ["get", "post"]
    queryset = PACSSeries.objects.all()
    serializer_class = PACSSeriesSerializer
    permission_classes = (
        permissions.IsAuthenticated,
        IsChrisOrIsPACSUserReadOnly,
    )

    @override
    def list(self, request, *args, **kwargs):
        """Append a query list and a Collection+JSON template to the response."""
        response = super(PACSSeriesList, self).list(request, *args, **kwargs)

        # append query list
        query_list = [reverse("pacsseries-list-query-search", request=request)]
        response = services.append_collection_querylist(response, query_list)

        # append write template
        template_data = {
            "path": "",
            "ndicom": "",
            "PatientID": "",
            "PatientName": "",
            "PatientBirthDate": "",
            "PatientAge": "",
            "PatientSex": "",
            "StudyDate": "",
            "AccessionNumber": "",
            "Modality": "",
            "ProtocolName": "",
            "StudyInstanceUID": "",
            "StudyDescription": "",
            "SeriesInstanceUID": "",
            "SeriesDescription": "",
            "pacs_name": "",
        }
        return services.append_collection_template(response, template_data)

    @override
    def perform_create(self, serializer):
        """Save the series with the chris user as the owner of its PACS files."""
        serializer.save(owner=self.request.user)


class PACSSeriesListQuerySearch(generics.ListAPIView):
    """A view for the collection of PACS Series resulting from a query search."""

    http_method_names = ["get"]
    serializer_class = PACSSeriesSerializer
    queryset = PACSSeries.objects.all()
    permission_classes = (permissions.IsAuthenticated, IsChrisOrIsPACSUserReadOnly)
    filterset_class = PACSSeriesFilter


class PACSSeriesDetail(generics.RetrieveDestroyAPIView):
    """A PACS Series view."""

    http_method_names = ["get", "delete"]
    queryset = PACSSeries.objects.all()
    serializer_class = PACSSeriesSerializer
    permission_classes = (permissions.IsAuthenticated, IsChrisOrIsPACSUserReadOnly)

    @override
    def destroy(self, request, *args, **kwargs):
        """Delete the series and its folder and files from storage, asynchronously."""
        instance = self.get_object()

        if instance.mark_deletion_pending():
            delete_pacs_series.delay(instance.id)  # async task

        serializer = self.get_serializer(instance)
        return Response(serializer.data, status=status.HTTP_202_ACCEPTED)


class PACSFileList(generics.ListAPIView):
    """A view for the collection of PACS files."""

    http_method_names = ["get"]
    queryset = PACSFile.get_base_queryset()
    serializer_class = PACSFileSerializer
    permission_classes = (permissions.IsAuthenticated, IsChrisOrIsPACSUserReadOnly)

    @override
    def list(self, request, *args, **kwargs):
        """Append document-level link relations and a query list to the response."""
        response = super(PACSFileList, self).list(request, *args, **kwargs)

        # append query list
        query_list = [reverse("pacsfile-list-query-search", request=request)]
        return services.append_collection_querylist(response, query_list)


class PACSFileListQuerySearch(generics.ListAPIView):
    """A view for the collection of PACS files resulting from a query search."""

    http_method_names = ["get"]
    serializer_class = PACSFileSerializer
    queryset = PACSFile.get_base_queryset()
    permission_classes = (permissions.IsAuthenticated, IsChrisOrIsPACSUserReadOnly)
    filterset_class = PACSFileFilter


class PACSFileDetail(generics.RetrieveAPIView):
    """A PACS file view."""

    http_method_names = ["get"]
    queryset = PACSFile.get_base_queryset()
    serializer_class = PACSFileSerializer
    permission_classes = (permissions.IsAuthenticated, IsChrisOrIsPACSUserReadOnly)


class PACSFileResource(generics.GenericAPIView):
    """A view to enable downloading of a file resource ."""

    http_method_names = ["get"]
    queryset = PACSFile.get_base_queryset()
    renderer_classes = (BinaryFileRenderer,)
    permission_classes = (permissions.IsAuthenticated, IsChrisOrIsPACSUserReadOnly)
    authentication_classes = (
        TokenAuthSupportQueryString,
        BasicAuthentication,
        SessionAuthentication,
    )

    @extend_schema(responses=OpenApiResponse(OpenApiTypes.BINARY))
    def get(self, request, *args, **kwargs):
        """Download the file's contents as an attachment."""
        pacs_file = self.get_object()
        f = pacs_file.fname
        resp = FileResponse(f)
        resp["Content-Disposition"] = f'attachment; filename="{Path(f.name).name}"'
        return resp
