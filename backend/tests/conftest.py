"""Shared test setup.

psycopg async needs a SelectorEventLoop on Windows, and anyio creates the loop
when a test starts, so the policy is set once here before collection.
"""

from __future__ import annotations

import asyncio
import sys

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

import pytest  # noqa: E402


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
