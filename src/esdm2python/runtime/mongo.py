"""The connection to the read store: MongoDB holds every read model, the subscriptions' cursors
and statuses, the process instances and the inbound call log."""

from __future__ import annotations

import os

from pymongo import MongoClient

# the database of every read row, cursor, status and process instance, on both roles
READ_DATABASE = "app"
# a call that finds no server of the read store in this time fails as unavailable
READ_STORE_DEADLINE_MS = 5_000
# never the driver's unbounded waits; it has no life time of a connection, its idle time stands in
BOUNDS = {
    "maxPoolSize": 100,
    "waitQueueTimeoutMS": 5_000,
    "maxIdleTimeMS": 30_000,
    "connectTimeoutMS": 10_000,
    "socketTimeoutMS": 10_000,
    "serverSelectionTimeoutMS": READ_STORE_DEADLINE_MS,
}
_client: MongoClient | None = None


def get_db():
    global _client
    if _client is None:
        _client = MongoClient(os.environ.get("MONGO_URL", "mongodb://readstore:27017"), **BOUNDS)
    return _client[os.environ.get("MONGO_DB", READ_DATABASE)]


def probe() -> None:
    """A real authenticated call on the app's database (a ping needs no credentials)."""
    get_db().list_collection_names()
