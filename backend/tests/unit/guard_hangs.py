"""Run by test_timeout_guard.py, never collected on its own (the name has no `test_`): a test
whose teardown waits for ever, after it failed and after it passed."""

import asyncio

import pytest_asyncio


@pytest_asyncio.fixture
async def never_finishes():
    yield
    await asyncio.Event().wait()  # a wait with no code to end it


async def test_that_fails(never_finishes):
    raise AssertionError("fails, then its teardown waits")


async def test_that_passes(never_finishes):
    pass
