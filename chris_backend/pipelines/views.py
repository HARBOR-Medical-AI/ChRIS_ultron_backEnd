import logging
from pathlib import Path
from typing import override

from django.http import FileResponse
from django.contrib.auth.models import User

from rest_framework import generics, permissions
from rest_framework.reverse import reverse
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema, OpenApiResponse

from core.renderers import BinaryFileRenderer
from collectionjson import services
from plugins.serializers import PluginSerializer

from .models import (
    Pipeline,
    PipelineFilter,
    PipelineSourceFile,
    PipelineSourceFileFilter,
    PluginPiping,
)
from .models import (
    DefaultPipingBoolParameter,
    DefaultPipingStrParameter,
    DefaultPipingIntParameter,
    DefaultPipingFloatParameter,
)
from .serializers import (
    PipelineSerializer,
    PipelineCustomJsonSerializer,
    PipelineSourceFileSerializer,
    PluginPipingSerializer,
)
from .serializers import DEFAULT_PIPING_PARAMETER_SERIALIZERS
from .serializers import GenericDefaultPipingParameterSerializer
from .permissions import (
    IsChrisOrOwnerOrNotLockedReadOnly,
    IsChrisOrOwnerAndLockedOrNotLockedReadOnly,
)


logger = logging.getLogger(__name__)


class PipelineList(generics.ListCreateAPIView):
    """A view for the collection of pipelines."""

    http_method_names = ["get", "post"]
    serializer_class = PipelineSerializer
    permission_classes = (permissions.IsAuthenticatedOrReadOnly,)

    @override
    def get_queryset(self):
        """Overriden to return a custom queryset that is only comprised by the pipelines
        that are accessible to the currently authenticated user.
        """
        return Pipeline.get_accesible_pipelines(self.request.user)

    @override
    def perform_create(self, serializer):
        """Overriden to associate an owner with the pipeline before first saving to the DB."""
        serializer.save(owner=self.request.user)

    @override
    def list(self, request, *args, **kwargs):
        """Overriden to add document-level link relations, query list and a collection+json
        template to the response.
        """
        response = super(PipelineList, self).list(request, *args, **kwargs)

        # append query list
        query_list = [reverse("pipeline-list-query-search", request=request)]
        response = services.append_collection_querylist(response, query_list)

        # append document-level link relations
        links = {"plugins": reverse("plugin-list", request=request)}
        response = services.append_collection_links(response, links)

        # append write template
        template_data = {
            "name": "",
            "authors": "",
            "category": "",
            "description": "",
            "locked": "",
            "plugin_tree": "",
            "plugin_inst_id": "",
        }
        return services.append_collection_template(response, template_data)


class PipelineListQuerySearch(generics.ListAPIView):
    """A view for the collection of pipelines resulting from a query search."""

    http_method_names = ["get"]
    serializer_class = PipelineSerializer
    filterset_class = PipelineFilter

    @override
    def get_queryset(self):
        """Overriden to return a custom queryset that is only comprised by the pipelines
        that are accessible to the currently authenticated user.
        """
        return Pipeline.get_accesible_pipelines(self.request.user)


class PipelineDetail(generics.RetrieveUpdateDestroyAPIView):
    """A pipeline view."""

    http_method_names = ["get", "put", "delete"]
    queryset = Pipeline.objects.all()
    serializer_class = PipelineSerializer
    permission_classes = (IsChrisOrOwnerOrNotLockedReadOnly,)

    @override
    def retrieve(self, request, *args, **kwargs):
        """Overriden to append a collection+json template."""
        response = super(PipelineDetail, self).retrieve(request, *args, **kwargs)
        template_data = {"name": "", "authors": "", "category": "", "description": ""}

        pipeline = self.get_object()
        if pipeline.locked:
            template_data["locked"] = ""
        return services.append_collection_template(response, template_data)

    # def destroy(self, request, *args, **kwargs):
    #     """
    #     Overriden to check that the pipeline is locked before attempting to delete it.
    #     """
    #     pipeline = self.get_object()
    #     if not pipeline.locked:
    #         return Response(status=status.HTTP_304_NOT_MODIFIED)
    #     return super(PipelineDetail, self).destroy(request, *args, **kwargs)


class PipelineCustomJsonDetail(generics.RetrieveAPIView):
    """A pipeline with a custom JSON view resembling the originally submitted pipeline data."""

    http_method_names = ["get"]
    queryset = Pipeline.objects.all()
    serializer_class = PipelineCustomJsonSerializer
    permission_classes = (IsChrisOrOwnerOrNotLockedReadOnly,)


class PipelineSourceFileList(generics.ListCreateAPIView):
    """A view for the collection of pipeline source files."""

    http_method_names = ["get", "post"]
    queryset = PipelineSourceFile.get_base_queryset()
    serializer_class = PipelineSourceFileSerializer
    permission_classes = (permissions.IsAuthenticatedOrReadOnly,)

    @override
    def perform_create(self, serializer):
        """Overriden to associate an uploader and owner with the pipeline source file
        before first saving to the DB.
        """
        chris_user = User.objects.get(username="chris")
        serializer.save(uploader=self.request.user, owner=chris_user)

    @override
    def list(self, request, *args, **kwargs):
        """Overriden to append document-level link relations and a collection+json
        template to the response.
        """
        response = super(PipelineSourceFileList, self).list(request, *args, **kwargs)

        # append query list
        query_list = [reverse("pipelinesourcefile-list-query-search", request=request)]
        response = services.append_collection_querylist(response, query_list)

        # append write template
        template_data = {"type": "", "fname": ""}
        return services.append_collection_template(response, template_data)


class PipelineSourceFileListQuerySearch(generics.ListAPIView):
    """A view for the collection of pipeline source files resulting from a query search."""

    http_method_names = ["get"]
    queryset = PipelineSourceFile.get_base_queryset()
    serializer_class = PipelineSourceFileSerializer
    filterset_class = PipelineSourceFileFilter


class PipelineSourceFileDetail(generics.RetrieveAPIView):
    """A pipeline source file view."""

    http_method_names = ["get"]
    queryset = PipelineSourceFile.get_base_queryset()
    serializer_class = PipelineSourceFileSerializer


class PipelineSourceFileResource(generics.GenericAPIView):
    """A view to enable downloading of a pipeline's source file resource."""

    http_method_names = ["get"]
    queryset = PipelineSourceFile.get_base_queryset()
    renderer_classes = (BinaryFileRenderer,)

    @extend_schema(responses=OpenApiResponse(OpenApiTypes.BINARY))
    def get(self, request, *args, **kwargs):
        """Overriden to be able to make a GET request to an actual file resource."""
        source_file = self.get_object()
        f = source_file.fname
        resp = FileResponse(f)
        resp["Content-Disposition"] = f'attachment; filename="{Path(f.name).name}"'
        return resp


class PipelinePluginList(generics.ListAPIView):
    """A view for a pipeline-specific collection of plugins."""

    http_method_names = ["get"]
    queryset = Pipeline.objects.all()
    serializer_class = PluginSerializer
    permission_classes = (IsChrisOrOwnerOrNotLockedReadOnly,)

    @override
    def list(self, request, *args, **kwargs):
        """Overriden to return a list of the plugins for the queried pipeline.
        Document-level link relations are also added to the response.
        """
        queryset = self.get_plugins_queryset()
        response = services.get_list_response(self, queryset)
        pipeline = self.get_object()
        links = {
            "pipeline": reverse(
                "pipeline-detail", request=request, kwargs={"pk": pipeline.id}
            )
        }
        return services.append_collection_links(response, links)

    def get_plugins_queryset(self):
        """Custom method to get the actual plugins queryset for the queried pipeline."""
        pipeline = self.get_object()
        return pipeline.plugins.all()


class PipelinePluginPipingList(generics.ListAPIView):
    """A view for the collection of pipeline-specific plugin pipings."""

    http_method_names = ["get"]
    queryset = Pipeline.objects.all()
    serializer_class = PluginPipingSerializer
    permission_classes = (IsChrisOrOwnerOrNotLockedReadOnly,)

    @override
    def list(self, request, *args, **kwargs):
        """Overriden to return a list of the plugin pipings for the queried pipeline.
        Document-level link relations are also added to the response.
        """
        queryset = self.get_plugin_pipings_queryset()
        response = services.get_list_response(self, queryset)
        pipeline = self.get_object()
        links = {
            "pipeline": reverse(
                "pipeline-detail", request=request, kwargs={"pk": pipeline.id}
            )
        }
        return services.append_collection_links(response, links)

    def get_plugin_pipings_queryset(
        self,
    ):
        """Custom method to get the actual plugin pipings queryset for the pipeline."""
        pipeline = self.get_object()
        return pipeline.plugin_pipings.all()


class PipelineDefaultParameterList(generics.ListAPIView):
    """A view for the collection of pipeline-specific plugin parameters' defaults."""

    http_method_names = ["get"]
    queryset = Pipeline.objects.all()
    serializer_class = GenericDefaultPipingParameterSerializer
    permission_classes = (IsChrisOrOwnerOrNotLockedReadOnly,)

    @override
    def list(self, request, *args, **kwargs):
        """Overriden to return a list with all the default parameter values used by the
        queried pipeline.
        """
        queryset = self.get_default_parameters_queryset()
        response = services.get_list_response(self, queryset)
        return response

    def get_default_parameters_queryset(self):
        """Custom method to get a queryset with all the default parameters regardless of
        their type.
        """
        pipeline = self.get_object()
        return self.filter_queryset(pipeline.get_default_parameters())


class PluginPipingDetail(generics.RetrieveUpdateAPIView):
    """A plugin piping view."""

    http_method_names = ["get", "put"]
    queryset = PluginPiping.objects.all()
    serializer_class = PluginPipingSerializer
    permission_classes = (IsChrisOrOwnerAndLockedOrNotLockedReadOnly,)

    @override
    def retrieve(self, request, *args, **kwargs):
        """Overriden to append a collection+json template."""
        response = super(PluginPipingDetail, self).retrieve(request, *args, **kwargs)
        template_data = {
            "cpu_limit": "",
            "memory_limit": "",
            "number_of_workers": "",
            "gpu_limit": "",
        }
        return services.append_collection_template(response, template_data)


class DefaultPipingStrParameterDetail(generics.RetrieveUpdateAPIView):
    """A view for a string default value for a plugin parameter in a pipeline's
    plugin piping.
    """

    http_method_names = ["get", "put"]
    serializer_class = DEFAULT_PIPING_PARAMETER_SERIALIZERS["string"]
    queryset = DefaultPipingStrParameter.objects.all()
    permission_classes = (IsChrisOrOwnerAndLockedOrNotLockedReadOnly,)

    @override
    def retrieve(self, request, *args, **kwargs):
        """Overriden to append a collection+json template."""
        response = super(DefaultPipingStrParameterDetail, self).retrieve(
            request, *args, **kwargs
        )
        template_data = {"value": ""}
        return services.append_collection_template(response, template_data)


class DefaultPipingIntParameterDetail(generics.RetrieveUpdateAPIView):
    """A view for an integer default value for a plugin parameter in a pipeline's
    plugin piping.
    """

    http_method_names = ["get", "put"]
    serializer_class = DEFAULT_PIPING_PARAMETER_SERIALIZERS["integer"]
    queryset = DefaultPipingIntParameter.objects.all()
    permission_classes = (IsChrisOrOwnerAndLockedOrNotLockedReadOnly,)

    @override
    def retrieve(self, request, *args, **kwargs):
        """Overriden to append a collection+json template."""
        response = super(DefaultPipingIntParameterDetail, self).retrieve(
            request, *args, **kwargs
        )
        template_data = {"value": ""}
        return services.append_collection_template(response, template_data)


class DefaultPipingFloatParameterDetail(generics.RetrieveUpdateAPIView):
    """A view for a float default value for a plugin parameter in a pipeline's
    plugin piping.
    """

    http_method_names = ["get", "put"]
    serializer_class = DEFAULT_PIPING_PARAMETER_SERIALIZERS["float"]
    queryset = DefaultPipingFloatParameter.objects.all()
    permission_classes = (IsChrisOrOwnerAndLockedOrNotLockedReadOnly,)

    @override
    def retrieve(self, request, *args, **kwargs):
        """Overriden to append a collection+json template."""
        response = super(DefaultPipingFloatParameterDetail, self).retrieve(
            request, *args, **kwargs
        )
        template_data = {"value": ""}
        return services.append_collection_template(response, template_data)


class DefaultPipingBoolParameterDetail(generics.RetrieveUpdateAPIView):
    """A view for a boolean default value for a plugin parameter in a pipeline's
    plugin piping.
    """

    http_method_names = ["get", "put"]
    serializer_class = DEFAULT_PIPING_PARAMETER_SERIALIZERS["boolean"]
    queryset = DefaultPipingBoolParameter.objects.all()
    permission_classes = (IsChrisOrOwnerAndLockedOrNotLockedReadOnly,)

    @override
    def retrieve(self, request, *args, **kwargs):
        """Overriden to append a collection+json template."""
        response = super(DefaultPipingBoolParameterDetail, self).retrieve(
            request, *args, **kwargs
        )
        template_data = {"value": ""}
        return services.append_collection_template(response, template_data)
