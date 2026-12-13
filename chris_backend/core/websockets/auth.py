"""Websockets authentication.

Notes
-----
``channels.auth.AuthMiddlewareStack`` depends on HTTP headers. A web browser cannot set
them for a WebSocket: https://stackoverflow.com/a/4361358

A common pattern is to put a token in the query string. CUBE uses its file download
tokens (``downloadtokens``) for this.
"""

import urllib.parse
from typing import Any

from channels.db import database_sync_to_async
from django.contrib.auth.models import User
from rest_framework.exceptions import AuthenticationFailed

from core.views import authenticate_token


class TokenQsAuthMiddleware:
    """Authenticate a WebSocket by the download token in its ``?token=`` parameter.

    Without a valid token the scope's user is None. Each token works once.

    Based on
    https://channels.readthedocs.io/en/3.x/topics/authentication.html#custom-authentication
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        scope["user"] = await self._authenticate(scope)
        return await self.app(scope, receive, send)

    @database_sync_to_async  # type: ignore[untyped-decorator]  # channels has no types
    def _authenticate(self, scope: dict[str, Any]) -> User | None:
        params = _parse_qs_last_string(scope.get("query_string", b""))
        if token := params.get("token", None):
            try:
                return authenticate_token(token)
            except AuthenticationFailed:
                return None
        return None


def _parse_qs_last_string(qs: str | bytes, encoding: str = "utf-8") -> dict[str, str]:
    text = qs.decode(encoding=encoding) if isinstance(qs, bytes) else qs
    return {k: v[-1] for k, v in urllib.parse.parse_qs(text).items()}
