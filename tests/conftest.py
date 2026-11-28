import asyncio
import sys
from collections.abc import Callable, Mapping

import pytest

pytest_plugins = ["tests.pg", "tests.unit.durable"]


def pytest_asyncio_loop_factories(
    config: pytest.Config, item: pytest.Item
) -> Mapping[str, Callable[[], asyncio.AbstractEventLoop]]:
    # psycopg's async mode can't run on Windows' default proactor loop
    if sys.platform == "win32":
        return {"selector": asyncio.SelectorEventLoop}
    return {"default": asyncio.new_event_loop}
