from contextlib import AsyncExitStack

import httpx
import pytest_asyncio


@pytest_asyncio.fixture
async def http_client():
    # A client left open fails its test under filterwarnings = error, whenever the GC gets to it
    async with AsyncExitStack() as stack:
        def make(timeout: float) -> httpx.AsyncClient:
            client = httpx.AsyncClient(timeout=timeout)  # clock: test_hang_guard
            stack.push_async_callback(client.aclose)
            return client
        yield make
