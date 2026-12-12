from django.apps import AppConfig


class PluginsConfig(AppConfig):
    name = "plugins"

    def ready(self):
        # the import connects the signal handlers
        from plugins import handlers  # noqa: F401
