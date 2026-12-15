from typing import override

from django.apps import AppConfig


class PluginsConfig(AppConfig):
    name = "plugins"

    @override
    def ready(self):
        # the import connects the signal handlers
        from plugins import handlers  # noqa: F401
