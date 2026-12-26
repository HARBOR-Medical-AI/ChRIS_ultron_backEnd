"""ASGI config for chris_backend project.

It exposes the ASGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/6.0/howto/deployment/asgi/
"""

import os, sys

sys.path.append(os.path.dirname(os.path.dirname(__file__)))

# This must come before get_asgi_application, which reads the settings.
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.production")

# get_asgi_application MUST be called before other imports.
# https://github.com/django/channels/issues/1564#issuecomment-722354397
from django.core.asgi import get_asgi_application

django_asgi_app = get_asgi_application()

from django.conf import settings

from core.utils import start_db_pool_stats_logger
from core.websockets.urls import websocket_urlpatterns
from core.websockets.auth import TokenQsAuthMiddleware

from channels.routing import ProtocolTypeRouter, URLRouter
from channels.security.websocket import AllowedHostsOriginValidator


# one thread per worker process, and only when the settings ask for it (the benchmark)
start_db_pool_stats_logger(settings.DB_POOL_STATS_INTERVAL)

# see https://channels.readthedocs.io/en/3.x/installation.html
application = ProtocolTypeRouter(
    {
        "http": django_asgi_app,
        "websocket": AllowedHostsOriginValidator(
            TokenQsAuthMiddleware(URLRouter(websocket_urlpatterns))
        ),
    }
)
