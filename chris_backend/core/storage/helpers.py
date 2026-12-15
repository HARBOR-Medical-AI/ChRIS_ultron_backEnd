from typing import Dict, Any, Iterator
from tempfile import TemporaryDirectory
import unittest.mock
from contextlib import contextmanager

from core.storage.storagemanager import StorageManager
from core.storage.swiftmanager import SwiftManager
from core.storage.plain_fs import FilesystemManager
from core.storage.s3manager import S3Manager


def connect_storage(settings: Any) -> StorageManager:
    """Return a manager for the storage configured by settings.

    :param settings: django.conf.settings object
    :returns: a manager for the storage configured by settings
    """
    storage_name = __get_storage_name(settings)
    if storage_name == "SwiftStorage":
        return SwiftManager(
            settings.SWIFT_CONTAINER_NAME, settings.SWIFT_CONNECTION_PARAMS
        )
    elif storage_name == "FileSystemStorage":
        return FilesystemManager(settings.MEDIA_ROOT)
    elif storage_name == "S3Boto3Storage":
        return S3Manager(settings.S3_BUCKET_NAME, settings.S3_CONNECTION_PARAMS)
    raise ValueError(f"Unsupported storage system: {storage_name}")


def verify_storage_connection(**kwargs: Any) -> None:
    """Raise an exception if the storage connection or configuration is wrong."""
    # Creating the container (or finding it there) is the first call to the storage. A
    # wrong connection or configuration raises there.
    settings = _DummySettings(kwargs)
    storage_manager = connect_storage(settings)
    storage_manager.create_container()


@contextmanager
def mock_storage(target_settings: Any) -> Iterator[FilesystemManager]:
    """Point a settings object's storage at a temporary folder, for tests only.

    The settings are patched (``unittest.mock.patch.multiple``) until the context exits.

    :param target_settings: a django.conf settings object
    :returns: a FilesystemManager for the temporary directory
    """
    with TemporaryDirectory() as tmp_dir:
        settings: Dict[str, Any] = {
            "STORAGES": {"default": {"BACKEND": "fake.FileSystemStorage"}},
            "MEDIA_ROOT": tmp_dir,
        }
        with unittest.mock.patch.multiple(target_settings, **settings):
            yield FilesystemManager(tmp_dir)


class _DummySettings:
    def __init__(self, settings_dict: Dict[str, Any]) -> None:
        for k, v in settings_dict.items():
            setattr(self, k, v)


def __get_storage_name(settings: Any) -> str:
    backend: str = settings.STORAGES["default"]["BACKEND"]
    return backend.rsplit(".", maxsplit=1)[-1]
