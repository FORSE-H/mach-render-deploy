"""HarvestedField — a single harvested value bound to its provenance.

This is the core data structure of MACH's trust model. Every fact the harvester
produces is a (field_name, value) pair that *carries where it came from*: which
source, when it was fetched, and the raw response fragment it was derived from.

Keeping value and provenance together in one object (rather than as parallel
data the caller must coordinate) is deliberate — it makes it impossible to store
a fact without its lineage. The store splits this into the entry_facts and
field_provenance rows; callers never assemble provenance by hand.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

FetchStatus = Literal["ok", "not_found", "rate_limited", "error"]


# --- change-history tiers ----------------------------------------------------
# A field's current value and lineage are ALWAYS stored (entry_facts +
# field_provenance). Change-history is different: it should record meaningful
# editorial deviations (a licence changing, a repo going archived, a judgement
# flipping), not high-churn counters that move every harvest. Star and download
# counts changing weekly is not a "deviation" a reader wants in a change log.
#
# This is a DENYLIST, not an allowlist: a field is history-tracked by default,
# and only the known high-churn counters are excluded. Failing toward recording
# is the honest default for a lineage system — a new meaningful field is tracked
# automatically, and only noise has to be named here.
HIGH_CHURN_FIELDS: frozenset[str] = frozenset(
    {
        "repo_stars",
        "stars_count",
        "repo_forks",
        "forks_count",
        "repo_open_issues",
        "open_issues_count",
        "watchers",
        "repo_last_commit",
        "repo_size_kb",
        "repo_topics",
        "citations",
        "ssf_score",
        "ssf_date",
        "score",
    }
)

# Any field whose name ends in "downloads" (hf_downloads, pypi_downloads,
# npm_downloads, cran_downloads, conda_downloads, registry_downloads, …) is a
# high-churn counter too.
_DOWNLOADS_RE = re.compile(r"downloads$", re.IGNORECASE)


def is_history_tracked(field_name: str) -> bool:
    """True if a change in this field should be recorded in change-history.

    High-churn counters (stars, forks, downloads, issue counts, security scores)
    are excluded so the change log stays a record of meaningful deviations.
    """
    if field_name in HIGH_CHURN_FIELDS:
        return False
    if _DOWNLOADS_RE.search(field_name):
        return False
    return True


@dataclass(frozen=True)
class HarvestedField:
    field_name: str
    """Stable field key, e.g. 'repo_stars', 'license', 'downloads'."""

    value: str | None
    """The harvested value, stringified. None means 'source had no value'
    (a meaningful, recordable fact — distinct from a field never fetched)."""

    source_id: str
    """Which source produced this, e.g. 'github_api'. Maps to metadata_sources."""

    raw_value: str
    """JSON-serialised fragment of the original source response this value came
    from — the auditability payload that answers 'prove it'."""

    harvested_at: datetime
    """When this value was fetched. Set by the harvester at fetch time."""

    fetch_status: FetchStatus = "ok"
    """Outcome of the fetch. 'ok' = real value. 'not_found' = source checked,
    nothing there (an honest negative, e.g. no PyPI package). 'rate_limited' /
    'error' = could not determine, value should not be trusted as absence."""
