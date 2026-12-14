"""
"Snowball" crawl: fetching a network of channels starting from seeds.
=====================================================================

    level 0: seed channels (--seeds)             -> fetch
             from their mentions/forwards pick the N most referenced
    level 1: those channels                      -> fetch
             from their mentions/forwards pick the next N
    level 2: ...                                 up to --depth

Everything goes into ONE directory (--out-dir), so channel_links.csv at
the end is the graph of the whole discovered network, and
crawl_nodes.csv tells at which level and from which channel each node
was found.

Usage:
    python crawl.py --seeds channels/channels-pl.txt --depth 2
    python crawl.py --seeds channels/channels-pl.txt --depth 2 \\
        --max-per-level 30 --min-mentions 5 --since 2024-01-01

State is saved after every channel to <out-dir>/crawl_state.json, so the
crawl can be interrupted (Ctrl+C, FloodWait) and resumed with the same
command.  Re-running with a larger --depth adds more levels without
refetching what is already there.

Output files (besides the usual channel files from fetch_raw.py):
  crawl_state.json   crawl state (for resuming)
  crawl_nodes.csv    nodes: channel, level, status, kind, title,
                     subscribers, discovered from - node table for Gephi
  channel_links.csv  edges (see link_graph.py)
  crawl_graph.graphml  graph for Gephi (if networkx is installed)
  discovered_channels.csv  candidates the crawl did NOT fetch
                     (below thresholds)

How candidates for level d are picked:
  - only edges leaving channels of level d fetched successfully,
  - only targets with a known username (target_resolved=True),
  - total weight >= --min-mentions and number of distinct sources
    >= --min-sources,
  - rejected: names that are not valid Telegram usernames, bot names
    (ending in "bot"), anything already in the crawl,
  - order: number of distinct sources first, then total weight;
    take the first --max-per-level.
Additional phases (after the plain crawl, in the same run):
  --focus-lang pl   a snowball within one language layer
                    (nodes with crawl_mode=focus), see focus_crawl()
  --backfill        pulls history older than --since (e.g. 2022-01-01)
                    for fetched channels, see fetch_raw.backfill_channel()

Users, bots and groups only drop out at fetch time (status
not_channel / group_skipped) - it costs one name lookup but does not
break the crawl.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.sessions import StringSession

# Project layout: crawl.py and fetch_raw.py live in the project root,
# the shared modules live in scripts/.  Make scripts/ importable no
# matter where the script is started from.
_SCRIPTS_DIR = Path(__file__).resolve().parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from common import (GRAPHML_FILE, LANG_PATTERNS, NODES_FILE,
                    load_channels, load_state, migrate_statuses, parse_date, save_state,
                    plausible_channel_name, setup_logging, status_for_fetched)
from discover_channels import run as discover_channels_run
from fetch_raw import (
    DEFAULT_MAX_FLOOD_WAIT, SESSION_NAME, backfill_channel, fetch_channel, get_session,
    log_resolve_blocked,
)
from link_graph import (
    build_channel_id_map, build_link_graph, extract_links_from_row, load_aliases, unalias_links,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Candidate selection for the next level (pure function - testable without API)
# ---------------------------------------------------------------------------

def select_candidates(
    links_path: Path,
    sources: set[str],
    exclude: set[str],
    link_types: set[str],
    min_weight: int,
    min_sources: int,
    max_n: int | None,
) -> list[dict]:
    with links_path.open(encoding="utf-8-sig") as f:
        return select_candidates_rows(csv.DictReader(f), sources, exclude, link_types,
                                      min_weight, min_sources, max_n)


def select_candidates_rows(
    rows_in,
    sources: set[str],
    exclude: set[str],
    link_types: set[str],
    min_weight: int,
    min_sources: int,
    max_n: int | None,
) -> list[dict]:
    """Like select_candidates, but on any row source in the
    channel_links.csv format (source, target, link_type, weight,
    target_resolved)."""
    agg: dict[str, dict] = {}
    for row in rows_in:
        if str(row["target_resolved"]) != "True":
            continue
        if row["link_type"] not in link_types:
            continue
        src, tgt = row["source"], row["target"]
        if src not in sources:
            continue
        if tgt in exclude or tgt in sources or not plausible_channel_name(tgt):
            continue
        w = int(row["weight"])
        a = agg.setdefault(tgt, {"weight": 0, "mention": 0, "forward": 0, "sources": {}})
        a["weight"] += w
        a[row["link_type"]] += w
        a["sources"][src] = a["sources"].get(src, 0) + w

    rows = []
    for tgt, a in agg.items():
        if a["weight"] < min_weight or len(a["sources"]) < min_sources:
            continue
        srcs = sorted(a["sources"].items(), key=lambda kv: (-kv[1], kv[0]))
        rows.append({
            "channel": tgt,
            "weight": a["weight"],
            "mention": a["mention"],
            "forward": a["forward"],
            "n_sources": len(srcs),
            "sources": [s for s, _ in srcs],
        })
    rows.sort(key=lambda r: (-r["n_sources"], -r["weight"], r["channel"]))
    return rows[:max_n] if max_n else rows


# ---------------------------------------------------------------------------
# Language-focused crawl (e.g. a single language layer)
# ---------------------------------------------------------------------------
# A plain crawl picks candidates globally (by number of distinct source
# channels), so after 1-2 levels large Russian channels dominate and the
# neighbourhood of small Polish channels (pointed at by only 2-6 PL
# channels) never passes the threshold.  "Focus" mode runs a separate
# snowball within the language: candidate sources are only channels in
# which the share of posts with that language's characters is
# >= --focus-min-share (+ --focus-seeds).  Newly fetched channels join
# the source set only if they themselves pass the language threshold -
# the network does not drift into the Russian mainstream.


def lang_share(jsonl: Path, pattern, max_text: int = 20000) -> tuple[float | None, int]:
    """Share of text posts containing characters of the given language."""
    n_text = hits = 0
    if not jsonl.exists():
        return None, 0
    with jsonl.open(encoding="utf-8") as f:
        for line in f:
            try:
                t = json.loads(line).get("text_raw") or ""
            except json.JSONDecodeError:
                continue
            if not t.strip():
                continue
            n_text += 1
            if pattern.search(t):
                hits += 1
            if n_text >= max_text:
                break
    return (round(hits / n_text, 3) if n_text else None), n_text


def ensure_lang_share(out_dir: Path, ch: str, node: dict, lang: str) -> float | None:
    """Language share stored in the node (cache), recomputed when the
    message count changes."""
    cache = node.get("lang_share") or {}
    if lang in cache and node.get("lang_share_n") == node.get("n_messages"):
        return cache[lang]
    share, _ = lang_share(out_dir / f"{ch}.jsonl", LANG_PATTERNS[lang])
    cache[lang] = share
    node["lang_share"] = cache
    node["lang_share_n"] = node.get("n_messages")
    return share


def lang_channels(out_dir: Path, lang: str, min_share: float,
                  extra_files: list[Path] | None = None) -> list[str]:
    """Fetched channels of a given language according to crawl_state.json
    (+ channels from extra_files).  For the comment/snapshot/media
    fetchers."""
    nodes = load_state(out_dir)["nodes"]
    out = []
    for ch, n in sorted(nodes.items()):
        if n.get("status") != "done":
            continue
        share = ensure_lang_share(out_dir, ch, n, lang)
        if share is not None and share >= min_share:
            out.append(ch)
    for ch in load_channels(extra_files or []):
        if ch not in out and (out_dir / f"{ch}.jsonl").exists():
            out.append(ch)
    return out


def channel_link_rows(out_dir: Path, channel: str, id_map: dict[int, str]) -> list[dict]:
    """Outgoing edges of one channel (channel_links.csv format) - without
    recomputing the graph of the whole directory (21 GB)."""
    agg: dict[tuple[str, str], dict] = {}
    path = out_dir / f"{channel}.jsonl"
    if not path.exists():
        return []
    aliases = load_aliases(out_dir)
    with path.open(encoding="utf-8") as f:
        for line in f:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            for target, link_type, resolved in unalias_links(
                    extract_links_from_row(row, id_map), channel, aliases):
                a = agg.setdefault((target, link_type), {"weight": 0, "resolved": resolved})
                a["weight"] += 1
    return [{"source": channel, "target": t, "link_type": lt, "weight": a["weight"],
             "target_resolved": str(a["resolved"])} for (t, lt), a in agg.items()]


# ---------------------------------------------------------------------------
# Statuses and node table
# ---------------------------------------------------------------------------

# Node statuses treated as "fetched" (targets of --refresh).
FETCHED_STATUSES = ("done", "restricted", "empty")

NODE_FIELDS = ["channel", "depth", "status", "kind", "title", "participants_count",
               "channel_id", "n_messages", "discovered_from", "discovery_weight",
               "discovery_mention", "discovery_forward", "crawl_mode", "focus_round", "duplicate_of",
               "updated_utc"]


def write_nodes_csv(out_dir: Path, state: dict) -> Path:
    path = out_dir / NODES_FILE
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=NODE_FIELDS, quoting=csv.QUOTE_ALL)
        w.writeheader()
        for ch, n in sorted(state["nodes"].items(), key=lambda kv: (kv[1]["depth"], kv[0])):
            row = {k: n.get(k) for k in NODE_FIELDS}
            row["channel"] = ch
            row["discovered_from"] = "|".join(n.get("discovered_from") or [])
            w.writerow(row)
    return path


def write_graphml(out_dir: Path, state: dict, logger) -> Path | None:
    """Graph for Gephi: nodes = crawled channels, edges between them
    (mention and forward summed per pair, with separate attributes)."""
    try:
        import networkx as nx
    except ImportError:
        logger.info("networkx not installed - skipping crawl_graph.graphml")
        return None
    links = out_dir / "channel_links.csv"
    if not links.exists():
        return None
    nodes = state["nodes"]
    g = nx.DiGraph()
    for ch, n in nodes.items():
        # "label" = node caption in Gephi.  Skip attributes with no value
        # (instead of "") - otherwise networkx writes the same attribute
        # twice with different types (long and string) and Gephi creates
        # two columns.
        attrs = {"label": ch}
        for k in ("depth", "status", "kind", "title", "participants_count", "n_messages"):
            if n.get(k) not in (None, ""):
                attrs[k] = n[k]
        g.add_node(ch, **attrs)
    with links.open(encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            s, t = row["source"], row["target"]
            if s not in nodes or t not in nodes:
                continue
            if not g.has_edge(s, t):
                g.add_edge(s, t, weight=0, mention=0, forward=0)
            e = g[s][t]
            e["weight"] += int(row["weight"])
            e[row["link_type"]] += int(row["weight"])
    # "label" = edge caption in Gephi: total (mentions/forwards).
    for _, _, e in g.edges(data=True):
        e["label"] = f"{e['weight']} (m{e['mention']}/f{e['forward']})"
    path = out_dir / GRAPHML_FILE
    nx.write_graphml(g, path)
    return path


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

async def crawl(args, logger) -> bool:
    """Returns True when the crawl ran to the end, False when interrupted."""
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    state = load_state(out_dir)
    nodes: dict[str, dict] = state["nodes"]
    if args.reexpand:
        state["expanded_levels"] = []
    migrated = migrate_statuses(out_dir, state)
    if migrated:
        logger.warning("Channels without messages (blocked/empty) re-marked: "
                       + ", ".join(migrated))

    seed_files = [Path(p) for p in args.seeds]
    for ch in load_channels(seed_files):
        if ch not in nodes:
            nodes[ch] = {"depth": 0, "status": "pending", "discovered_from": []}
        elif nodes[ch]["depth"] > 0:
            nodes[ch]["depth"] = 0
    save_state(out_dir, state)

    link_types = set(args.link_types.split(","))
    skip_groups = not args.include_groups

    session = get_session(args.session)
    if isinstance(session, StringSession):
        logger.info("Using TG_SESSION_STRING from .env (StringSession)")

    async with TelegramClient(session, int(os.environ["API_ID"]), os.environ["API_HASH"]) as client:
        for depth in range(args.depth + 1):
            # Pending focus-mode nodes are fetched by the focus phase
            # (with its own --focus-since).
            todo = [ch for ch, n in nodes.items() if n["depth"] == depth and
                    ((n["status"] == "pending" and n.get("crawl_mode") != "focus")
                     or (args.refresh and n["status"] in FETCHED_STATUSES
                         and not recently_updated(n, getattr(args, "refresh_max_age", 0))))]
            logger.info(f"=== Level {depth}: {len(todo)} channels to fetch ===")

            blocked: list[str] = []
            for i, ch in enumerate(todo, 1):
                logger.info(f"[level {depth}, {i}/{len(todo)}] {ch}")
                res = await fetch_channel(
                    client, ch, out_dir, logger,
                    limit=args.limit,
                    since=args.since if depth > 0 or args.since_seeds else None,
                    until=args.until if depth > 0 or args.until_seeds else None,
                    skip_groups=skip_groups and depth > 0,  # seeds are always fetched
                    max_flood_wait=args.max_flood_wait,
                )
                if res["status"] == "resolve_blocked":
                    blocked.append(ch)
                    continue
                if res["status"] == "flood_stop":
                    save_state(out_dir, state)
                    flood_message(logger, res, ch)
                    return False
                apply_fetch_result(out_dir, nodes[ch], ch, res)
                save_state(out_dir, state)

            if blocked:
                log_resolve_blocked(logger, blocked)
                # without these channels the next level's choice would be
                # incomplete
                if depth != args.depth and depth not in state["expanded_levels"]:
                    return False

            if depth == args.depth:
                break
            if depth in state["expanded_levels"]:
                continue

            # --- expansion: candidates for level depth+1 ---
            logger.info(f"Building the link graph and selecting candidates for level {depth + 1}...")
            links_path = build_link_graph(out_dir)
            sources = {ch for ch, n in nodes.items() if n["depth"] == depth and n["status"] == "done"}
            exclude = set(nodes) | {p.stem for p in out_dir.glob("*.jsonl")}
            cands = select_candidates(links_path, sources, exclude, link_types,
                                      args.min_mentions, args.min_sources, args.max_per_level)
            for c in cands:
                nodes[c["channel"]] = {
                    "depth": depth + 1, "status": "pending",
                    "discovered_from": c["sources"],
                    "discovery_weight": c["weight"],
                    "discovery_mention": c["mention"],
                    "discovery_forward": c["forward"],
                }
            state["expanded_levels"].append(depth)
            save_state(out_dir, state)
            if cands:
                preview = ", ".join(f"{c['channel']}({c['n_sources']}src/{c['weight']})" for c in cands[:10])
                logger.info(f"Level {depth + 1}: added {len(cands)} channels: {preview}"
                            + (" ..." if len(cands) > 10 else ""))
            else:
                logger.info(f"Level {depth + 1}: no candidates pass the thresholds - crawl finished")
                break

        if args.focus_lang:
            if not await focus_crawl(args, logger, client, state, skip_groups):
                return False
        if args.backfill:
            if not await backfill_all(args, logger, client, state):
                return False

    return True


def flood_message(logger, res: dict, ch: str) -> None:
    s = res["flood_wait_seconds"] or 0
    logger.error(
        f"Crawl paused: Telegram asks to wait {s}s (~{s // 3600}h {s % 3600 // 60}min). "
        f"Re-run the same command later - the crawl will resume at {ch}."
    )


def recently_updated(n: dict, hours: float) -> bool:
    """Was the channel refreshed within the last `hours` hours?"""
    if not hours or not n.get("updated_utc"):
        return False
    age = datetime.now(timezone.utc) - datetime.fromisoformat(n["updated_utc"])
    return age.total_seconds() < hours * 3600


def apply_fetch_result(out_dir: Path, n: dict, ch: str, res: dict) -> None:
    n["status"] = (status_for_fetched(out_dir, ch, res["n_total"])
                   if res["status"] == "ok" else res["status"])
    for k in ("kind", "title", "participants_count", "channel_id", "duplicate_of"):
        if res.get(k) is not None:
            n[k] = res[k]
    if res["status"] == "ok":
        n["n_messages"] = res["n_total"]
    n["updated_utc"] = _now()


async def focus_crawl(args, logger, client, state: dict, skip_groups: bool) -> bool:
    """Snowball within one language (see LANG_PATTERNS in common.py).
    Resumable: pending nodes from an interrupted run are fetched first."""
    out_dir = Path(args.out_dir)
    nodes: dict[str, dict] = state["nodes"]
    lang = args.focus_lang
    forced = set(load_channels([Path(p) for p in args.focus_seeds])) if args.focus_seeds else set()
    link_types = set(args.link_types.split(","))

    # Round number kept in the nodes: a re-run continues instead of
    # starting at round 1 and taking another --focus-rounds batches.
    last_round = max((n.get("focus_round") or 0 for n in nodes.values()), default=0)
    for rnd in range(last_round + 1, args.focus_rounds + 1):
        # 1) finish the pending ones (from the previous round or an
        #    interrupted run)
        todo = [ch for ch, n in nodes.items()
                if n.get("crawl_mode") == "focus" and n["status"] == "pending"]
        blocked: list[str] = []
        for i, ch in enumerate(todo, 1):
            logger.info(f"[focus {lang}, round {rnd}, {i}/{len(todo)}] {ch}")
            res = await fetch_channel(client, ch, out_dir, logger, limit=args.limit,
                                      since=args.focus_since, until=args.focus_until,
                                      skip_groups=skip_groups,
                                      max_flood_wait=args.max_flood_wait)
            if res["status"] == "resolve_blocked":
                blocked.append(ch)
                continue
            if res["status"] == "flood_stop":
                save_state(out_dir, state)
                flood_message(logger, res, ch)
                return False
            apply_fetch_result(out_dir, nodes[ch], ch, res)
            save_state(out_dir, state)

        if blocked:
            # the next round only after this one is fetched completely
            log_resolve_blocked(logger, blocked)
            return False

        # 2) the source set: channels in the language + forced ones
        focus = set()
        for ch, n in nodes.items():
            if n["status"] != "done":
                continue
            share = ensure_lang_share(out_dir, ch, n, lang)
            if ch in forced or (share is not None and share >= args.focus_min_share):
                focus.add(ch)
        save_state(out_dir, state)
        logger.info(f"=== Focus {lang}, round {rnd}: {len(focus)} source channels: "
                    f"{', '.join(sorted(focus))}")

        # 3) candidates from edges of those channels only
        id_map = build_channel_id_map(out_dir)
        rows: list[dict] = []
        for ch in sorted(focus):
            rows.extend(channel_link_rows(out_dir, ch, id_map))
        exclude = set(nodes) | {p.stem for p in out_dir.glob("*.jsonl")}
        cands = select_candidates_rows(rows, focus, exclude, link_types, args.focus_min_mentions,
                                       args.focus_min_sources, args.focus_max_per_round)
        if not cands:
            logger.info(f"Focus {lang}: no new candidates - done")
            return True
        for c in cands:
            src_depths = [nodes[s]["depth"] for s in c["sources"] if s in nodes]
            nodes[c["channel"]] = {
                "depth": (min(src_depths) + 1) if src_depths else 1,
                "status": "pending",
                "crawl_mode": "focus",
                "focus_round": rnd,
                "discovered_from": c["sources"],
                "discovery_weight": c["weight"],
                "discovery_mention": c["mention"],
                "discovery_forward": c["forward"],
            }
        save_state(out_dir, state)
        preview = ", ".join(f"{c['channel']}({c['n_sources']}src/{c['weight']})" for c in cands[:15])
        logger.info(f"Focus {lang}, round {rnd}: added {len(cands)} channels: {preview}"
                    + (" ..." if len(cands) > 15 else ""))

    # candidates from the last round must be fetched too
    todo = [ch for ch, n in nodes.items() if n.get("crawl_mode") == "focus" and n["status"] == "pending"]
    blocked = []
    for i, ch in enumerate(todo, 1):
        logger.info(f"[focus {lang}, final fetch {i}/{len(todo)}] {ch}")
        res = await fetch_channel(client, ch, out_dir, logger, limit=args.limit,
                                  since=args.focus_since, until=args.focus_until,
                                  skip_groups=skip_groups,
                                  max_flood_wait=args.max_flood_wait)
        if res["status"] == "resolve_blocked":
            blocked.append(ch)
            continue
        if res["status"] == "flood_stop":
            save_state(out_dir, state)
            flood_message(logger, res, ch)
            return False
        apply_fetch_result(out_dir, nodes[ch], ch, res)
        save_state(out_dir, state)
    if blocked:
        log_resolve_blocked(logger, blocked)
        return False
    return True


async def backfill_all(args, logger, client, state: dict) -> bool:
    """Pulls history older than --since for fetched channels.  Smallest
    channels first (many finish quickly; big ones like TASS at the end)."""
    out_dir = Path(args.out_dir)
    nodes: dict[str, dict] = state["nodes"]
    todo = sorted((ch for ch, n in nodes.items()
                   if n["status"] == "done" and n["depth"] >= args.backfill_min_depth),
                  key=lambda ch: (nodes[ch].get("n_messages") or 0, ch))
    logger.info(f"=== Backfill: {len(todo)} channels to check"
                + (f" (down to {args.backfill_until.date()})" if args.backfill_until else " (to the start)")
                + " ===")
    for i, ch in enumerate(todo, 1):
        res = await backfill_channel(client, ch, out_dir, logger, until=args.backfill_until,
                                     max_flood_wait=args.max_flood_wait)
        if res["status"] == "flood_stop":
            save_state(out_dir, state)
            flood_message(logger, res, ch)
            return False
        if res["status"] == "ok":
            nodes[ch]["n_messages"] = res["n_total"]
            nodes[ch]["backfilled_utc"] = _now()
            logger.info(f"[backfill {i}/{len(todo)}] {ch}: +{res['n_new']}")
        elif res["status"] not in ("skipped",):
            logger.warning(f"[backfill {i}/{len(todo)}] {ch}: {res['status']} {res.get('error') or ''}")
        save_state(out_dir, state)
    return True


def finalize(args, state_logger) -> None:
    out_dir = Path(args.out_dir)
    state = load_state(out_dir)
    state_logger.info("Recomputing the link graph of the whole network...")
    build_link_graph(out_dir)
    nodes_path = write_nodes_csv(out_dir, state)
    state_logger.info(f"Nodes: {nodes_path}")
    gml = write_graphml(out_dir, state, state_logger)
    if gml:
        state_logger.info(f"Graph for Gephi: {gml}")
    discover_channels_run(out_dir, [Path(p) for p in args.seeds])

    counts: dict[str, int] = {}
    for n in state["nodes"].values():
        key = f"level {n['depth']} / {n['status']}"
        counts[key] = counts.get(key, 0) + 1
    for k in sorted(counts):
        state_logger.info(f"  {k}: {counts[k]}")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Crawl a Telegram channel network: seed channels -> mentioned channels -> ...",
    )
    p.add_argument("--seeds", "-c", required=True, action="append", metavar="FILE",
                   help="File with seed channels (same format as fetch_raw.py). Can be given several times.")
    p.add_argument("--out-dir", "-o", default="data-crawl", metavar="DIR",
                   help="Common directory for the whole crawl (default: data-crawl)")
    p.add_argument("--depth", "-d", type=int, default=1,
                   help="How many levels from the seed channels (0 = seeds only; default 1)")
    p.add_argument("--max-per-level", type=int, default=20, metavar="N",
                   help="Max. number of NEW channels added per level (default 20; 0 = no limit)")
    p.add_argument("--min-mentions", type=int, default=3, metavar="N",
                   help="Minimum total mentions/forwards for a channel to enter the crawl (default 3)")
    p.add_argument("--min-sources", type=int, default=1, metavar="N",
                   help="Minimum number of DISTINCT channels pointing at it (default 1)")
    p.add_argument("--link-types", default="mention,forward",
                   choices=["mention,forward", "forward", "mention"],
                   help="Which links count when selecting candidates (default both)")
    p.add_argument("--include-groups", action="store_true",
                   help="Also fetch discussion groups (megagroups) discovered in the crawl. "
                        "Skipped by default: large, slow, and mostly private people's posts.")
    p.add_argument("--since", type=parse_date, default=None, metavar="YYYY-MM-DD",
                   help="For DISCOVERED channels fetch only messages from this date "
                        "(seed channels still in full, unless --since-seeds)")
    p.add_argument("--until", type=parse_date, default=None, metavar="YYYY-MM-DD",
                   help="For DISCOVERED channels fetch only messages up to this date, inclusive "
                        "(seed channels in full, unless --until-seeds)")
    p.add_argument("--since-seeds", action="store_true",
                   help="Apply --since to seed channels too")
    p.add_argument("--until-seeds", action="store_true",
                   help="Apply --until to seed channels too")
    p.add_argument("--limit", "-n", type=int, default=None, metavar="N",
                   help="Test mode: max. N messages per channel (the OLDEST ones!)")
    p.add_argument("--refresh", action="store_true",
                   help="Also pull new messages in channels already fetched")
    p.add_argument("--refresh-max-age", type=float, default=0, metavar="H",
                   help="With --refresh: skip channels refreshed within the last H hours "
                        "(fast resumption; default 0 = refresh all)")
    p.add_argument("--reexpand", action="store_true",
                   help="Select candidates again on already-expanded levels "
                        "(e.g. after changing --max-per-level / --min-mentions)")
    p.add_argument("--max-flood-wait", type=int, default=DEFAULT_MAX_FLOOD_WAIT, metavar="S",
                   help=f"Pause the crawl if Telegram asks to wait longer than S seconds "
                        f"(default {DEFAULT_MAX_FLOOD_WAIT})")
    p.add_argument("--session", default=SESSION_NAME, metavar="NAME")

    g = p.add_argument_group("language-focused crawl (after the plain crawl)")
    g.add_argument("--focus-lang", choices=sorted(LANG_PATTERNS), default=None,
                   help="A separate snowball within one language, e.g. 'pl' (see code comments)")
    g.add_argument("--focus-seeds", action="append", default=[], metavar="FILE",
                   help="Channels always treated as focus sources (e.g. Russian-language about country X)")
    g.add_argument("--focus-min-share", type=float, default=0.3, metavar="X",
                   help="Min. share of posts with the language's characters for a channel to be a source (default 0.3)")
    g.add_argument("--focus-rounds", type=int, default=3, metavar="N",
                   help="TOTAL number of snowball rounds, also from previous runs (default 3)")
    g.add_argument("--focus-max-per-round", type=int, default=40, metavar="N",
                   help="Max. new channels per round (default 40)")
    g.add_argument("--focus-min-sources", type=int, default=2, metavar="N",
                   help="Min. number of distinct source channels pointing at a candidate (default 2)")
    g.add_argument("--focus-min-mentions", type=int, default=3, metavar="N",
                   help="Min. total mentions/forwards (default 3)")
    g.add_argument("--focus-since", type=parse_date, default=None, metavar="YYYY-MM-DD",
                   help="From when to fetch focus channels (default: full history)")
    g.add_argument("--focus-until", type=parse_date, default=None, metavar="YYYY-MM-DD",
                   help="Up to when (inclusive) to fetch focus channels")

    b = p.add_argument_group("pulling older history")
    b.add_argument("--backfill", action="store_true",
                   help="At the end, pull history older than --since for fetched channels (resumable)")
    b.add_argument("--backfill-until", type=parse_date, default=None, metavar="YYYY-MM-DD",
                   help="Backfill only down to this date (default: to the channel start)")
    b.add_argument("--backfill-min-depth", type=int, default=0, metavar="D",
                   help="Backfill only channels of level >= D (default 0 = all)")
    return p.parse_args()


def main() -> None:
    load_dotenv()
    logger = setup_logging()
    args = parse_args()
    if not os.getenv("API_ID") or not os.getenv("API_HASH"):
        logger.critical("Missing API_ID or API_HASH in the .env file - aborting.")
        return
    missing = [p for p in args.seeds + args.focus_seeds if not Path(p).exists()]
    if missing:
        logger.critical(f"Channel files not found: {missing}")
        return
    if args.max_per_level == 0:
        args.max_per_level = None

    logger.info(f"Crawl: depth={args.depth}, max_per_level={args.max_per_level}, "
                f"min_mentions={args.min_mentions}, min_sources={args.min_sources}, "
                f"link_types={args.link_types}, since={args.since.date() if args.since else None}, "
                f"until={args.until.date() if args.until else None}, "
                f"groups={'yes' if args.include_groups else 'no'}, "
                f"focus={args.focus_lang or '-'}, backfill={'yes' if args.backfill else 'no'} "
                f"-> {args.out_dir}")
    try:
        done = asyncio.run(crawl(args, logger))
    except KeyboardInterrupt:
        logger.warning("Interrupted (Ctrl+C) - state saved; re-run to resume.")
        done = False
    finalize(args, logger)
    logger.info("Crawl finished." if done else "Crawl paused - partial results saved.")


if __name__ == "__main__":
    main()
