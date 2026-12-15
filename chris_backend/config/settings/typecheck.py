"""Settings for mypy's Django plugin only: never run CUBE with them.

They declare the settings that CUBE reads from django.conf.settings, and that only
local.py and production.py set. Their values are placeholders. A setting read through
an untyped object needs none, as connect_storage reads the storage ones. They are left
out of common.py, so a settings module that forgets one fails where it is read.
"""

from .common import *  # noqa

STORAGE_ENV = ""
CHRIS_STORE_URL = ""
CHRIS_SUPERUSER_PASSWORD = ""  # nosec B105 - a placeholder
NATS_ADDRESS = ""
PFDCM_ADDRESS = ""
DISABLE_USER_ACCOUNT_CREATION = False
