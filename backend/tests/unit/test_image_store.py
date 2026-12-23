"""The ImageStore (Plan C.8): the local folder and the S3-compatible store behave alike;
keys can't leave their folder; a failed delete raises so it can be queued; the local folder is
backend/uploads, made by the store itself (R10)."""

import io
import os
import subprocess
import sys
from pathlib import Path

import boto3
import pytest
from botocore.stub import Stubber

from app.storage.images import (
    LOCAL_ROOT,
    S3_CONNECT_TIMEOUT_S,
    S3_READ_TIMEOUT_S,
    S3_RETRIES,
    LocalImageStore,
    S3ImageStore,
    checked,
    image_key,
    s3_client,
)

pytestmark = pytest.mark.unit


async def test_local_put_get_and_delete_a_prefix(tmp_path):
    store = LocalImageStore(tmp_path)
    a, b, other = image_key(7), image_key(7), image_key(70)
    for key in (a, b, other):
        await store.put(key, key.encode())
    assert await store.get(a) == a.encode()
    assert await store.get("users/7/missing.jpg") is None
    assert await store.delete_prefix("users/7/") == 2  # not user 70's
    assert await store.get(a) is None and await store.get(other) == other.encode()


@pytest.mark.parametrize("key", ["../x.jpg", "/etc/passwd", "users/7/../8/a.jpg",
                                 "users\\7\\a.jpg", "users/7/a.png", "", "users//a.jpg"])
def test_keys_cant_leave_the_store(key):
    with pytest.raises(ValueError):
        checked(key)


def _s3():
    client = boto3.client("s3", endpoint_url="https://s3.example.test", region_name="auto",
                          aws_access_key_id="k", aws_secret_access_key="s")
    return client, Stubber(client)


async def test_s3_put_and_get():
    client, stub = _s3()
    stub.add_response("put_object", {}, {"Bucket": "b", "Key": "users/7/a.jpg",
                                         "Body": b"img", "ContentType": "image/jpeg"})
    stub.add_response("get_object", {"Body": io.BytesIO(b"img")},
                      {"Bucket": "b", "Key": "users/7/a.jpg"})
    stub.add_client_error("get_object", "NoSuchKey", http_status_code=404,
                          expected_params={"Bucket": "b", "Key": "users/7/b.jpg"})
    with stub:
        store = S3ImageStore(client, "b")
        await store.put("users/7/a.jpg", b"img")
        assert await store.get("users/7/a.jpg") == b"img"
        assert await store.get("users/7/b.jpg") is None
    stub.assert_no_pending_responses()


async def test_s3_deletes_every_page_of_a_prefix():
    client, stub = _s3()

    def page(keys, more):
        return {"Contents": [{"Key": k} for k in keys], "IsTruncated": more,
                **({"NextContinuationToken": "t"} if more else {})}

    stub.add_response("list_objects_v2", page(["users/7/a.jpg"], True),
                      {"Bucket": "b", "Prefix": "users/7/"})
    stub.add_response("delete_objects", {}, {"Bucket": "b", "Delete": {
        "Objects": [{"Key": "users/7/a.jpg"}], "Quiet": True}})
    stub.add_response("list_objects_v2", page(["users/7/b.jpg"], False),
                      {"Bucket": "b", "Prefix": "users/7/", "ContinuationToken": "t"})
    stub.add_response("delete_objects", {}, {"Bucket": "b", "Delete": {
        "Objects": [{"Key": "users/7/b.jpg"}], "Quiet": True}})
    with stub:
        assert await S3ImageStore(client, "b").delete_prefix("users/7/") == 2
    stub.assert_no_pending_responses()


async def test_s3_partial_delete_failure_raises():
    client, stub = _s3()
    stub.add_response("list_objects_v2", {"Contents": [{"Key": "users/7/a.jpg"}],
                                          "IsTruncated": False},
                      {"Bucket": "b", "Prefix": "users/7/"})
    stub.add_response("delete_objects", {"Errors": [{"Key": "users/7/a.jpg",
                                                     "Code": "AccessDenied"}]})
    with stub, pytest.raises(RuntimeError):
        await S3ImageStore(client, "b").delete_prefix("users/7/")


def test_the_local_store_makes_its_own_folder(tmp_path):
    root = tmp_path / "photos" / "here"
    LocalImageStore(root)
    assert root.is_dir()


def test_the_local_folder_is_backend_uploads_wherever_the_app_starts():
    """A relative folder put photos wherever uvicorn, a test or the CLI was started (R10)."""
    assert LOCAL_ROOT.is_absolute()
    assert LOCAL_ROOT == Path(__file__).resolve().parents[2] / "uploads"


def test_starting_the_app_makes_no_folder_where_it_starts(tmp_path):
    backend = Path(__file__).resolve().parents[2]
    subprocess.run([sys.executable, "-c", "import app.main"], cwd=tmp_path, check=True,
                   env={**os.environ, "PYTHONPATH": str(backend)}, capture_output=True)
    assert list(tmp_path.iterdir()) == []


def test_the_store_client_ends_a_silent_store_by_its_own_limits():
    """boto3's own are 60 s to connect, 60 s to read and several attempts: past the request
    that waits on a photo (R22)."""
    from types import SimpleNamespace

    cfg = s3_client(SimpleNamespace(url="https://r2.invalid", key="k", secret="s",
                                    region="auto")).meta.config
    # clock: test_scaled_limit
    assert (cfg.connect_timeout, cfg.read_timeout) == (S3_CONNECT_TIMEOUT_S, S3_READ_TIMEOUT_S)
    assert cfg.retries["total_max_attempts"] == 1  # boto3 retries none: S3ImageStore does
    assert (S3_CONNECT_TIMEOUT_S + S3_READ_TIMEOUT_S) * (S3_RETRIES + 1) <= 30
