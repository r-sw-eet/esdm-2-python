"""Both roles run one image built once, and a read-model row never goes back to an older event
when an event is handled again after a restart (1001 M13)."""

from __future__ import annotations

import types
import uuid

import pytest
import yaml

from support import ADAPTERS, MONGO, files


@pytest.mark.parametrize("adapter", ADAPTERS, ids=["python", "python-esdb"])
def test_api_and_worker_name_the_same_built_image(adapter):
    # catches two separately built images for the roles (a worker running other code than the api)
    services = yaml.safe_load(files(adapter, "library")["compose.yaml"])["services"]
    api, worker = services["api"], services["worker"]
    assert api["image"] == worker["image"] == "${COMPOSE_PROJECT_NAME:-library}-app"
    assert api.get("build") == worker.get("build") == "."


@pytest.mark.skipif(not MONGO, reason="ESDM2PYTHON_TEST_MONGO not set")
def test_a_row_handled_at_5_then_7_then_5_again_keeps_the_state_of_7():
    # catches an upsert or delete that applies an event older than the one the row holds
    pymongo = pytest.importorskip("pymongo")
    mongo = types.ModuleType("mongo_under_test")
    exec(compile(files(ADAPTERS[0], "library")["shared/mongo.py"], "shared/mongo.py", "exec"), mongo.__dict__)
    client = pymongo.MongoClient(MONGO, serverSelectionTimeoutMS=5000)
    collection = client[f"t{uuid.uuid4().hex[:10]}"]["rm_rows"]
    try:
        key = {"_id": "a"}
        assert mongo.upsert(collection, key, {"title": "five"}, 5)
        assert mongo.upsert(collection, key, {"title": "seven"}, 7)
        assert not mongo.upsert(collection, key, {"title": "five"}, 5)
        assert not mongo.upsert(collection, key, {"title": "five"}, 5, create=False)
        mongo.delete(collection, key, 5)
        row = collection.find_one(key)
        assert (row["title"], row["_position"]) == ("seven", 7)
        mongo.delete(collection, key, 8)
        assert collection.find_one(key) is None
    finally:
        client.drop_database(collection.database.name)
