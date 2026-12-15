"""S3-compatible storage manager module.

Supports any S3-compatible backend: AWS S3, MinIO, Ceph RGW and SeaweedFS. Azure Blob
Storage works via S3Proxy gateway.

NOTE on boto3 >= 1.36.0 (January 2025): AWS enabled automatic CRC checksums on
PutObject and checksum validation on GetObject by default. This breaks all
S3-compatible services (MinIO, Ceph and S3Proxy among them) because their ETags are
not MD5 hashes. We disable this via botocore.config.Config below.
"""

import contextlib
import logging
import time
from itertools import batched
from typing import Any, AnyStr, Callable, Iterator, List, Optional, override

import boto3
from botocore.client import BaseClient
from botocore.config import Config
from botocore.exceptions import ClientError

from core.storage.storagemanager import ObjectStorageManager, StorageObject

logger = logging.getLogger(__name__)

# boto3 config for S3-compatible backends:
# - path addressing: required for non-AWS endpoints (no virtual-hosted bucket DNS)
# - checksum disabled: boto3 >= 1.36.0 auto-CRC breaks non-AWS S3 implementations
_S3_CLIENT_CONFIG = Config(
    s3={"addressing_style": "path"},
    request_checksum_calculation="when_required",
    response_checksum_validation="when_required",
)


class S3Manager(ObjectStorageManager):
    #: the most keys S3 returns in one listing request
    PAGE_SIZE = 1000
    #: the most keys one DeleteObjects request takes
    DELETE_BATCH = 1000

    def __init__(self, bucket_name: str, conn_params: dict):
        self.bucket_name = bucket_name
        self.conn_params = conn_params
        self._client = None

    def __get_client(self):
        """Connect to S3-compatible storage and return the client object."""
        if self._client is not None:
            return self._client
        for i in range(5):
            try:
                self._client = boto3.client(
                    "s3",
                    endpoint_url=self.conn_params.get("endpoint_url"),
                    aws_access_key_id=self.conn_params.get("access_key"),
                    aws_secret_access_key=self.conn_params.get("secret_key"),
                    region_name=self.conn_params.get("region_name", "us-east-1"),
                    config=_S3_CLIENT_CONFIG,
                )
            except ClientError as e:
                logger.error(str(e))
                if i == 4:
                    raise
                time.sleep(0.4)
            else:
                return self._client

    @override
    def create_container(self) -> None:
        """Create the S3 bucket if it does not already exist."""
        client = self.__get_client()
        try:
            client.head_bucket(Bucket=self.bucket_name)
        except ClientError as e:
            error_code = int(e.response["Error"]["Code"])
            if error_code == 404:
                create_kwargs: dict[str, Any] = {"Bucket": self.bucket_name}
                region = self.conn_params.get("region_name")
                if region and region != "us-east-1":
                    create_kwargs["CreateBucketConfiguration"] = {
                        "LocationConstraint": region
                    }
                client.create_bucket(**create_kwargs)
            else:
                logger.error(str(e))
                raise

    @override
    def _objects(
        self, prefix: str, limit: Optional[int] = None
    ) -> Iterator[StorageObject]:
        for page in self._pages(prefix, limit):
            for obj in page:
                yield StorageObject(obj["Key"], obj["Size"])

    def _pages(self, prefix: str, limit: Optional[int] = None) -> Iterator[List[dict]]:
        """Yield the objects whose keys start with ``prefix``, a page at a time.

        Each object has its ``Key``, ``Size`` and so on. Each page is that of a listing
        request. With ``limit`` there are that many objects in all at most. A request
        that fails is made again on its own (up to 5 tries), so nothing is listed twice.
        """
        client = self.__get_client()
        request: dict = {"Bucket": self.bucket_name, "Prefix": prefix}
        left = limit

        while left is None or left > 0:
            request["MaxKeys"] = (
                self.PAGE_SIZE if left is None else min(left, self.PAGE_SIZE)
            )
            resp = self._list(client, request)
            page = resp.get("Contents", [])
            if left is not None:
                left -= len(page)
            if page:
                yield page
            if not resp.get("IsTruncated"):
                return
            if not resp.get("NextContinuationToken"):
                raise ValueError(
                    f"The listing of {prefix} in bucket {self.bucket_name} "
                    f"is cut short without a continuation token"
                )
            request["ContinuationToken"] = resp["NextContinuationToken"]

    @staticmethod
    def _list(client: BaseClient, request: dict) -> dict:
        """Return the response to one listing request, tried up to 5 times."""
        attempt = 1
        while True:
            try:
                response: dict = client.list_objects_v2(**request)
                return response
            except ClientError as e:
                logger.error(str(e))
                if attempt == 5:
                    raise
                attempt += 1
                time.sleep(0.4)

    @override
    def obj_exists(self, file_path: str) -> bool:
        """Return True if an object exists at the exact key."""
        client = self.__get_client()
        attempt = 1
        while True:
            try:
                client.head_object(Bucket=self.bucket_name, Key=file_path)
                return True
            except ClientError as e:
                if e.response["Error"]["Code"] == "404":
                    return False
                logger.error(str(e))
                if attempt == 5:
                    raise
                attempt += 1
                time.sleep(0.4)

    @override
    def upload_obj(
        self, file_path: str, contents: AnyStr, content_type: Optional[str] = None
    ) -> None:
        """Upload data to S3 at the given key."""
        body = contents.encode("utf-8") if isinstance(contents, str) else contents
        client = self.__get_client()
        put_kwargs = {
            "Bucket": self.bucket_name,
            "Key": file_path,
            "Body": body,
        }
        if content_type:
            put_kwargs["ContentType"] = content_type
        for i in range(5):
            try:
                client.put_object(**put_kwargs)
            except ClientError as e:
                logger.error(str(e))
                if i == 4:
                    raise
                time.sleep(0.4)
            else:
                break

    @override
    def download_obj(self, file_path: str) -> bytes:
        """Download object data from S3."""
        client = self.__get_client()
        attempt = 1
        while True:
            try:
                resp = client.get_object(Bucket=self.bucket_name, Key=file_path)
                data: bytes = resp["Body"].read()
                return data
            except ClientError as e:
                logger.error(str(e))
                if attempt == 5:
                    raise
                attempt += 1
                time.sleep(0.4)

    @override
    def copy_obj(self, src: str, dst: str) -> None:
        """Copy an object within the same bucket.

        One that is not there raises at once (``is_missing``): no request is made again
        for it.
        """
        client = self.__get_client()
        copy_source = {"Bucket": self.bucket_name, "Key": src}
        for i in range(5):
            try:
                client.copy_object(
                    Bucket=self.bucket_name,
                    Key=dst,
                    CopySource=copy_source,
                )
            except ClientError as e:
                if self.is_missing(e):
                    raise
                logger.error(str(e))
                if i == 4:
                    raise
                time.sleep(0.4)
            else:
                break

    @contextlib.contextmanager
    @override
    def _copier(self) -> Iterator[Callable[[str, str], None]]:
        """Yield the single-object copy for ``copy_objs``, once the client is made."""
        # A boto3 client may be shared by threads, but not made by several at once. So
        # it is made here, in the calling thread, before any copy.
        self.__get_client()
        yield self.copy_obj

    @override
    def delete_obj(self, file_path: str) -> None:
        """Delete an object from S3.

        One that is not there counts as deleted. S3 itself answers so, and some
        S3-compatible services answer 404.
        """
        client = self.__get_client()
        for i in range(5):
            try:
                client.delete_object(Bucket=self.bucket_name, Key=file_path)
            except ClientError as e:
                if self.is_missing(e):
                    return
                logger.error(str(e))
                if i == 4:
                    raise
                time.sleep(0.4)
            else:
                break

    @override
    def is_missing(self, error: Exception) -> bool:
        return isinstance(error, ClientError) and error.response.get("Error", {}).get(
            "Code"
        ) in ("404", "NoSuchKey")

    @override
    def delete_path(self, path: str) -> None:
        """Delete the object at ``path`` and every object under the folder ``path``.

        It sends 1,000 keys per DeleteObjects request (its limit), as the listing goes.
        A key that S3 reports it could not delete, in a request that itself succeeded,
        raises once the others are deleted.
        """
        client = self.__get_client()
        failed = []

        for objs in batched(self._tree(path), self.DELETE_BATCH):
            delete_keys = [{"Key": obj.path} for obj in objs]
            for i in range(5):
                try:
                    resp = client.delete_objects(
                        Bucket=self.bucket_name,
                        Delete={"Objects": delete_keys, "Quiet": True},
                    )
                except ClientError as e:
                    logger.error(str(e))
                    if i == 4:
                        raise
                    time.sleep(0.4)
                else:
                    failed += [
                        e
                        for e in resp.get("Errors", [])
                        if e.get("Code") != "NoSuchKey"
                    ]
                    break
        if failed:
            keys = ", ".join(f"{e.get('Key')} ({e.get('Code')})" for e in failed[:5])
            raise OSError(f"S3 did not delete {len(failed)} objects of {path}: {keys}")
