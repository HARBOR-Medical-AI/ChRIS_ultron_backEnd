from typing import Dict, Any, Iterator
from tempfile import TemporaryDirectory
import unittest.mock
from contextlib import contextmanager

from core.storage.storagemanager import StorageManager
from core.storage.swiftmanager import SwiftManager
from core.storage.plain_fs import FilesystemManager
from core.storage.s3manager import S3Manager


def connect_storage(settings: Any) -> StorageManager:
    """:param settings: django.conf.settings object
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
    """Create a ``StorageManager`` for the given settings. Raises an exception if the connection
    or configuration is wrong.

    If the connection works, then ``StorageManager.create_container`` is called.
    """
    settings = _DummySettings(kwargs)
    storage_manager = connect_storage(settings)
    storage_manager.create_container()


@contextmanager
def mock_storage(target_settings: Any) -> Iterator[FilesystemManager]:
    """For testing only.

    Uses ``unittest.mock.patch`` to configure a given settings object to use a temporary directory
    for ChRIS files storage.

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
