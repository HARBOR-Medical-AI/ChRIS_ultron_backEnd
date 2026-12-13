from urllib.parse import urlparse

from django.urls import resolve

from rest_framework.response import Response


def get_list_response(list_view_instance, queryset):
    """Return a response listing a queryset through a list view's serializer.

    The list is paginated when the view pages.
    """
    page = list_view_instance.paginate_queryset(queryset)
    if page is not None:
        serializer = list_view_instance.get_serializer(page, many=True)
        return list_view_instance.get_paginated_response(serializer.data)

    serializer = list_view_instance.get_serializer(queryset, many=True)
    return Response(serializer.data)


def append_collection_links(response, link_dict):
    """Append document-level links to a response object."""
    data = response.data
    if not "collection_links" in data:
        data["collection_links"] = {}

    for link_relation_name, url in link_dict.items():
        data["collection_links"][link_relation_name] = url
    return response


def append_collection_template(response, template_data):
    """Append a Collection+JSON template to a response."""
    data = []
    for k, v in template_data.items():
        data.append({"name": k, "value": v})
    response.data["template"] = {"data": data}
    return response


def append_collection_querylist(response, query_url_list):
    """Append a Collection+JSON queries template to a response."""
    queries = []
    for query_url in query_url_list:
        relative_url = urlparse(query_url).path
        match = resolve(relative_url)
        # resolve() types the view as a plain Callable, without the cls as_view sets
        filters = match.func.cls.filterset_class.base_filters  # type: ignore[attr-defined]
        data = []
        for k in filters.keys():
            data.append({"name": k, "value": ""})
        queries.append({"href": query_url, "rel": "search", "data": data})
    response.data["queries"] = queries
    return response
