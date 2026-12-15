"""Mac test runs use Python 3.9, where asyncio.run() leaves no current event loop behind and code that calls
asyncio.get_event_loop() then fails. Give every test a fresh loop (the server's Python 3.12 doesn't need it)."""
import asyncio

import pytest


@pytest.fixture(autouse=True)
def _fresh_event_loop():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    yield
    loop.close()
    asyncio.set_event_loop(None)
