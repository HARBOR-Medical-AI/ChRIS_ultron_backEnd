# The import registers the models of collectionjson's tests. Migration 0001 creates
# their tables in every database, so makemigrations must keep seeing them.
from collectionjson.tests.models import Dummy, Person, Employee, Simple  # noqa: F401
