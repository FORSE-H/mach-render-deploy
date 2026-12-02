"""catalog.search clamps the caller-supplied `limit` to a sane range, so an
MCP or REST caller cannot request an unbounded result set. Search is in-memory
brute-force cosine, so this is a defensive bound, not a correctness fix."""

from core import catalog


class _Embedder:
    def embed(self, texts):
        return [[0.0]]


class _RecordingStore:
    """Records the `limit` that reaches search_similar; returns no rows."""

    def __init__(self):
        self.got_limit = None

    def search_similar(self, query_vector, *, limit, category=None):
        self.got_limit = limit
        return []


def test_search_limit_clamped_to_max():
    store = _RecordingStore()
    catalog.search(store, _Embedder(), "q", limit=10_000_000)
    assert store.got_limit == catalog._MAX_SEARCH_LIMIT  # 100


def test_search_limit_within_range_is_unchanged():
    store = _RecordingStore()
    catalog.search(store, _Embedder(), "q", limit=7)
    assert store.got_limit == 7


def test_search_limit_floor_is_one():
    store = _RecordingStore()
    catalog.search(store, _Embedder(), "q", limit=0)
    assert store.got_limit == 1


def test_blank_query_returns_no_hits_without_touching_store():
    store = _RecordingStore()
    assert catalog.search(store, _Embedder(), "   ", limit=5) == []
    assert store.got_limit is None  # short-circuited before search_similar
