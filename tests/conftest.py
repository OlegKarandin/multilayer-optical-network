# Shared fixtures land here as the suite grows.
import asyncio
import os
from pathlib import Path

import pytest

from multilayer_optical_network.model import self_check

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

# The model checks its own consistency throughout the suite. Set
# OPTICAL_NET_SELF_CHECK=0 to run without it (for timing).
self_check.ENABLED = os.environ.get("OPTICAL_NET_SELF_CHECK") != "0"


@pytest.fixture(autouse=True)
def _no_hidden_self_check_errors(request):
    """Fail a test whose self-check error was swallowed on the way up."""
    if request.node.get_closest_marker("no_self_check"):
        with self_check.switched(False):
            yield
        return
    yield
    hidden, self_check.raised[:] = list(self_check.raised), []
    assert not hidden, f"the model broke its own rules: {hidden}"


def call_tool(app, name, **kwargs):
    """Invoke a registered @app.tool() closure, sync or coroutine-aware."""
    tool = app._tool_manager._tools[name]
    result = tool.fn(**kwargs)
    if asyncio.iscoroutine(result):
        return asyncio.run(result)
    return result
