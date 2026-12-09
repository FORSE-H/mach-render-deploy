#!/usr/bin/env python3
"""checkpoint_usage.py — fold the live MCP usage tally into a durable file.

WHY THIS EXISTS
---------------
The served container keeps its MCP tool-call tally in memory (see
``core/usage.py``). Render's free tier rebuilds the container filesystem from
the image on every deploy, and sleeps it between requests, so that tally is
"calls since this container booted" and is lost whenever the container is
replaced. The catalogue DuckDB cannot hold the counts either: it is opened
read-only for serving and atomically replaced by each harvest, so anything
written into it would be discarded.

So the durable store is this repo: a small JSON file, committed by CI.

THE MERGE PROBLEM
-----------------
``/stats`` reports only the CURRENT container's counts, alongthe ``since``
timestamp of when that container started counting. A checkpoint that simply
overwrote the file would make the published total *drop* every time the service
redeployed, because a fresh container starts from zero.

So the file keeps two parts per tool:

  retired[tool]  — the summed final counts of every container we have seen
                   retire (i.e. containers whose ``since`` is no longer live)
  live           — the counts of the container that is up right now, plus the
                   ``since`` that identifies it

and the published total is ``retired + live``. When a poll returns a ``since``
that differs from the stored one, the stored ``live`` counts belonged to a
container that has now gone, so they fold into ``retired`` before the new
container's counts become ``live``.

This is still lossy at the edges: calls served between the last checkpoint and
a redeploy are never observed, so the totals are a floor, not an exact count.
That is honest for a usage pulse and is stated in the file itself and in the
site copy.

PRIVACY
-------
Exactly what ``/stats`` exposes and nothing more: per-tool call counts and a
last-called timestamp. No caller identity, no arguments, no per-request record.

USAGE
-----
    python scripts/checkpoint_usage.py \
        --url https://mach-catalog.onrender.com/stats \
        --out data/usage.json

Exit codes: 0 on success (file written or already current), 0 when the service
could not be reached (a sleeping or failing API must never fail the harvest),
and 1 only on a genuine bad-data or write error.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_TIMEOUT = 90  # generous: the free tier cold-starts in ~50s


def fetch_stats(url: str, timeout: int = _TIMEOUT) -> dict[str, Any] | None:
    """GET the /stats payload. Returns None if the service cannot be reached.

    A sleeping, redeploying or broken API is an expected condition here, not an
    error: the checkpoint simply has nothing new to fold in this week.
    """
    req = urllib.request.Request(url, headers={"User-Agent": "mach-usage-checkpoint"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (fixed https URL)
            if resp.status != 200:
                print(f"::warning::{url} returned HTTP {resp.status}; nothing to checkpoint")
                return None
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"::warning::could not reach {url} ({exc}); nothing to checkpoint")
        return None
    except ValueError as exc:
        print(f"::warning::{url} did not return JSON ({exc}); nothing to checkpoint")
        return None
    if not isinstance(payload, dict):
        print("::warning::/stats payload was not a JSON object; nothing to checkpoint")
        return None
    return payload


def read_checkpoint(path: Path) -> dict[str, Any]:
    """Load the stored checkpoint, or an empty one when absent/unreadable."""
    empty: dict[str, Any] = {"retired": {}, "live": {"since": None, "tools": {}}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(data, dict):
        return empty
    retired = data.get("retired")
    live = data.get("live")
    out: dict[str, Any] = {
        "retired": retired if isinstance(retired, dict) else {},
        "live": live if isinstance(live, dict) else {"since": None, "tools": {}},
    }
    # Guard against hand-edited or truncated files.
    out["retired"] = {k: v for k, v in out["retired"].items() if isinstance(v, int) and v >= 0}
    live_tools = out["live"].get("tools")
    out["live"]["tools"] = live_tools if isinstance(live_tools, dict) else {}
    return out


def tool_counts(stats: dict[str, Any]) -> dict[str, int]:
    """Extract {tool: calls} from a /stats payload, ignoring malformed rows."""
    tools = stats.get("tools")
    if not isinstance(tools, dict):
        return {}
    counts: dict[str, int] = {}
    for name, rec in tools.items():
        if not isinstance(name, str):
            continue
        calls = rec.get("calls") if isinstance(rec, dict) else None
        if isinstance(calls, int) and calls >= 0:
            counts[name] = calls
    return counts


def merge(stored: dict[str, Any], stats: dict[str, Any]) -> dict[str, Any]:
    """Fold a fresh /stats reading into the stored checkpoint.

    The container is identified by its ``since`` timestamp. Same ``since`` means
    the same container is still up, so its counts simply replace ``live`` (they
    only ever grow). A different ``since`` means the container we had recorded
    has been retired, so its last known counts are added into ``retired`` before
    the new container's counts take over as ``live``.
    """
    live_since = stats.get("since")
    live_counts = tool_counts(stats)
    retired = dict(stored["retired"])
    stored_since = stored["live"].get("since")
    stored_counts = {
        k: v for k, v in stored["live"]["tools"].items() if isinstance(v, int) and v >= 0
    }

    if stored_since != live_since:
        # The container we had on file is gone: bank its final counts.
        for tool, calls in stored_counts.items():
            retired[tool] = retired.get(tool, 0) + calls
    elif any(live_counts.get(t, 0) < c for t, c in stored_counts.items()):
        # Same `since` but a count went DOWN. That should be impossible, since
        # the in-memory tally only increments. Treat it as a restart we failed
        # to observe and bank the higher stored figures rather than lose them.
        print("::warning::counts decreased without a new `since`; banking the stored figures")
        for tool, calls in stored_counts.items():
            retired[tool] = retired.get(tool, 0) + calls

    totals = dict(retired)
    for tool, calls in live_counts.items():
        totals[tool] = totals.get(tool, 0) + calls

    return {
        "note": (
            "Durable MCP tool-call tally. The served container counts in memory and is "
            "replaced on every deploy, so CI folds each reading into this file. "
            "`total_calls` is a floor: calls served between checkpoints and a redeploy "
            "are never observed. Aggregate per-tool counts only — no caller identity, "
            "no arguments, nothing per-request."
        ),
        "checkpointed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "total_calls": sum(totals.values()),
        "tools": {name: totals[name] for name in sorted(totals)},
        # Bookkeeping the merge needs; not for display.
        "retired": {name: retired[name] for name in sorted(retired)},
        "live": {"since": live_since, "tools": {k: live_counts[k] for k in sorted(live_counts)}},
    }


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--url", required=True, help="the /stats endpoint to poll")
    p.add_argument("--out", required=True, help="checkpoint JSON file to update")
    p.add_argument(
        "--timeout",
        type=int,
        default=_TIMEOUT,
        help=f"seconds to wait for /stats (default {_TIMEOUT}, for free-tier cold start)",
    )
    args = p.parse_args()

    out = Path(args.out)
    stats = fetch_stats(args.url, timeout=args.timeout)
    if stats is None:
        # Unreachable service: leave the file exactly as it is.
        return 0

    stored = read_checkpoint(out)
    merged = merge(stored, stats)

    previous = out.read_text(encoding="utf-8") if out.exists() else ""
    body = json.dumps(merged, indent=2, ensure_ascii=False) + "\n"

    # Compare ignoring `checkpointed_at`, so an unchanged tally makes no commit.
    def comparable(text: str) -> str:
        try:
            d = json.loads(text)
        except ValueError:
            return text
        if isinstance(d, dict):
            d.pop("checkpointed_at", None)
        return json.dumps(d, sort_keys=True)

    if previous and comparable(previous) == comparable(body):
        print(f"no change in the tally; {out} left as it is (total {merged['total_calls']})")
        return 0

    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(body, encoding="utf-8")
    except OSError as exc:
        print(f"ERROR: could not write {out}: {exc}", file=sys.stderr)
        return 1

    print(
        f"checkpointed {out}: total_calls={merged['total_calls']} "
        f"across {len(merged['tools'])} tool(s); live container since {merged['live']['since']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
