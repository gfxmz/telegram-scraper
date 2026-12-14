"""
Discover new channels from channel_links.csv
============================================
Channels mentioned (mention) or serving as forward sources that are NOT
yet on your fetching lists (--channels) are candidates for extending
the corpus.  This module aggregates them from channel_links.csv (the
output of link_graph.py) into one table, ready for manual review before
adding to the channel list.

Usage (standalone, after channel_links.csv is built):
    python discover_channels.py --out-dir data \\
        --channels channels/channels-pl.txt --channels channels/channels-ru.txt

By default writes data/discovered_channels.csv with columns:
  channel                - found channel name (not on the --channels list)
  mention_count          - sum of weights of all edges (mention + forward)
                           leading to that channel
  mention_count_type     - breakdown of the sum: "mention:X, forward:Y"
  mentioned_in_channels  - list of source channels, sorted by weight,
                           joined with "|"
  n_source_channels      - from how many distinct source channels
  last_updated           - when this row was generated (UTC)

Important: unresolved targets (target_resolved=False in
channel_links.csv, i.e. "id:<channel_id>" and "name:<name>" from
unidentified forwards) are SKIPPED - they cannot be added to the channel
list because we do not know their real username.  They remain visible
in channel_links.csv itself if you want to review them manually (e.g.
look up a username from an ID via Telethon/a web client).
"""

from __future__ import annotations

import argparse
import csv
import logging
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from common import DISCOVERED_FILE
from link_graph import normalize_channel

logger = logging.getLogger("discover_channels")


def load_tracked_channels(channel_files: list[Path]) -> set[str]:
    """Channels already on the --channels lists (the same files given to
    fetch_raw.py) - so they are not reported as 'new'."""
    tracked: set[str] = set()
    for path in channel_files:
        if not path.exists():
            logger.warning(f"Channel-list file does not exist, skipping: {path}")
            continue
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            tracked.add(normalize_channel(line))
    return tracked


def load_already_fetched_channels(out_dir: Path) -> set[str]:
    """Channels for which <channel>.jsonl already exists in out_dir -
    also not 'new', even if the operator no longer keeps them on the
    current --channels list (e.g. removed from the file after fetching)."""
    return {p.stem for p in out_dir.glob("*.jsonl")}


def discover(
    links_path: Path, tracked: set[str]
) -> list[dict]:
    # target -> {"mention": weight, "forward": weight, "sources": {source: total_weight}}
    agg: dict[str, dict] = defaultdict(lambda: {"mention": 0, "forward": 0, "sources": defaultdict(int)})

    with links_path.open(encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            if row["target_resolved"] != "True":
                continue  # "id:123" / "name:xxx" - cannot be added to a list
            target = row["target"]
            if target in tracked:
                continue  # already fetched
            link_type = row["link_type"]
            weight = int(row["weight"])
            source = row["source"]
            agg[target][link_type] += weight
            agg[target]["sources"][source] += weight

    now = datetime.now(timezone.utc).isoformat()
    results = []
    for channel, data in agg.items():
        total = data["mention"] + data["forward"]
        sorted_sources = sorted(data["sources"].items(), key=lambda kv: -kv[1])
        results.append({
            "channel": channel,
            "mention_count": total,
            "mention_count_type": f"mention:{data['mention']}, forward:{data['forward']}",
            "mentioned_in_channels": "|".join(s for s, _ in sorted_sources),
            "n_source_channels": len(sorted_sources),
            "last_updated": now,
        })

    results.sort(key=lambda r: -r["mention_count"])
    return results


def write_csv(rows: list[dict], out_path: Path) -> None:
    fieldnames = ["channel", "mention_count", "mention_count_type",
                  "mentioned_in_channels", "n_source_channels", "last_updated"]
    with out_path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, quoting=csv.QUOTE_ALL)
        w.writeheader()
        w.writerows(rows)


def run(out_dir: Path, channel_files: list[Path], output: Path | None = None) -> Path:
    links_path = out_dir / "channel_links.csv"
    if not links_path.exists():
        raise SystemExit(
            f"{links_path} not found. Run fetch_raw.py first "
            f"(or link_graph.py --out-dir {out_dir}) to build the link graph."
        )

    tracked = load_tracked_channels(channel_files)
    tracked |= load_already_fetched_channels(out_dir)
    logger.info(f"Channels already tracked/fetched: {len(tracked)}")

    rows = discover(links_path, tracked)
    out_path = output or (out_dir / DISCOVERED_FILE)
    write_csv(rows, out_path)
    logger.info(f"Found {len(rows)} new candidates -> {out_path}")
    return out_path


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)-8s  %(message)s",
        stream=sys.stdout,
    )
    p = argparse.ArgumentParser(
        description="Detect new (untracked) channels based on channel_links.csv",
    )
    p.add_argument("--out-dir", "-o", default="data", metavar="DIR",
                   help="Directory with channel_links.csv (default: data)")
    p.add_argument(
        "--channels", "-c", required=True, action="append", metavar="FILE",
        help="File with the list of already tracked channels (the same one as for "
             "fetch_raw.py). Can be given multiple times.",
    )
    p.add_argument("--output", type=Path, default=None,
                   help=f"Output path (default: <out-dir>/{DISCOVERED_FILE})")
    args = p.parse_args()

    out_dir = Path(args.out_dir)
    if not out_dir.exists():
        raise SystemExit(f"Directory does not exist: {out_dir}")

    channel_files = [Path(p) for p in args.channels]
    run(out_dir, channel_files, args.output)


if __name__ == "__main__":
    main()
