"""Swift storage manager module."""

import contextlib
import logging
import os
import threading
import time
from typing import Callable, Iterator, List, Optional, override

from swiftclient import Connection
from swiftclient.exceptions import ClientException

from core.storage.storagemanager import ObjectStorageManager, StorageObject

logger = logging.getLogger(__name__)


class SwiftManager(ObjectStorageManager):
    #: Swift's default listing limit: the most objects a listing request may ask for
    PAGE_SIZE = 10000

    def __init__(self, container_name, conn_params):
        self.container_name = container_name
        # swift storage connection parameters dictionary
        self.conn_params = conn_params
        # swift storage connection object
        self._conn = None

    def __get_connection(self):
        """Return the manager's connection to swift storage, made at the first call."""
        if self._conn is None:
            self._conn = self._new_connection()
        return self._conn

    def _new_connection(self, **params):
        """Return a new connection with the manager's parameters and the ones given."""
        # The ones given may be a storage URL and a token to start with. Making the
        # connection sends no request: it authenticates at its first one, where a
        # failure surfaces.
        return Connection(**self.conn_params, **params)

    @override
    def create_container(self):
        """Create the storage container."""
        conn = self.__get_connection()
        try:
            conn.put_container(self.container_name)
        except ClientException as e:
            logger.error(str(e))
            raise

    @override
    def _objects(
        self, prefix: str, limit: Optional[int] = None
    ) -> Iterator[StorageObject]:
        for page in self._pages(prefix, limit):
            for obj in page:
                yield StorageObject(obj["name"], obj["bytes"])

    def _pages(self, prefix: str, limit: Optional[int] = None) -> Iterator[List[dict]]:
        """Yield the objects whose names start with ``prefix``, a page at a time.

        Each object has its ``name``, ``bytes`` and so on. Each page is that of a
        listing request after the last one's last name. With ``limit`` there are that
        many objects in all at most.

        - Without ``limit`` a request takes a page of Swift's own size (its listing
          limit), and the listing ends with an empty page.
        - With ``limit`` a request asks for what is left of it, 10,000 at most. That is
          Swift's default listing limit: it refuses more than its own with a 412. The
          listing ends with a page shorter than asked.

        A request that fails is made again on its own, up to 5 tries in all, so nothing
        is listed twice.
        """
        conn = self.__get_connection()
        marker, left = "", limit

        while left is None or left > 0:
            asked = self.PAGE_SIZE if left is None else min(left, self.PAGE_SIZE)
            page = self._list(conn, prefix, marker, None if left is None else asked)
            if not page:
                return
            yield page
            if left is not None:
                if len(page) < asked:
                    return
                left -= len(page)
            marker = page[-1]["name"]

    def _list(
        self, conn: Connection, prefix: str, marker: str, limit: Optional[int]
    ) -> List[dict]:
        """Return one page of a listing, in up to 5 tries of its request."""
        attempt = 1
        while True:
            try:
                page: List[dict] = conn.get_container(
                    self.container_name, prefix=prefix, marker=marker, limit=limit
                )[1]
                return page
            except ClientException as e:
                logger.error(str(e))
                if attempt == 5:
                    raise
                attempt += 1
                time.sleep(0.4)

    @override
    def obj_exists(self, obj_path):
        """Return True/False if passed object exists in swift storage."""
        conn = self.__get_connection()
        for i in range(5):
            try:
                conn.head_object(self.container_name, obj_path)
            except ClientException as e:
                if e.http_status == 404:
                    return False
                else:
                    logger.error(str(e))
                    if i == 4:
                        raise
                    time.sleep(0.4)
            else:
                return True

    @override
    def upload_obj(self, swift_path, contents, content_type=None):
        """Upload an object (a file contents) into swift storage."""
        conn = self.__get_connection()
        for i in range(5):
            try:
                conn.put_object(
                    self.container_name,
                    swift_path,
                    contents=contents,
                    content_type=content_type,
                )
            except ClientException as e:
                logger.error(str(e))
                if i == 4:
                    raise
                time.sleep(0.4)
            else:
                break

    @override
    def download_obj(self, obj_path):
        """Download an object from swift storage."""
        conn = self.__get_connection()
        for i in range(5):
            try:
                resp_headers, obj_contents = conn.get_object(
                    self.container_name, obj_path
                )
            except ClientException as e:
                logger.error(str(e))
                if i == 4:
                    raise
                time.sleep(0.4)
            else:
                return obj_contents

    @override
    def copy_obj(self, obj_path, dest_path):
        """Copy an object to a new destination in swift storage."""
        # a missing object (404) raises at once (is_missing): no request made again
        self._copy(self.__get_connection(), obj_path, dest_path)

    @contextlib.contextmanager
    @override
    def _copier(self) -> Iterator[Callable[[str, str], None]]:
        """Yield the copy function of ``copy_objs``, with a connection per thread.

        Threads may not share a swiftclient ``Connection``. So each thread makes its own
        at its first copy, and all are closed when the copies end. They start with the
        storage URL and the token of the manager's connection, so that the threads do
        not each ask Swift for one.

        A manager's connection with no token gets one with a HEAD of the account. The
        swiftclient library tries a request again, with backoff, when it or the
        authentication before it meets a connection error or a 5xx answer. It does so
        with the v1 authentication CUBE's settings use, but not for a bare
        ``get_auth``. When Swift refuses an expired token, swiftclient authenticates
        that connection again and makes the request once more.
        """
        conn = self.__get_connection()
        if not (conn.url and conn.token):
            conn.head_account()
        auth = {"preauthurl": conn.url, "preauthtoken": conn.token}
        local, connections = threading.local(), []

        def copy(obj_path, dest_path):
            thread_conn = getattr(local, "conn", None)
            if thread_conn is None:
                thread_conn = local.conn = self._new_connection(**auth)
                connections.append(thread_conn)
            self._copy(thread_conn, obj_path, dest_path)

        try:
            yield copy
        finally:
            for thread_conn in connections:
                thread_conn.close()

    def _copy(self, conn, obj_path, dest_path):
        """Copy an object as ``copy_obj`` does, on a given connection."""
        dest = os.path.join("/" + self.container_name, dest_path.lstrip("/"))
        for i in range(5):
            try:
                conn.copy_object(self.container_name, obj_path, dest)
            except ClientException as e:
                if self.is_missing(e):
                    raise
                logger.error(str(e))
                if i == 4:
                    raise
                time.sleep(0.4)
            else:
                break

    @override
    def delete_obj(self, obj_path):
        """Delete an object from swift storage.

        One that is not there (404) counts as deleted.
        """
        conn = self.__get_connection()
        for i in range(5):
            try:
                conn.delete_object(self.container_name, obj_path)
            except ClientException as e:
                if e.http_status == 404:
                    return
                logger.error(str(e))
                if i == 4:
                    raise
                time.sleep(0.4)
            else:
                break

    @override
    def is_missing(self, error: Exception) -> bool:
        return isinstance(error, ClientException) and error.http_status == 404
