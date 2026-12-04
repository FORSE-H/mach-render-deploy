"""Live, over-the-wire smoke test of the DEPLOYED MCP server.

Everything else tests the code in-process; this is the only test that catches the
*running* service being down, mis-mounted, or returning the wrong tool surface —
the gap that let a Dockerfile bug reach prod once (unit tests never boot the app).

Opt-in (marked `slow`, excluded by the default `-m 'not slow'`) because it needs
the network and wakes a free Render dyno (first call can take ~30-60s):

    uv run python -m pytest tests/test_mcp_live.py -m slow -v

Override the target with MACH_MCP_URL=... (e.g. a PR preview or localhost).
"""

from __future__ import annotations

import os

import pytest

MCP_URL = os.environ.get("MACH_MCP_URL", "https://mach-render-deploy.onrender.com/mcp")

pytestmark = pytest.mark.slow


def _client():
    pytest.importorskip("fastmcp")
    from fastmcp import Client

    # Generous read timeout: the free dyno may cold-start on the first call.
    return Client(MCP_URL, timeout=90)


@pytest.mark.anyio
async def test_live_server_exposes_the_five_tools():
    async with _client() as c:
        names = {t.name for t in await c.list_tools()}
    assert names == {
        "list_entries",
        "get_entry",
        "get_history",
        "search_catalog",
        "explain_scoring",
    }, f"deployed tool surface changed: {sorted(names)}"


@pytest.mark.anyio
async def test_live_list_entries_returns_real_catalog():
    async with _client() as c:
        res = await c.call_tool("list_entries", {"category": "software"})
    data = res.data
    assert isinstance(data, list) and len(data) > 10  # the catalog really has entries
    assert {"identifier", "name", "category"} <= set(data[0])


@pytest.mark.anyio
async def test_live_search_and_lineage():
    async with _client() as c:
        hits = (await c.call_tool("search_catalog", {"query": "medical imaging", "limit": 3})).data
        assert len(hits) >= 1
        first = hits[0]["identifier"]
        entry = (await c.call_tool("get_entry", {"identifier": first})).data
    # Every served entry carries its harvested facts with a source (lineage).
    assert entry["identifier"] == first
    assert isinstance(entry["facts"], list)
    if entry["facts"]:
        assert "source_id" in entry["facts"][0]


@pytest.fixture
def anyio_backend():
    return "asyncio"
