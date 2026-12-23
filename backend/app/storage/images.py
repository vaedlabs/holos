"""Account images (Plan C.8): a local folder in dev and tests, S3-compatible storage in
production. Keys are `users/{user_id}/{uuid}.jpg`; images from before P4.9 keep their
old keys, `images/{user_id}_{hex}.jpg`.

    store = get_image_store()                  # OBJECT_STORE_* empty → local folder
    key = image_key(user_id)                   # users/7/3f2a….jpg
    await store.put(key, data)
    data = await store.get(key)                # None if there is no such object
    await store.delete_prefix(f"users/{user_id}/")

No caller passes a key it got from a request: the routes build keys from the session's
user ID, and every key is checked here too (no "..", no leading slash).
"""

import re
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Protocol

import anyio

from app.config.settings import get_settings

# backend/uploads, wherever the app is started from: a path relative to the working directory
# put photos in a different folder for uvicorn, a test run and the CLI (R10)
LOCAL_ROOT = Path(__file__).resolve().parents[2] / "uploads"
# A fake run's own folder: its account ids start again at 1 with each fresh database, so
# in the dev folder deleting its user 1 would delete the dev user 1's photos (P5.7)
FAKE_ROOT = LOCAL_ROOT.with_name("uploads-e2e")
# The store is an outside service that can go silent: its limits end the wait with an error
# (R22), where a clock of Holos's own over the turn or the job used to. boto3's own are 60 s
# to connect, 60 s to read and several attempts. A photo is at most 5 MB, sent to a store in
# the database's region: seconds. At most 2 attempts of 5 + 10 s. Values: owner to set
S3_CONNECT_TIMEOUT_S = 5  # clock: photo_store
S3_READ_TIMEOUT_S = 10  # clock: photo_store
S3_RETRIES = 1  # after the first attempt, sent at once (_retried)
_KEY = re.compile(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*(?:\.jpg)?/?")


def image_key(user_id: int) -> str:
    return f"users/{user_id}/{uuid.uuid4().hex}.jpg"


def user_prefix(user_id: int) -> str:
    return f"users/{user_id}/"


def checked(key: str) -> str:
    if not _KEY.fullmatch(key) or ".." in key:
        raise ValueError(f"not an image key: {key!r}")
    return key


class ImageStore(Protocol):
    async def put(self, key: str, data: bytes) -> None: ...
    async def get(self, key: str) -> bytes | None: ...
    async def delete_prefix(self, prefix: str) -> int: ...


class LocalImageStore:
    def __init__(self, root: Path = LOCAL_ROOT):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)  # the store makes its own folder, when it's built

    def _path(self, key: str) -> Path:
        path = (self.root / checked(key)).resolve()
        if not path.is_relative_to(self.root.resolve()):
            raise ValueError(f"not an image key: {key!r}")
        return path

    async def put(self, key: str, data: bytes) -> None:
        path = self._path(key)

        def write() -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

        await anyio.to_thread.run_sync(write)

    async def get(self, key: str) -> bytes | None:
        path = self._path(key)
        return await anyio.to_thread.run_sync(
            lambda: path.read_bytes() if path.is_file() else None)

    async def delete_prefix(self, prefix: str) -> int:
        """Every object whose key starts with `prefix` (a folder ending in "/", or one
        key). A failure raises, so the caller can queue the prefix."""
        checked(prefix)

        def delete() -> int:
            found = [p for p in self.root.rglob("*") if p.is_file()
                     and p.relative_to(self.root).as_posix().startswith(prefix)]
            for path in found:
                path.unlink()
            return len(found)

        return await anyio.to_thread.run_sync(delete)


class S3ImageStore:
    """Any S3-compatible service through boto3 (the provider is chosen in P7.1), whose
    calls block: each runs in a worker thread."""

    def __init__(self, client, bucket: str):
        self._client = client
        self._bucket = bucket

    def _call(self, name: str, **params):
        """One call, and S3_RETRIES more at once if the store failed (not the request):
        boto3's own retries wait a random backoff first, a clock (R24, E097 #7)."""
        from botocore.exceptions import BotoCoreError, ClientError

        for attempt in range(S3_RETRIES + 1):  # ends: the last attempt
            try:
                return getattr(self._client, name)(Bucket=self._bucket, **params)
            except ClientError as error:
                status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
                if attempt == S3_RETRIES or not (status >= 500 or status == 429):
                    raise
            except BotoCoreError:  # a refused or lost connection, or a limit reached
                if attempt == S3_RETRIES:
                    raise
        raise AssertionError("unreachable")

    async def put(self, key: str, data: bytes) -> None:
        await anyio.to_thread.run_sync(lambda: self._call(
            "put_object", Key=checked(key), Body=data, ContentType="image/jpeg"))

    async def get(self, key: str) -> bytes | None:
        from botocore.exceptions import ClientError

        def read() -> bytes | None:
            try:
                return self._call("get_object", Key=checked(key))["Body"].read()
            except ClientError as error:
                if error.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                    return None
                raise

        return await anyio.to_thread.run_sync(read)

    async def delete_prefix(self, prefix: str) -> int:
        checked(prefix)

        def delete() -> int:
            count, token = 0, None
            while True:  # ends: the last listing page
                page = self._call("list_objects_v2", Prefix=prefix,
                                  **({"ContinuationToken": token} if token else {}))
                keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
                if keys:  # at most 1,000 per listing page, which is the delete limit
                    result = self._call("delete_objects",
                                        Delete={"Objects": keys, "Quiet": True})
                    if result.get("Errors"):
                        raise RuntimeError(f"{len(result['Errors'])} objects not deleted")
                    count += len(keys)
                if not page.get("IsTruncated"):
                    return count
                token = page["NextContinuationToken"]

        return await anyio.to_thread.run_sync(delete)


@lru_cache(maxsize=1)
def get_image_store() -> ImageStore:
    """S3-compatible when OBJECT_STORE_URL is set (B.3), else the local folder."""
    settings = get_settings()
    store = settings.object_store
    if settings.llm_mode == "fake":
        return LocalImageStore(FAKE_ROOT)  # never a real store: a fake run holds no secret
    if store is None:
        return LocalImageStore()
    return S3ImageStore(s3_client(store), store.bucket)


def s3_client(store):
    import boto3
    from botocore.config import Config
    from botocore.handlers import add_expect_header

    client = boto3.client(  # clock: photo_store
        "s3", endpoint_url=store.url, aws_access_key_id=store.key,
        aws_secret_access_key=store.secret, region_name=store.region,
        config=Config(connect_timeout=S3_CONNECT_TIMEOUT_S, read_timeout=S3_READ_TIMEOUT_S,
                      retries={"total_max_attempts": 1}))  # no retry of boto3's: _call's
    # "Expect: 100-continue" waits up to 1 s for the store before sending the body anyway:
    # a clock that decides nothing (R24); the photo goes with its headers
    client.meta.events.unregister("before-call.s3", add_expect_header)
    return client
