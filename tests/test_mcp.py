"""MCP edge — the 5 tools wrap core.catalog and return structured, lineage-aware
data. These run FastMCP's in-process client (no HTTP, no DuckDB, no network): a
tiny in-memory store drives the tools, so they're fast and deterministic.

This covers the tool surface render-deploy actually serves. The live, over-the-wire
check against the deployed /mcp is tests/test_mcp_live.py (opt-in); the real image
is booted and MCP-probed in .github/workflows/docker-smoke.yml.
"""

from __future__ import annotations

import asyncio

import pytest


# ── in-memory store (mirrors test_usage._FakeStore, with facts + search) ──────
class _Store:
    def __init__(self, seeds, facts=None, hits=None, history=None):
        self._seeds = seeds
        self._facts = facts or {}
        self._hits = hits or []
        self._history = history or {}

    def list_seeds(self):
        return self._seeds

    def get_seed(self, identifier):
        return next((s for s in self._seeds if s.identifier == identifier), None)

    def facts_with_sources(self, identifier):
        return self._facts.get(identifier, [])

    def history_for(self, identifier, field_name=None):
        return self._history.get(identifier, [])

    def search_similar(self, query_vector, *, limit, category=None):
        hits = self._hits if category is None else [h for h in self._hits if h[2] == category]
        return hits[:limit]


class _Embedder:
    def embed(self, texts):
        return [[0.0, 0.0] for _ in texts]


def _seed(identifier="x", category="software"):
    from core.seeds import Seed

    return Seed(identifier=identifier, name=identifier.title(), url="https://e", category=category)


def _store():
    return _Store(
        seeds=[_seed("tool-a", "software"), _seed("spec-b", "specs")],
        facts={"tool-a": [("license", "MIT", "github_api", "ok")]},
        hits=[("tool-a", "Tool-A", "software", 0.91), ("spec-b", "Spec-B", "specs", 0.42)],
    )


def _call(mcp, tool, args):
    from fastmcp import Client

    async def run():
        async with Client(mcp) as client:
            return await client.call_tool(tool, args)

    return asyncio.run(run())


# ── tests ────────────────────────────────────────────────────────────────────
def test_tools_are_registered():
    pytest.importorskip("fastmcp")
    from fastmcp import Client

    from edges.mcp.server import create_mcp

    async def run():
        async with Client(create_mcp(_store())) as client:
            return {t.name for t in await client.list_tools()}

    assert asyncio.run(run()) == {
        "list_entries",
        "get_entry",
        "get_history",
        "search_catalog",
        "explain_scoring",
    }


def test_list_entries_tool_and_category_filter():
    pytest.importorskip("fastmcp")
    from edges.mcp.server import create_mcp

    mcp = create_mcp(_store())
    assert {e["identifier"] for e in _call(mcp, "list_entries", {}).data} == {"tool-a", "spec-b"}
    specs = _call(mcp, "list_entries", {"category": "specs"}).data
    assert [e["identifier"] for e in specs] == ["spec-b"]


def test_get_entry_tool_includes_lineage():
    pytest.importorskip("fastmcp")
    from edges.mcp.server import create_mcp

    res = _call(create_mcp(_store()), "get_entry", {"identifier": "tool-a"})
    facts = {f["field_name"]: f for f in res.data["facts"]}
    assert facts["license"]["value"] == "MIT"
    assert facts["license"]["source_id"] == "github_api"


def test_get_entry_tool_returns_none_for_unknown():
    pytest.importorskip("fastmcp")
    from edges.mcp.server import create_mcp

    assert _call(create_mcp(_store()), "get_entry", {"identifier": "nope"}).data is None


def test_search_catalog_tool_ranks():
    pytest.importorskip("fastmcp")
    from edges.mcp.server import create_mcp

    mcp = create_mcp(_store(), _Embedder())
    res = _call(mcp, "search_catalog", {"query": "anything", "limit": 3})
    assert res.data[0]["identifier"] == "tool-a"  # highest similarity first


def test_search_catalog_tool_errors_without_embedder():
    pytest.importorskip("fastmcp")
    from fastmcp.exceptions import ToolError

    from edges.mcp.server import create_mcp

    with pytest.raises(ToolError):
        _call(create_mcp(_store()), "search_catalog", {"query": "x"})


def test_explain_scoring_tool_shape():
    pytest.importorskip("fastmcp")
    from edges.mcp.server import create_mcp

    res = _call(create_mcp(_store()), "explain_scoring", {"identifier": "tool-a"})
    assert set(res.data) >= {"identifier", "ring", "score", "scored", "reason", "rules_fired"}
    assert _call(create_mcp(_store()), "explain_scoring", {"identifier": "nope"}).data is None
