"""
Build the channel-link graph from data collected by fetch_raw.py.
=================================================================
(SPEC_DATA_FORMAT.md)

Two independent edge sources, stored with a separate `link_type`:

  mention  - channel A mentions/links channel B in the post text
             (entities_json: MessageEntityMention, MessageEntityUrl,
             MessageEntityTextUrl pointing at t.me/<channel>)
  forward  - channel A forwards a post originating from channel B
             (fwd_from_id / fwd_from_name)

The distinction is deliberate: a forward is unambiguous proof of content
flow (amplification), a mention is a weaker signal that may be a
reference, a quote or a rebuttal.  Merging them into one weight would
erase those differences.

The module is self-contained (no telethon dependency) - it works on the
*.jsonl files already present in the output directory, so it can run
automatically after every fetch_raw.py / crawl.py, or standalone at any
moment on whatever has been fetched so far:

    python link_graph.py --out-dir data

Result: <out-dir>/channel_links.csv - an edge list for networkx / Gephi
/ d3, aggregated over the whole directory (not only channels processed
in this run), so weights are always consistent with the current state
of the *.jsonl files.  Like the other derived files (_meta.json,
_log.json, .csv), it is regenerated from scratch on every run.

Columns of channel_links.csv:
  source               - source channel (the one linking/forwarding)
  target               - target channel (where the link points)
  link_type            - "mention" | "forward"
  weight               - number of posts with this (source, target, type)
  target_resolved      - True when target is a confirmed channel name,
                         False for the placeholder "id:<channel_id>" /
                         "name:<fwd_from_name>" - see below
  first_seen_utc       - earliest post carrying this edge
  last_seen_utc        - latest post carrying this edge

Note on target resolvability (target_resolved):
  - mention: the target is a username taken straight from text/URL, so
    it is always "resolved" (unless the link is a private invite
    joinchat/+... - skipped, because it carries no username).
  - forward: if fwd_from_id is found in the map built from the
    *_meta.json of already-fetched channels (plus fwd_id_map.json), the
    target is its username (resolved=True).  Otherwise the forward's
    source channel is not (yet) in our corpus, and the target is the
    stable placeholder "id:<channel_id>" (resolved=False).  channel_id
    does not change over time, so these edges can be re-resolved later
    after the missing channel is fetched - nothing needs recomputing.
    When even fwd_from_id is unavailable (very old/restricted posts),
    the fallback is "name:<fwd_from_name>".
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import re
import sys
from pathlib import Path

from common import LINKS_FILE, normalize_channel  # noqa: F401  (re-exported)

logger = logging.getLogger("link_graph")

# t.me paths that are NOT channel usernames (system links / private
# invites with no recoverable name).
# "boost" (t.me/boost/<channel> = a boost request) was previously counted
# as a mention of a channel named "boost", which inflated its PageRank.
_TME_NON_CHANNEL_PREFIXES = {"joinchat", "s", "c", "iv", "addstickers", "addemoji",
                             "addtheme", "share", "proxy", "socks", "bg", "login",
                             "boost", "addlist", "setlanguage", "msg", "confirmphone",
                             "invoice", "giftcode", "contact", "m"}

_TME_URL_RE = re.compile(
    r"(?:https?://)?t\.me/(?:s/)?([A-Za-z0-9_+][A-Za-z0-9_]*)", re.IGNORECASE
)


def extract_channel_from_url(text: str) -> str | None:
    """Extract a channel username from a t.me/... link.  Returns None for
    private/system links (joinchat, +invite, c/<id>/... etc.) - there is
    no username to recover there."""
    if not text:
        return None
    m = _TME_URL_RE.search(text)
    if not m:
        return None
    first_segment = m.group(1)
    if first_segment.startswith("+"):
        return None  # private invite, e.g. t.me/+AbCdEf
    if first_segment.lower() in _TME_NON_CHANNEL_PREFIXES:
        return None
    return normalize_channel(first_segment)


def utf16_slice(text: str, offset: int, length: int) -> str:
    """Slice text by UTF-16 offset/length, exactly as Telegram API counts
    them (entity offsets are stored unconverted - SPEC_DATA_FORMAT.md)."""
    if not text:
        return ""
    encoded = text.encode("utf-16-le")
    start, end = offset * 2, (offset + length) * 2
    return encoded[start:end].decode("utf-16-le", errors="replace")


# ---------------------------------------------------------------------------
# channel_id -> username map, built from *_meta.json across out_dir and
# from fwd_id_map.json.  Needed to resolve fwd_from_id into a username.
#
# fwd_id_map.json is written by fetch_raw.py during fetching: Telegram
# attaches to each message batch the channel objects that forwards come
# from (msg.forward.chat), together with their username.  Thanks to
# this, a forward from a channel NOT in the corpus still gets its real
# name (target_resolved=True) - and can enter discovery/crawl.  It is a
# separate helper file; the 34 message columns stay untouched.
# ---------------------------------------------------------------------------

FWD_ID_MAP_FILE = "fwd_id_map.json"


def load_fwd_id_map(out_dir: Path) -> dict[int, str]:
    path = out_dir / FWD_ID_MAP_FILE
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        logger.warning(f"Cannot read {path}: {e}")
        return {}
    return {int(k): normalize_channel(v) for k, v in raw.items() if v}


# Two usernames of the same channel (a rename, or several active names):
# {"breakingmash": "mash"}.  Raw messages stay untouched; names are
# merged only in the graph.  The file is written by fetch_raw.py
# (detection via channel_id) and dedupe_channels.py.
ALIASES_FILE = "channel_aliases.json"


def load_aliases(out_dir: Path) -> dict[str, str]:
    path = out_dir / ALIASES_FILE
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def add_alias(out_dir: Path, alias: str, canonical: str) -> None:
    aliases = load_aliases(out_dir)
    aliases[alias] = canonical
    path = out_dir / ALIASES_FILE
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(aliases, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def unalias_links(links: list[tuple[str, str, bool]], source: str,
                  aliases: dict[str, str]) -> list[tuple[str, str, bool]]:
    """Targets after alias resolution; no self-references and no double
    counting of a post that mentions both names of the same channel."""
    if not aliases:
        return links
    out, seen = [], set()
    for target, link_type, resolved in links:
        target = aliases.get(target, target)
        if (link_type == "mention" and target == source) or (target, link_type) in seen:
            continue
        seen.add((target, link_type))
        out.append((target, link_type, resolved))
    return out


def merge_fwd_id_map(out_dir: Path, new_entries: dict[int, str]) -> None:
    """Append new channel_id -> username pairs to fwd_id_map.json."""
    if not new_entries:
        return
    current = load_fwd_id_map(out_dir)
    current.update(new_entries)
    path = out_dir / FWD_ID_MAP_FILE
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps({str(k): v for k, v in sorted(current.items())}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    tmp.replace(path)


def build_channel_id_map(out_dir: Path) -> dict[int, str]:
    # fwd map first, then *_meta.json (more authoritative - overrides)
    id_map: dict[int, str] = load_fwd_id_map(out_dir)
    for meta_path in out_dir.glob("*_meta.json"):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as e:
            logger.warning(f"Cannot read {meta_path}: {e}")
            continue
        cid = meta.get("channel_id")
        uname = meta.get("username")
        if cid is not None and uname:
            id_map[int(cid)] = normalize_channel(uname)
    return id_map


# ---------------------------------------------------------------------------
# Edge extraction from a single message (one jsonl row)
# ---------------------------------------------------------------------------

def extract_links_from_row(
    row: dict, channel_id_to_username: dict[int, str]
) -> list[tuple[str, str, bool]]:
    """Return a list of (target, link_type, target_resolved) for one
    message.  May return several mentions (several links in one post)
    and at most one forward (a post has at most one forward source)."""
    edges: list[tuple[str, str, bool]] = []
    source = normalize_channel(row.get("channel_username") or "")
    text = row.get("text_raw") or ""

    # --- mentions / links in the text (entities_json) ---
    ents_raw = row.get("entities_json")
    if ents_raw:
        try:
            ents = json.loads(ents_raw)
        except json.JSONDecodeError:
            ents = []
        seen_in_this_message: set[str] = set()  # do not count the same
        # target twice within one post (e.g. a channel mentioned both as
        # @mention and as a URL lower in the text)
        for e in ents:
            etype = e.get("type")
            target: str | None = None
            if etype == "MessageEntityTextUrl":
                target = extract_channel_from_url(e.get("url") or "")
            elif etype == "MessageEntityUrl":
                fragment = utf16_slice(text, e.get("offset", 0), e.get("length", 0))
                target = extract_channel_from_url(fragment)
            elif etype == "MessageEntityMention":
                fragment = utf16_slice(text, e.get("offset", 0), e.get("length", 0))
                target = normalize_channel(fragment)
            # MessageEntityMentionName is deliberately ignored: it is a
            # mention of a user by user_id, not of a channel.
            if target and target != source and target not in seen_in_this_message:
                seen_in_this_message.add(target)
                edges.append((target, "mention", True))

    # --- forward ---
    fwd_id = row.get("fwd_from_id")
    fwd_name = row.get("fwd_from_name")
    if fwd_id is not None:
        resolved_name = channel_id_to_username.get(int(fwd_id))
        if resolved_name:
            edges.append((resolved_name, "forward", True))
        else:
            edges.append((f"id:{fwd_id}", "forward", False))
    elif fwd_name:
        edges.append((f"name:{fwd_name}", "forward", False))

    return edges


# ---------------------------------------------------------------------------
# Full graph over the whole out_dir
# ---------------------------------------------------------------------------

def build_link_graph(out_dir: Path, since: str | None = None,
                     until: str | None = None, out_path: Path | None = None) -> Path:
    """since / until (YYYY-MM-DD): count only posts published within the
    window (inclusive on both ends, UTC).  Default: whole history ->
    channel_links.csv (the file the crawl uses)."""
    id_map = build_channel_id_map(out_dir)
    aliases = load_aliases(out_dir)
    logger.info(f"Mapped {len(id_map)} channels (channel_id -> username) from *_meta.json")

    # key: (source, target, link_type) -> stats
    edges: dict[tuple[str, str, str], dict] = {}
    n_messages = 0
    n_files = 0

    for jsonl_path in sorted(out_dir.glob("*.jsonl")):
        n_files += 1
        with jsonl_path.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                date_utc = row.get("date_utc")
                day = (date_utc or "")[:10]
                if since and day < since:
                    continue
                if until and day > until:
                    continue
                n_messages += 1
                # channel_username in the jsonl is the raw API value (it
                # may have capital letters, e.g. "Olej_W_Glowie"), while
                # targets are always normalized - without this the same
                # channel would appear as two different nodes.
                source = normalize_channel(row.get("channel_username") or "")
                source = aliases.get(source, source)
                for target, link_type, resolved in unalias_links(
                        extract_links_from_row(row, id_map), source, aliases):
                    key = (source, target, link_type)
                    stats = edges.get(key)
                    if stats is None:
                        edges[key] = {
                            "weight": 1,
                            "target_resolved": resolved,
                            "first_seen_utc": date_utc,
                            "last_seen_utc": date_utc,
                        }
                    else:
                        stats["weight"] += 1
                        if date_utc:
                            if not stats["first_seen_utc"] or date_utc < stats["first_seen_utc"]:
                                stats["first_seen_utc"] = date_utc
                            if not stats["last_seen_utc"] or date_utc > stats["last_seen_utc"]:
                                stats["last_seen_utc"] = date_utc

    out_path = out_path or out_dir / LINKS_FILE
    with out_path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, quoting=csv.QUOTE_ALL)
        w.writerow(["source", "target", "link_type", "weight",
                    "target_resolved", "first_seen_utc", "last_seen_utc"])
        for (source, target, link_type), stats in sorted(
            edges.items(), key=lambda kv: (-kv[1]["weight"], kv[0])
        ):
            w.writerow([
                source, target, link_type, stats["weight"],
                stats["target_resolved"], stats["first_seen_utc"], stats["last_seen_utc"],
            ])

    window = f"posts from {since}" + (f" to {until}" if until else "") if since or until \
        else "all history"
    logger.info(
        f"{out_path.name}: {len(edges)} edges from {n_messages} messages "
        f"({window}) in {n_files} *.jsonl files -> {out_path}"
    )
    return out_path


# ---------------------------------------------------------------------------
# CLI - standalone, without fetch_raw.py / telethon
# ---------------------------------------------------------------------------

def _setup_cli_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)-8s  %(message)s",
        stream=sys.stdout,
    )


def main() -> None:
    _setup_cli_logging()
    p = argparse.ArgumentParser(
        description="Build the channel-link graph (mentions + forwards) from data fetched by fetch_raw.py",
    )
    p.add_argument("--out-dir", "-o", default="data", metavar="DIR",
                   help="Directory with *.jsonl / *_meta.json files (default: data)")
    p.add_argument("--since", default=None, metavar="YYYY-MM-DD",
                   help="Count only posts published on/after this date")
    p.add_argument("--until", default=None, metavar="YYYY-MM-DD",
                   help="Count only posts published up to this date (inclusive)")
    args = p.parse_args()

    out_dir = Path(args.out_dir)
    if not out_dir.exists():
        logger.critical(f"Directory does not exist: {out_dir}")
        sys.exit(1)

    build_link_graph(out_dir, since=args.since, until=args.until)


if __name__ == "__main__":
    main()
