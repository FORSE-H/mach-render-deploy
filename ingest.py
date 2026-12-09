#!/usr/bin/env python3
"""ingest.py — composition root: build a fresh catalogue DuckDB from seeds.

This is the only module that wires concrete adapters (httpx, GitHub, DuckDB)
into the core pipeline. It always builds a brand-new database file and swaps it
into place atomically, so a live reader is never writing the file it serves —
the rebuildable-cache / build-then-swap model in miniature.

`build_catalog` does the work against injected ports and is exercised by tests
with a fake forge client; `main` supplies the real ones.

Usage:
    uv run python ingest.py
    uv run python ingest.py --seeds data/seeds.csv --db data/mach.duckdb
    uv run python ingest.py --token $GITHUB_TOKEN
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from adapters.store import DuckDbStore
from core import catalog
from core.embedding import Embedder, embedding_text
from core.harvest import harvest_seed_from_sources
from core.ports import SignalSource
from core.scoring import health_fields, judgement_fields
from core.seeds import Seed, read_seeds_csv
from core.sources import SOURCES

_ROOT = Path(__file__).parent
_DEFAULT_SEEDS = _ROOT / "data" / "seeds.csv"
_DEFAULT_DB = _ROOT / "data" / "mach.duckdb"


def select_seeds(seeds: list[Seed], ids: list[str]) -> list[Seed]:
    """Return only the seeds whose identifier is in `ids`, preserving CSV order.

    Fails loud (ValueError) if any requested id is not in the seed list, so a
    typo never silently builds a smaller catalogue. Pure (no store/network), so
    it is unit-tested without DuckDB.

    Note on semantics: ingest always builds a FRESH database (see `_build_to`),
    so a filtered run produces a DB containing ONLY the requested entries. That
    is intended for a DEV/TEST build to a throwaway --db path — never the served
    DB. `main` enforces that by refusing --ids against the canonical DB path
    unless explicitly allowed."""
    wanted = [i.strip() for i in ids if i.strip()]
    known = {s.identifier for s in seeds}
    missing = [i for i in wanted if i not in known]
    if missing:
        raise ValueError(f"--ids: unknown identifier(s) not in seeds: {', '.join(sorted(missing))}")
    wanted_set = set(wanted)
    return [s for s in seeds if s.identifier in wanted_set]


def build_catalog(
    store: DuckDbStore,
    seeds: list[Seed],
    sources: list[SignalSource],
    embedder: Embedder | None = None,
    prior_db: Path | None = None,
) -> int:
    """Populate a store from seeds: sources, seeds, harvested facts+lineage, and
    (if an embedder is given) one search embedding per entry.

    `sources` is the list of signal sources to harvest from (GitHub, PyPI, HF,
    ...); each seed is enriched by all of them. Returns total fields written.

    `prior_db`, if given, is the previous build's DB: its facts + change-history
    are seeded in first, so write_fields diffs against real previous values and
    the change-history accumulates across runs instead of resetting every build.
    """
    store.create_schema()
    if prior_db is not None:
        carried = store.seed_prior_state(prior_db)
        if carried:
            print(f"  carried forward {carried} change-history rows from {prior_db}")
    store.upsert_sources(SOURCES)
    store.upsert_seeds(seeds)
    fields = sum(harvest_seed_from_sources(seed, sources, store) for seed in seeds)
    score_entries(store)
    if embedder is not None:
        embed_entries(store, embedder)
    store.write_meta(embedder_model=getattr(embedder, "model_name", None))
    return fields


def score_entries(store: DuckDbStore) -> int:
    """Score each entry from its harvested facts and store the judgement as
    lineage-bearing facts. Returns the number of entries scored."""
    scored = 0
    for seed in store.list_seeds():
        entry = catalog.get_entry(store, seed.identifier)
        if entry is None:
            continue
        fields = judgement_fields(entry) + health_fields(entry)
        if fields:
            store.write_fields(seed.identifier, fields)
            scored += 1
    return scored


def embed_entries(store: DuckDbStore, embedder: Embedder) -> int:
    """Build one embedding per entry from its trusted text. Returns count."""
    pairs = [
        (entry, embedding_text(entry))
        for seed in store.list_seeds()
        if (entry := catalog.get_entry(store, seed.identifier)) is not None
    ]
    vectors = embedder.embed([text for _, text in pairs])
    for (entry, text), vector in zip(pairs, vectors):
        store.write_embedding(entry.identifier, text, vector)
    return len(vectors)


def _build_to(
    db_path: Path,
    seeds: list[Seed],
    sources: list[SignalSource],
    embedder: Embedder | None = None,
    prior_db: Path | None = None,
) -> int:
    """Build into a fresh temp file beside db_path, then swap it into place.

    `prior_db` (the previous build's DB) seeds change-history + prior facts into
    the fresh build, so deviations accumulate across runs. Defaults to db_path
    itself when it exists, so a local re-run carries its own history forward with
    no extra flags; pass an explicit path (e.g. a downloaded release asset) in CI.
    """
    tmp_path = db_path.with_suffix(db_path.suffix + ".build")
    tmp_path.unlink(missing_ok=True)

    if prior_db is None and db_path.exists():
        prior_db = db_path  # carry the DB we're about to replace

    store = DuckDbStore.open(tmp_path)
    try:
        fields = build_catalog(store, seeds, sources, embedder, prior_db=prior_db)
    finally:
        store.close()

    os.replace(tmp_path, db_path)  # atomic swap
    return fields


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seeds", type=Path, default=_DEFAULT_SEEDS)
    parser.add_argument("--db", type=Path, default=_DEFAULT_DB)
    parser.add_argument("--token", default=os.environ.get("GITHUB_TOKEN"))
    parser.add_argument("--no-embed", action="store_true", help="Skip embeddings")
    parser.add_argument(
        "--repo-only", action="store_true", help="GitHub only (skip PyPI/HuggingFace)"
    )
    parser.add_argument(
        "--ids",
        default="",
        help="Comma-separated seed identifiers to harvest a SUBSET (dev/test). "
        "Builds a fresh DB with ONLY these entries, so it must target a "
        "throwaway --db path, not the canonical one (use --allow-partial-db "
        "to override).",
    )
    parser.add_argument(
        "--allow-partial-db",
        action="store_true",
        help="Permit --ids to write the canonical DB path (normally refused, "
        "since a filtered fresh build would drop every other entry).",
    )
    parser.add_argument(
        "--prior-db",
        type=Path,
        default=None,
        help="Previous build's DB to carry change-history + prior facts from, so "
        "deviations accumulate across runs. Defaults to --db itself when it "
        "exists; in CI (DB off Git) point this at the downloaded release asset. "
        "Fails open: a missing/corrupt prior DB just builds fresh.",
    )
    args = parser.parse_args()

    ids = [i for i in args.ids.split(",") if i.strip()] if args.ids else []
    if ids and args.db == _DEFAULT_DB and not args.allow_partial_db:
        parser.error(
            "--ids builds a partial (subset-only) database; refusing to write the "
            f"canonical DB {args.db}. Point --db at a throwaway path for a targeted "
            "dev/test run, or pass --allow-partial-db if you really mean to."
        )

    import httpx

    from adapters.bitbucket_client import BitbucketClient
    from adapters.codeberg_client import CodebergClient
    from adapters.discovery_client import DiscoveryClient
    from adapters.github_client import GitHubClient
    from adapters.gitlab_client import GitLabClient
    from adapters.huggingface_client import HuggingFaceClient
    from adapters.openalex_client import OpenAlexClient
    from adapters.openssf_client import OpenSSFClient
    from adapters.osv_client import OSVClient
    from adapters.pypi_client import PyPIClient
    from adapters.registry_clients import CondaClient, CranClient, NpmClient

    embedder = None
    if not args.no_embed:
        from adapters.minilm_embedder import MiniLMEmbedder

        embedder = MiniLMEmbedder()

    from core.harvest import DiscoveryEnrichedSource, MultiForgeSource

    seeds = read_seeds_csv(args.seeds)
    if ids:
        seeds = select_seeds(seeds, ids)  # raises on an unknown id (fail loud)
    with httpx.Client(follow_redirects=True) as http:
        # One source routes each repo URL to the forge that recognises its host.
        # The GitHub token (if any) is only sent to GitHub; the others are read
        # anonymously (their public rate limits are ample for a weekly harvest).
        forges = [
            GitHubClient(http, token=args.token),
            GitLabClient(http),
            CodebergClient(http),
            BitbucketClient(http),
        ]
        sources: list[SignalSource] = [MultiForgeSource(forges)]
        if not args.repo_only:
            # Discovery reads each repo's own files to find package names / ids,
            # then enriches from conda-forge / npm / CRAN in the same pass. The
            # legacy PyPI/HF sources (seed-inferred) still run alongside it.
            sources += [
                DiscoveryEnrichedSource(
                    DiscoveryClient(http),
                    conda=CondaClient(http),
                    npm=NpmClient(http),
                    cran=CranClient(http),
                    openalex=OpenAlexClient(http),
                    openssf=OpenSSFClient(http),
                    osv=OSVClient(http),
                ),
                PyPIClient(http),
                HuggingFaceClient(http),
            ]
        fields = _build_to(args.db, seeds, sources, embedder, prior_db=args.prior_db)

    embed_note = "no embeddings" if args.no_embed else "with embeddings"
    src_note = "github" if args.repo_only else "github+pypi+hf"
    scope = f"targeted subset: {', '.join(ids)}" if ids else "all seeds"
    print(
        f"Built {args.db}: {len(seeds)} seeds ({scope}), {fields} fields "
        f"from {src_note} ({embed_note})."
    )


if __name__ == "__main__":
    main()
