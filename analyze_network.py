"""
Network analysis after a crawl: the most important channels, links,
dependencies.
=======================================================================

Reads the output of crawl.py (crawl_state.json, channel_links.csv,
<channel>.jsonl, <channel>_meta.json) and does NOT modify the raw data.
Results go to <out-dir>/analysis/:

  report.md                  rankings, communities, dependencies, data quality
  network.html               interactive graph (browser, offline): labelled
                             nodes and edges with link counts
  network_core.graphml       core (fetched channels) for Gephi, with metrics
  network_extended.graphml   core + unfetched channels referenced by many
                             fetched ones
  nodes_metrics.csv          metrics and profile of every channel of the
                             extended network
  edges_metrics.csv          edges: mentions, forwards, dependencies
  narration_priority.csv     channels with data ranked by their network
                             importance (input list for narrative analysis)
  profiles_cache.json        cache of channel profiles (speeds up later runs)

Usage:
    python analyze_network.py --out-dir data-crawl
    python analyze_network.py --out-dir data-crawl --ext-min-sources 2 --ext-max 250
    python analyze_network.py --out-dir data-crawl --since 2022-01-01   # from a date
    python analyze_network.py --out-dir data-crawl --since 2022-01-01 --until 2024-12-31

Date window: by default the WHOLE fetched history counts (--since all /
no options), both in the links and in the channel profiles.  Filtered
edges are written to analysis/links_window_<since>_<until>.csv;
channel_links.csv (whole history, needed by the crawl) stays untouched.

Methods (details in report.md):
  - edge weight = number of posts carrying the link; PageRank, HITS,
    betweenness and Louvain use log(1+weight) so that a few huge values
    (thousands of forwards) do not dominate the whole network,
  - betweenness: distance = 1 / log(1+weight) (a strong link is closer),
  - Louvain on the undirected graph (seed=42, reproducible result),
  - dependency A->B: the share of all of A's forwards coming from B.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path

try:
    import networkx as nx
except ImportError:
    raise SystemExit("networkx is missing. Install it: python -m pip install networkx scipy")

from common import FETCHED_STATUSES, migrate_statuses, plausible_channel_name
from link_graph import _TME_NON_CHANNEL_PREFIXES, build_link_graph

ANALYSIS_DIR = "analysis"
_CYR = re.compile(r"[Ѐ-ӿ]")
_PL = re.compile(r"[ąćęłńóśźżĄĆĘŁŃÓŚŹŻ]")


# ---------------------------------------------------------------------------
# Channel profiles (from jsonl files, with cache)
# ---------------------------------------------------------------------------

def profile_channel(jsonl: Path, since: str | None = None, until: str | None = None) -> dict:
    n_all = 0
    n = fwd = text_n = cyr = pl = 0
    views: list[int] = []
    reactions = 0
    first = last = None
    with jsonl.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            n_all += 1
            d = (r.get("date_utc") or "")[:10]
            if since and d < since:
                continue
            if until and d > until:
                continue
            n += 1
            dd = r.get("date_utc")
            if dd:
                if first is None or dd < first:
                    first = dd
                if last is None or dd > last:
                    last = dd
            if r.get("fwd_from_id") is not None or r.get("fwd_from_name"):
                fwd += 1
            t = r.get("text_raw") or ""
            if t.strip():
                text_n += 1
                if _CYR.search(t):
                    cyr += 1
                if _PL.search(t):
                    pl += 1
            if isinstance(r.get("views"), int):
                views.append(r["views"])
            reactions += r.get("reactions_total") or 0
    views.sort()
    days = None
    if first and last:
        days = max(1.0, (datetime.fromisoformat(last) - datetime.fromisoformat(first)).days)
    return {
        "n_messages": n,
        "n_messages_all": n_all,
        "first_post": first,
        "last_post": last,
        "posts_per_day": round(n / days, 2) if days else None,
        "fwd_share": round(fwd / n, 3) if n else None,
        "cyrillic_share": round(cyr / text_n, 3) if text_n else None,
        "polish_share": round(pl / text_n, 3) if text_n else None,
        "median_views": views[len(views) // 2] if views else None,
        "reactions_per_post": round(reactions / n, 1) if n else None,
    }


def load_profiles(out_dir: Path, channels: list[str], cache_path: Path,
                  since: str | None = None, until: str | None = None) -> dict[str, dict]:
    cache = {}
    if cache_path.exists():
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            cache = {}
    out = {}
    for i, ch in enumerate(channels, 1):
        p = out_dir / f"{ch}.jsonl"
        if not p.exists():
            continue
        st = p.stat()
        key = f"{st.st_size}:{int(st.st_mtime)}:{since or 'all'}:{until or 'all'}"
        c = cache.get(ch)
        if c and c.get("_key") == key:
            out[ch] = c
            continue
        print(f"  profile [{i}/{len(channels)}] {ch} ({st.st_size / 1e6:.0f} MB)...", flush=True)
        prof = profile_channel(p, since, until)
        prof["_key"] = key
        out[ch] = cache[ch] = prof
    cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


def load_meta(out_dir: Path, ch: str) -> dict:
    p = out_dir / f"{ch}_meta.json"
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {}


# ---------------------------------------------------------------------------
# Graph
# ---------------------------------------------------------------------------

def links_file(out_dir: Path, since: str | None, until: str | None) -> Path:
    """Edge file for the date window; recomputed when channel data are
    newer than it."""
    if not since and not until:
        return out_dir / "channel_links.csv"
    name = f"links_window_{since or 'all'}_{until or 'all'}.csv"
    path = out_dir / ANALYSIS_DIR / name
    inputs = [*out_dir.glob("*.jsonl"), out_dir / "fwd_id_map.json",
              out_dir / "channel_aliases.json"]
    newest = max((p.stat().st_mtime for p in inputs if p.exists()), default=0)
    if not path.exists() or path.stat().st_mtime <= newest:
        print(f"Computing links from posts "
              f"{f'from {since}' if since else ''}{f' to {until}' if until else ''} "
              f"(reads all *.jsonl)...", flush=True)
        path.parent.mkdir(exist_ok=True)
        build_link_graph(out_dir, since=since, until=until, out_path=path)
    return path


def load_links(path: Path) -> list[dict]:
    with path.open(encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        r["weight"] = int(r["weight"])
    return rows


def build_graph(nodes: set[str], links: list[dict]) -> nx.DiGraph:
    g = nx.DiGraph()
    g.add_nodes_from(nodes)
    for r in links:
        s, t = r["source"], r["target"]
        if s not in nodes or t not in nodes or s == t:
            continue
        if not g.has_edge(s, t):
            g.add_edge(s, t, weight=0, mention=0, forward=0,
                       first_seen=r["first_seen_utc"], last_seen=r["last_seen_utc"])
        e = g[s][t]
        e["weight"] += r["weight"]
        e[r["link_type"]] += r["weight"]
        if r["first_seen_utc"] and (not e["first_seen"] or r["first_seen_utc"] < e["first_seen"]):
            e["first_seen"] = r["first_seen_utc"]
        if r["last_seen_utc"] and (not e["last_seen"] or r["last_seen_utc"] > e["last_seen"]):
            e["last_seen"] = r["last_seen_utc"]
    for _, _, e in g.edges(data=True):
        e["w_log"] = math.log1p(e["weight"])
        e["dist"] = 1.0 / e["w_log"]
    return g


def compute_metrics(g: nx.DiGraph) -> dict[str, dict]:
    m: dict[str, dict] = {n: {} for n in g}
    for n in g:
        ins = g.in_edges(n, data=True)
        outs = g.out_edges(n, data=True)
        m[n]["in_sources"] = len(ins)
        m[n]["in_weight"] = sum(e["weight"] for *_, e in ins)
        m[n]["in_mention"] = sum(e["mention"] for *_, e in ins)
        m[n]["in_forward"] = sum(e["forward"] for *_, e in ins)
        m[n]["out_targets"] = len(outs)
        m[n]["out_weight"] = sum(e["weight"] for *_, e in outs)
    if g.number_of_edges() == 0:
        return m
    pr = nx.pagerank(g, weight="w_log")
    bt = nx.betweenness_centrality(g, weight="dist", normalized=True)
    try:
        gh = nx.DiGraph()
        gh.add_nodes_from(g)
        gh.add_weighted_edges_from((u, v, e["w_log"]) for u, v, e in g.edges(data=True))
        hubs, auth = nx.hits(gh, max_iter=1000, normalized=True)
    except Exception:
        hubs, auth = {}, {}
    und = nx.Graph()
    und.add_nodes_from(g)
    for u, v, e in g.edges(data=True):
        w = und[u][v]["weight"] + e["w_log"] if und.has_edge(u, v) else e["w_log"]
        und.add_edge(u, v, weight=w)
    comms = nx.community.louvain_communities(und, weight="weight", seed=42)
    comms = sorted(comms, key=len, reverse=True)
    for i, c in enumerate(comms):
        for n in c:
            m[n]["community"] = i
    for n in g:
        m[n]["pagerank"] = round(pr.get(n, 0), 5)
        m[n]["betweenness"] = round(bt.get(n, 0), 5)
        m[n]["hub"] = round(hubs.get(n, 0), 5)
        m[n]["authority"] = round(auth.get(n, 0), 5)
    return m


def pct_rank(values: dict[str, float]) -> dict[str, float]:
    items = sorted(values.items(), key=lambda kv: kv[1])
    n = len(items)
    return {k: (i / (n - 1) if n > 1 else 1.0) for i, (k, _) in enumerate(items)}


# ---------------------------------------------------------------------------
# Outputs
# ---------------------------------------------------------------------------

def write_graphml(g: nx.DiGraph, info: dict[str, dict], path: Path) -> None:
    h = nx.DiGraph()
    for n in g:
        attrs = {"label": n}
        for k, v in info[n].items():
            if v is None or v == "" or k.startswith("_"):
                continue
            attrs[k] = v if isinstance(v, (int, float, str)) else str(v)
        h.add_node(n, **attrs)
    for u, v, e in g.edges(data=True):
        h.add_edge(u, v, weight=e["weight"], mention=e["mention"], forward=e["forward"],
                   label=f"{e['weight']} (m{e['mention']}/f{e['forward']})",
                   first_seen=e["first_seen"] or "", last_seen=e["last_seen"] or "")
    nx.write_graphml(h, path)


def write_csv(path: Path, rows: list[dict], fields: list[str]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore", quoting=csv.QUOTE_MINIMAL)
        w.writeheader()
        for r in rows:
            w.writerow(r)


def layout(g: nx.DiGraph, seed: int = 42) -> dict[str, tuple[float, float]]:
    und = nx.Graph()
    und.add_nodes_from(g)
    for u, v, e in g.edges(data=True):
        und.add_edge(u, v, weight=e["w_log"])
    k = 2.2 / math.sqrt(max(1, und.number_of_nodes()))
    pos = nx.spring_layout(und, weight="weight", k=k, iterations=300, seed=seed)
    return {n: (round(float(x) * 1000, 1), round(float(y) * 1000, 1)) for n, (x, y) in pos.items()}


def graph_json(g: nx.DiGraph, info: dict[str, dict]) -> dict:
    pos = layout(g)
    keep = ("title", "status", "depth", "community", "participants_count", "n_messages",
            "pagerank", "betweenness", "in_sources", "in_weight", "in_mention", "in_forward",
            "out_targets", "out_weight", "fwd_share", "cyrillic_share", "polish_share",
            "first_post", "last_post", "in_core", "importance")
    nodes = [{"id": n, "x": pos[n][0], "y": pos[n][1],
              **{k: info[n].get(k) for k in keep}} for n in g]
    edges = [{"s": u, "t": v, "w": e["weight"], "m": e["mention"], "f": e["forward"],
              "dep": e.get("dep_fwd_share")} for u, v, e in g.edges(data=True)]
    return {"nodes": nodes, "edges": edges}


# ---------------------------------------------------------------------------
# Main procedure
# ---------------------------------------------------------------------------

def run(out_dir: Path, ext_min_sources: int, ext_min_weight: int, ext_max: int,
        since: str | None = None, until: str | None = None) -> Path:
    adir = out_dir / ANALYSIS_DIR
    adir.mkdir(exist_ok=True)

    state_path = out_dir / "crawl_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {"nodes": {}}
    migrate_statuses(out_dir, state)  # in memory only: 'done' with 0 messages -> restricted/empty
    snodes: dict[str, dict] = state["nodes"]
    if not snodes:  # a fetch_raw.py directory, without a crawl
        snodes = {p.stem: {"depth": 0, "status": "done"} for p in out_dir.glob("*.jsonl")}

    links = [r for r in load_links(links_file(out_dir, since, until))
             if r["target"].lower() not in _TME_NON_CHANNEL_PREFIXES
             and r["source"].lower() not in _TME_NON_CHANNEL_PREFIXES]
    core = {ch for ch, n in snodes.items()
            if n.get("status") in FETCHED_STATUSES and ch not in _TME_NON_CHANNEL_PREFIXES}
    window = (f"posts {f'from {since}' if since else ''}"
              f"{f' to {until}' if until else ''}") if since or until else "all history"
    print(f"Core: {len(core)} fetched channels; edges: {len(links)} ({window})")

    print("Channel profiles (the first run reads all *.jsonl, then cache)...")
    profiles = load_profiles(out_dir, sorted(core), adir / "profiles_cache.json", since, until)

    # --- extended network: unfetched, but referenced by >= N core channels
    ext_agg: dict[str, dict] = defaultdict(lambda: {"src": set(), "w": 0})
    for r in links:
        t = r["target"]
        if r["source"] in core and t not in core and r["target_resolved"] == "True" \
                and plausible_channel_name(t) and t not in snodes:
            ext_agg[t]["src"].add(r["source"])
            ext_agg[t]["w"] += r["weight"]
    ext = [(t, a) for t, a in ext_agg.items()
           if len(a["src"]) >= ext_min_sources and a["w"] >= ext_min_weight]
    ext.sort(key=lambda ta: (-len(ta[1]["src"]), -ta[1]["w"], ta[0]))
    ext_nodes = {t for t, _ in ext[:ext_max]}
    print(f"Extended network: +{len(ext_nodes)} unfetched channels "
          f"(>= {ext_min_sources} core sources, >= {ext_min_weight} links)")

    g_core = build_graph(core, links)
    g_ext = build_graph(core | ext_nodes, links)

    # --- dependencies (over all links, including to channels outside both graphs)
    tot_fwd: dict[str, int] = defaultdict(int)
    tot_men: dict[str, int] = defaultdict(int)
    for r in links:
        (tot_fwd if r["link_type"] == "forward" else tot_men)[r["source"]] += r["weight"]
    for g in (g_core, g_ext):
        for u, v, e in g.edges(data=True):
            e["dep_fwd_share"] = round(e["forward"] / tot_fwd[u], 3) if tot_fwd[u] else 0.0
            e["dep_mention_share"] = round(e["mention"] / tot_men[u], 3) if tot_men[u] else 0.0
            nmsg = profiles.get(u, {}).get("n_messages") or 0
            e["fwd_per_100_posts"] = round(100 * e["forward"] / nmsg, 2) if nmsg else None
            e["reciprocal"] = g.has_edge(v, u)

    print("Network metrics...")
    m_core = compute_metrics(g_core)
    m_ext = compute_metrics(g_ext)

    # --- node table (extended network; core structure separately)
    info: dict[str, dict] = {}
    for n in g_ext:
        sn = snodes.get(n, {})
        meta = load_meta(out_dir, n) if n in core else {}
        row = {
            "channel": n, "label": n, "in_core": n in core,
            "title": sn.get("title") or meta.get("title") or "",
            "status": sn.get("status", "not_fetched"),
            "depth": sn.get("depth"),
            "participants_count": sn.get("participants_count") or meta.get("participants_count"),
            "restricted": bool(meta.get("restriction_reason")),
            "discovered_from": "|".join(sn.get("discovered_from") or []),
            "ext_core_sources": len(ext_agg[n]["src"]) if n in ext_nodes else None,
        }
        row.update({k: v for k, v in profiles.get(n, {}).items() if not k.startswith("_")})
        row.update(m_ext[n])
        if n in core:
            row["betweenness_core"] = m_core[n].get("betweenness")
            row["hub_core"] = m_core[n].get("hub")
            row["authority_core"] = m_core[n].get("authority")
            row["community_core"] = m_core[n].get("community")
        info[n] = row

    # --- combined importance (for narrative-analysis priority)
    pr = pct_rank({n: info[n].get("pagerank", 0) for n in g_ext})
    src = pct_rank({n: info[n].get("in_sources", 0) for n in g_ext})
    bt = pct_rank({n: info[n].get("betweenness", 0) for n in g_ext})
    subs = pct_rank({n: info[n].get("participants_count") or 0 for n in g_ext})
    for n in g_ext:
        info[n]["importance"] = round(0.35 * pr[n] + 0.30 * src[n] + 0.20 * bt[n] + 0.15 * subs[n], 3)

    node_fields = [
        "channel", "title", "in_core", "status", "depth", "importance", "community",
        "participants_count", "pagerank", "in_sources", "in_weight", "in_mention", "in_forward",
        "out_targets", "out_weight", "betweenness", "hub", "authority",
        "betweenness_core", "hub_core", "authority_core", "community_core",
        "n_messages", "n_messages_all", "first_post", "last_post", "posts_per_day",
        "fwd_share", "cyrillic_share", "polish_share", "median_views", "reactions_per_post",
        "restricted", "ext_core_sources", "discovered_from",
    ]
    nodes_sorted = sorted(info.values(), key=lambda r: -r["importance"])
    write_csv(adir / "nodes_metrics.csv", nodes_sorted, node_fields)

    edge_rows = []
    for u, v, e in g_ext.edges(data=True):
        edge_rows.append({"source": u, "target": v, "weight": e["weight"], "mention": e["mention"],
                          "forward": e["forward"], "dep_fwd_share": e["dep_fwd_share"],
                          "dep_mention_share": e["dep_mention_share"],
                          "fwd_per_100_posts": e["fwd_per_100_posts"], "reciprocal": e["reciprocal"],
                          "both_in_core": u in core and v in core,
                          "first_seen_utc": e["first_seen"], "last_seen_utc": e["last_seen"]})
    edge_rows.sort(key=lambda r: -r["weight"])
    write_csv(adir / "edges_metrics.csv", edge_rows, list(edge_rows[0].keys()) if edge_rows else ["source"])

    prio = [r for r in nodes_sorted if r["in_core"] and r["status"] == "done"]
    write_csv(adir / "narration_priority.csv",
              [{"rank": i, **r} for i, r in enumerate(prio, 1)],
              ["rank", "channel", "title", "importance", "community", "participants_count",
               "n_messages", "first_post", "last_post", "cyrillic_share", "polish_share", "fwd_share"])

    write_graphml(g_core, info, adir / "network_core.graphml")
    write_graphml(g_ext, info, adir / "network_extended.graphml")

    data = {"core": graph_json(g_core, info), "extended": graph_json(g_ext, info),
            "generated": datetime.now().strftime("%Y-%m-%d %H:%M"), "out_dir": str(out_dir)}
    html = HTML_TEMPLATE.replace("/*__DATA__*/null", json.dumps(data, ensure_ascii=False))
    (adir / "network.html").write_text(html, encoding="utf-8")

    write_report(adir / "report.md", out_dir, snodes, core, info, g_core, g_ext, edge_rows,
                 ext_min_sources, ext_min_weight, len(links), since, until)
    print(f"Done -> {adir}")
    return adir


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def _fmt(v, nd=3):
    if v is None or v == "":
        return "–"
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, float):
        return f"{v:.{nd}f}"
    if isinstance(v, int):
        return f"{v:,}"
    return str(v)


def _table(rows: list[dict], cols: list[tuple[str, str]]) -> str:
    out = ["| " + " | ".join(h for _, h in cols) + " |", "|" + "---|" * len(cols)]
    for r in rows:
        out.append("| " + " | ".join(_fmt(r.get(k)).replace("|", "/") for k, _ in cols) + " |")
    return "\n".join(out)


def write_report(path, out_dir, snodes, core, info, g_core, g_ext, edge_rows,
                 ext_min_sources, ext_min_weight, n_links, since=None, until=None) -> None:
    L: list[str] = []
    a = L.append
    a(f"# Channel network report: `{out_dir}`\n")
    a(f"Generated: {datetime.now():%Y-%m-%d %H:%M}. Interactive graph: `network.html`.\n")

    a("## 1. Data scope\n")
    if since or until:
        n_all = sum((info[n].get("n_messages_all") or 0) for n in core if n in info)
        n_in = sum((info[n].get("n_messages") or 0) for n in core if n in info)
        a(f"**Date window: posts {f'from {since}' if since else ''}"
          f"{f' to {until}' if until else ''}.** All links and profiles are computed only "
          f"from this period; {_fmt(n_all - n_in)} older/newer messages skipped.\n")
    else:
        a("**No date window:** the whole fetched history is counted.\n")
    by: dict[tuple, int] = defaultdict(int)
    for n in snodes.values():
        by[(n.get("depth"), n.get("status"))] += 1
    a(_table([{"d": d, "s": s, "n": c} for (d, s), c in sorted(by.items(), key=lambda kv: (kv[0][0] or 0, str(kv[0][1])))],
             [("d", "level"), ("s", "status"), ("n", "channels")]))
    tot_msg = sum((info[n].get("n_messages") or 0) for n in core if n in info)
    a(f"\n- Core (fetched channels): **{len(core)}** channels, **{_fmt(tot_msg)}** messages, "
      f"**{g_core.number_of_edges()}** edges between them.")
    a(f"- Extended network: core + **{g_ext.number_of_nodes() - len(core)}** unfetched channels "
      f"referenced by ≥ {ext_min_sources} core channels (≥ {ext_min_weight} links); "
      f"**{g_ext.number_of_edges()}** edges.")
    a(f"- All links (channel pairs, mentions and forwards counted separately): {_fmt(n_links)} "
      f"(also to channels outside both graphs).\n")

    a("## 2. Data quality\n")
    bad = [info[n] for n in core if info[n]["status"] in ("restricted", "empty")]
    if bad:
        a("Channels without content (they only have incoming edges, so their role as "
          "distributing sources is underestimated; narrative analysis will not cover them):\n")
        a(_table(bad, [("channel", "channel"), ("title", "title"), ("status", "status"),
                       ("participants_count", "subscribers"), ("in_sources", "pointing channels")]))
        a("\n`restricted` = Telegram blocks the channel in the fetching account's country "
          "(e.g. EU sanctions on RT/Sputnik). Fetching it would require a connection "
          "from a different country.\n")
    small = [info[n] for n in core if info[n]["status"] == "done" and (info[n].get("n_messages") or 0) < 50]
    if small:
        a("Channels with very few messages (< 50): "
          + ", ".join(f"`{r['channel']}` ({r.get('n_messages')})" for r in small) + ".\n")
    since_nodes = []
    for n in core:
        lp = out_dir / f"{n}_log.json"
        if lp.exists():
            try:
                log = json.loads(lp.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                log = {}
            fs = log.get("fetch_since")
            fu = log.get("fetch_until")
            if fs or fu:
                span = f"from {fs[:10]}" if fs else ""
                span += f" to {fu[:10]}" if fu else ""
                since_nodes.append(f"`{n}` ({span.strip()})")
    if since_nodes and not since:
        a("Channels fetched from a date (`--since`), without older history: "
          + ", ".join(since_nodes) + ".\n")

    def top(key, n=20, pool=None, cols=None):
        pool = pool or list(info.values())
        rows = sorted(pool, key=lambda r: -(r.get(key) or 0))[:n]
        return _table(rows, cols)

    base = [("channel", "channel"), ("title", "title"), ("in_core", "fetched"), ("community", "comm.")]
    a("## 3. Most important channels\n")
    a("Each measure says something different, which is why there are several rankings. "
      "The combined score `importance` = 0.35·PageRank + 0.30·number of pointing channels "
      "+ 0.20·betweenness + 0.15·subscribers (all as percentile ranks 0–1, extended network).\n")
    a("### 3.1 Combined score\n")
    a(top("importance", 25, cols=base + [("importance", "importance"), ("pagerank", "PageRank"),
                                       ("in_sources", "pointing"), ("participants_count", "subs.")]))
    a("\n### 3.2 Influence in the network (PageRank, extended network)\n")
    a("A channel is important if it is referenced by channels that are themselves important.\n")
    a(top("pagerank", 20, cols=base + [("pagerank", "PageRank"), ("in_sources", "pointing"),
                                       ("in_weight", "incoming links")]))
    a("\n### 3.3 Content sources (most distinct pointing channels)\n")
    a(top("in_sources", 20, cols=base + [("in_sources", "pointing"), ("in_mention", "mentions"),
                                         ("in_forward", "forwards")]))
    a("\n### 3.4 Bridges between communities (betweenness, core)\n")
    a("Channels lying on the shortest paths between others; they connect clusters.\n")
    a(top("betweenness_core", 15, pool=[info[n] for n in core],
          cols=base + [("betweenness_core", "betweenness"), ("cyrillic_share", "Cyrillic"),
                       ("polish_share", "Polish letters")]))
    a("\n### 3.5 Distributors (HITS hub, core)\n")
    a("Channels that point at many important sources: aggregators and relays.\n")
    a(top("hub_core", 15, pool=[info[n] for n in core],
          cols=base + [("hub_core", "hub"), ("out_targets", "pointed at"),
                       ("fwd_share", "forward share")]))

    a("\n## 4. Communities (Louvain, extended network)\n")
    comms: dict[int, list[dict]] = defaultdict(list)
    for r in info.values():
        comms[r.get("community", -1)].append(r)
    for c in sorted(comms):
        members = sorted(comms[c], key=lambda r: -r["importance"])
        cyr = [r["cyrillic_share"] for r in members if r.get("cyrillic_share") is not None]
        pl = [r["polish_share"] for r in members if r.get("polish_share") is not None]
        lang = ""
        if cyr:
            lang = (f" · avg Cyrillic {sum(cyr) / len(cyr):.0%}, "
                    f"Polish letters {sum(pl) / len(pl):.0%} (fetched channels)")
        a(f"**Community {c}** ({len(members)} channels{lang}): "
          + ", ".join(f"`{r['channel']}`" for r in members[:15]) + (" …" if len(members) > 15 else "") + "\n")

    a("## 5. Strongest links\n")
    a(_table(edge_rows[:30], [("source", "from"), ("target", "to"), ("weight", "total"),
                              ("mention", "mentions"), ("forward", "forwards"),
                              ("dep_fwd_share", "share of source's forwards"), ("reciprocal", "mutual")]))
    a("\n## 6. Dependencies (who takes content from whom)\n")
    a("`share` = what fraction of all of channel A's forwards comes from channel B. "
      "Only pairs with ≥ 20 forwards.\n")
    deps = sorted([e for e in edge_rows if e["forward"] >= 20], key=lambda e: -e["dep_fwd_share"])[:30]
    a(_table(deps, [("source", "channel A"), ("target", "source B"), ("forward", "forwards"),
                    ("dep_fwd_share", "share"), ("fwd_per_100_posts", "per 100 posts of A")]))
    mutual = [e for e in edge_rows if e["reciprocal"] and e["source"] < e["target"] and e["both_in_core"]]
    mutual.sort(key=lambda e: -e["weight"])
    if mutual:
        a("\nStrongest mutual links (A↔B, weight in the A→B direction): "
          + ", ".join(f"`{e['source']}`↔`{e['target']}` ({e['weight']})" for e in mutual[:15]) + ".\n")

    a("\n## 7. Methods and limitations\n")
    a("- Edge A→B: a post of channel A mentions B (`@name`, `t.me/name`, hidden link) or is "
      "a forward from B. A mention counts once per post.\n"
      "- PageRank, HITS, Louvain: weights `log(1+link count)`; betweenness: distance "
      "`1/log(1+weight)`.\n"
      "- The core contains only fetched channels; metrics of unfetched channels rest solely "
      "on edges coming from the core.\n"
      "- Channels selected by snowballing from one seed: the network describes the "
      "neighbourhood of that channel, not the whole ecosystem.\n"
      "- Forwards from unnamed private channels (`id:…`) are in the edge file but not in "
      "the graphs.\n"
      "- The Cyrillic / Polish-letters share is a language approximation (computed over "
      "posts with text).\n")
    path.write_text("\n".join(L), encoding="utf-8")


# ---------------------------------------------------------------------------
# HTML (self-contained, offline)
# ---------------------------------------------------------------------------

HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>Telegram channel network</title>
<style>
:root{--bg:#fafaf8;--fg:#1d1d1b;--muted:#6b6b66;--line:#d9d9d3;--panel:#fff}
*{box-sizing:border-box}html,body{margin:0;height:100%;font:13px/1.4 system-ui,-apple-system,"Segoe UI",sans-serif;color:var(--fg);background:var(--bg)}
#app{display:grid;grid-template-columns:1fr 340px;height:100%}
#stage{position:relative;overflow:hidden}
svg{width:100%;height:100%;cursor:grab;display:block}svg.drag{cursor:grabbing}
#bar{position:absolute;top:10px;left:10px;right:10px;display:flex;flex-wrap:wrap;gap:8px 14px;align-items:center;background:rgba(255,255,255,.92);border:1px solid var(--line);border-radius:8px;padding:8px 12px}
#bar label{display:flex;gap:6px;align-items:center;color:var(--muted)}
#bar input[type=search]{width:160px;padding:3px 6px;border:1px solid var(--line);border-radius:5px}
#bar b{color:var(--fg);font-variant-numeric:tabular-nums}
#side{border-left:1px solid var(--line);background:var(--panel);overflow:auto;padding:14px 16px}
#side h2{font-size:15px;margin:0 0 2px}#side h3{font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);margin:16px 0 6px}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}td{padding:2px 4px;border-bottom:1px solid #eee;vertical-align:top}td:last-child{text-align:right}
.muted{color:var(--muted)}.lnk{cursor:pointer;color:#2459a6}.lnk:hover{text-decoration:underline}
.node text{font-size:var(--fs,12px);paint-order:stroke;stroke:#fafaf8;stroke-width:calc(var(--fs,12px)/4);stroke-linejoin:round;pointer-events:none}
.node{cursor:pointer}.edge{fill:none}.elabel{font-size:var(--efs,10px);fill:#55554f;paint-order:stroke;stroke:#fafaf8;stroke-width:calc(var(--efs,10px)/4);pointer-events:none;font-variant-numeric:tabular-nums}
.dim{opacity:.08}.legend span{display:inline-flex;align-items:center;gap:4px;margin:0 8px 4px 0}.legend i{width:10px;height:10px;border-radius:50%;display:inline-block}
</style></head><body>
<div id="app"><div id="stage">
<svg id="svg"><defs>
<marker id="arr" viewBox="0 -4 8 8" refX="8" refY="0" markerWidth="6" markerHeight="6" orient="auto"><path d="M0,-4L8,0L0,4" fill="#8a8a84"/></marker>
<marker id="arrH" viewBox="0 -4 8 8" refX="8" refY="0" markerWidth="6" markerHeight="6" orient="auto"><path d="M0,-4L8,0L0,4" fill="#c2410c"/></marker>
</defs><g id="vp"><g id="E"></g><g id="EL"></g><g id="N"></g></g></svg>
<div id="bar">
 <label>View <select id="view"><option value="core">core (fetched)</option><option value="extended">extended network</option></select></label>
 <label>Type <select id="etype"><option value="w">mentions + forwards</option><option value="m">mentions only</option><option value="f">forwards only</option></select></label>
 <label>Min. links <input id="minw" type="range" min="1" max="200" value="1"><b id="minwv">1</b></label>
 <label><input id="showel" type="checkbox" checked> numbers on edges</label>
 <label>Size <select id="size"><option value="pagerank">PageRank</option><option value="importance">importance</option><option value="participants_count">subscribers</option><option value="in_sources">pointing channels</option></select></label>
 <input id="q" type="search" placeholder="search channel…">
 <span class="muted" id="cnt"></span>
</div></div>
<div id="side"></div></div>
<script>
const DATA=/*__DATA__*/null;
const PAL=["#2563eb","#dc2626","#059669","#d97706","#7c3aed","#db2777","#0891b2","#65a30d","#ea580c","#4f46e5","#0d9488","#a16207","#be123c","#475569"];
const col=c=>c==null||c<0?"#9ca3af":PAL[c%PAL.length];
const $=id=>document.getElementById(id);
const svg=$("svg"),vp=$("vp"),NS="http://www.w3.org/2000/svg";
let view="core",sel=null,T={x:0,y:0,k:1},S=1;
function el(t,a,p){const e=document.createElementNS(NS,t);for(const k in a)e.setAttribute(k,a[k]);if(p)p.appendChild(e);return e}
const fmt=v=>v==null?"–":typeof v==="number"?(Number.isInteger(v)?v.toLocaleString("en-US"):v.toFixed(3)):v;
const pct=v=>v==null?"–":Math.round(v*100)+"%";
function G(){return DATA[view]}
function ev(e){const t=$("etype").value;return t==="m"?e.m:t==="f"?e.f:e.w}
function radius(n,arr){const k=$("size").value;const vals=arr.map(x=>x[k]||0);const mx=Math.max(...vals)||1;return S*(4+16*Math.sqrt((n[k]||0)/mx))}
function render(){
 const g=G(),minw=+$("minw").value,q=$("q").value.trim().toLowerCase(),showEL=$("showel").checked;
 $("minwv").textContent=minw;
 const byId=Object.fromEntries(g.nodes.map(n=>[n.id,n]));
 const edges=g.edges.filter(e=>ev(e)>=minw);
 const maxw=Math.max(1,...edges.map(ev));
 const nb=new Set();if(sel){nb.add(sel);edges.forEach(e=>{if(e.s===sel)nb.add(e.t);if(e.t===sel)nb.add(e.s)})}
 ["E","EL","N"].forEach(i=>$(i).innerHTML="");
 const R={};g.nodes.forEach(n=>R[n.id]=radius(n,g.nodes));
 for(const e of edges){
  const a=byId[e.s],b=byId[e.t];const hit=sel&&(e.s===sel||e.t===sel);
  const dx=b.x-a.x,dy=b.y-a.y,d=Math.hypot(dx,dy)||1;
  const mx=(a.x+b.x)/2-dy*.12,my=(a.y+b.y)/2+dx*.12;
  const ex=b.x-(b.x-mx)/Math.hypot(b.x-mx,b.y-my)*(R[e.t]+2),ey=b.y-(b.y-my)/Math.hypot(b.x-mx,b.y-my)*(R[e.t]+2);
  const w=S*(.4+3.2*Math.log1p(ev(e))/Math.log1p(maxw));
  const p=el("path",{d:`M${a.x},${a.y}Q${mx},${my} ${ex},${ey}`,class:"edge"+(sel&&!hit?" dim":""),stroke:hit?"#c2410c":"#8a8a84","stroke-opacity":hit?.9:.35,"stroke-width":w,"marker-end":hit?"url(#arrH)":"url(#arr)"},$("E"));
  el("title",{},p).textContent=`${e.s} → ${e.t}: ${e.w} (mentions ${e.m}, forwards ${e.f})`;
  if(showEL&&(!sel||hit)){const t=el("text",{x:(a.x+2*mx+b.x)/4,y:(a.y+2*my+b.y)/4,class:"elabel","text-anchor":"middle",dy:"3"},$("EL"));t.textContent=ev(e)}
 }
 for(const n of g.nodes){
  const match=q&&n.id.includes(q)||(n.title||"").toLowerCase().includes(q)&&q;
  const gg=el("g",{class:"node"+(sel&&!nb.has(n.id)?" dim":""),transform:`translate(${n.x},${n.y})`},$("N"));
  el("circle",{r:R[n.id],fill:col(n.community),"fill-opacity":n.in_core?1:.45,stroke:match?"#111":(n.in_core?"#fff":col(n.community)),"stroke-width":S*(match?3:1.5),"stroke-dasharray":n.in_core?"":`${3*S} ${2*S}`},gg);
  const t=el("text",{y:R[n.id],dy:"1.1em","text-anchor":"middle","font-weight":(n.in_core&&n.depth===0)||n.id===sel?"700":"400"},gg);t.textContent=n.id;
  gg.addEventListener("click",ev2=>{ev2.stopPropagation();select(n.id)});
  gg.addEventListener("mousedown",ev2=>startNodeDrag(ev2,n));
 }
 $("cnt").textContent=`${g.nodes.length} channels · ${edges.length}/${g.edges.length} edges`;
 side();
}
function side(){
 const g=G(),s=$("side");
 if(!sel){
  const comms={};g.nodes.forEach(n=>{(comms[n.community]??=[]).push(n)});
  const top=[...g.nodes].sort((a,b)=>(b.importance||0)-(a.importance||0)).slice(0,25);
  s.innerHTML=`<h2>Channel network</h2><div class="muted">${DATA.out_dir} · ${DATA.generated}</div>
  <p class="muted">Click a channel to see its links. The number on an edge = number of posts carrying the link (per selected type). A filled circle = fetched channel, semi-transparent with a dashed outline = unfetched. Color = community. Mouse wheel = zoom, drag = pan.</p>
  <h3>Most important (combined score)</h3><table>${top.map((n,i)=>`<tr><td class="muted">${i+1}</td><td><span class="lnk" data-id="${n.id}">${n.id}</span><div class="muted">${n.title||""}</div></td><td>${fmt(n.importance)}</td></tr>`).join("")}</table>
  <h3>Communities</h3><div class="legend">${Object.keys(comms).sort((a,b)=>a-b).map(c=>`<div style="margin-bottom:6px"><span><i style="background:${col(+c)}"></i><b>${c}</b> (${comms[c].length})</span> <span class="muted">${comms[c].sort((a,b)=>(b.importance||0)-(a.importance||0)).slice(0,6).map(n=>n.id).join(", ")}</span></div>`).join("")}</div>`;
 }else{
  const n=g.nodes.find(x=>x.id===sel);
  const ins=g.edges.filter(e=>e.t===sel).sort((a,b)=>b.w-a.w),outs=g.edges.filter(e=>e.s===sel).sort((a,b)=>b.w-a.w);
  const row=(k,v)=>`<tr><td class="muted">${k}</td><td>${v}</td></tr>`;
  const lst=(arr,key)=>arr.slice(0,25).map(e=>`<tr><td><span class="lnk" data-id="${e[key]}">${e[key]}</span></td><td>${e.w} <span class="muted">(m${e.m}/f${e.f})</span></td></tr>`).join("");
  s.innerHTML=`<h2>${n.id}</h2><div class="muted">${n.title||""}</div><p><span class="lnk" data-id="">← back</span> · <a href="https://t.me/${n.id}" target="_blank" rel="noopener">t.me/${n.id}</a></p>
  <table>${row("status",n.status+(n.depth!=null?`, level ${n.depth}`:""))}${row("community",n.community)}${row("subscribers",fmt(n.participants_count))}${row("messages",fmt(n.n_messages))}${row("period",(n.first_post||"").slice(0,10)+" – "+(n.last_post||"").slice(0,10))}${row("importance",fmt(n.importance))}${row("PageRank",fmt(n.pagerank))}${row("betweenness",fmt(n.betweenness))}${row("pointing channels",n.in_sources)}${row("incoming (m/f)",`${fmt(n.in_weight)} (${fmt(n.in_mention)}/${fmt(n.in_forward)})`)}${row("channels pointed at",n.out_targets)}${row("forward share",pct(n.fwd_share))}${row("Cyrillic / Polish letters",pct(n.cyrillic_share)+" / "+pct(n.polish_share))}</table>
  <h3>Who points at this channel (${ins.length})</h3><table>${lst(ins,"s")}</table>
  <h3>Whom it points at (${outs.length})</h3><table>${lst(outs,"t")}</table>`;
 }
 s.querySelectorAll(".lnk").forEach(a=>a.onclick=()=>select(a.dataset.id||null));
}
function select(id){sel=id;render()}
function apply(){vp.setAttribute("transform",`translate(${T.x},${T.y}) scale(${T.k})`);
 svg.style.setProperty("--fs",(12/T.k)+"px");svg.style.setProperty("--efs",(10/T.k)+"px")}
function fit(){const g=G(),r=svg.getBoundingClientRect();const xs=g.nodes.map(n=>n.x),ys=g.nodes.map(n=>n.y);
 const x0=Math.min(...xs)-60,x1=Math.max(...xs)+60,y0=Math.min(...ys)-60,y1=Math.max(...ys)+60;
 T.k=Math.min(r.width/(x1-x0),(r.height-60)/(y1-y0));T.x=-x0*T.k+(r.width-(x1-x0)*T.k)/2;T.y=-y0*T.k+60+(r.height-60-(y1-y0)*T.k)/2;apply()}
svg.addEventListener("wheel",e=>{e.preventDefault();const r=svg.getBoundingClientRect(),mx=e.clientX-r.left,my=e.clientY-r.top,f=Math.exp(-e.deltaY*.0015);
 T.x=mx-(mx-T.x)*f;T.y=my-(my-T.y)*f;T.k*=f;apply()},{passive:false});
let pan=null,nd=null;
svg.addEventListener("mousedown",e=>{if(nd)return;pan={x:e.clientX-T.x,y:e.clientY-T.y,moved:false};svg.classList.add("drag")});
window.addEventListener("mousemove",e=>{if(nd){nd.n.x=(e.clientX-svg.getBoundingClientRect().left-T.x)/T.k;nd.n.y=(e.clientY-svg.getBoundingClientRect().top-T.y)/T.k;nd.moved=true;render();return}
 if(pan){T.x=e.clientX-pan.x;T.y=e.clientY-pan.y;pan.moved=true;apply()}});
window.addEventListener("mouseup",()=>{pan&&setTimeout(()=>pan=null,0);nd=null;svg.classList.remove("drag")});
svg.addEventListener("click",()=>{if(pan&&pan.moved)return;if(sel)select(null)});
function startNodeDrag(e,n){e.stopPropagation();nd={n,moved:false}}
function setView(v){view=v;sel=null;const g=G();fit();S=1/T.k;const mx=Math.max(...g.edges.map(e=>e.w),1);$("minw").max=Math.min(500,mx);
 let m=1;while(g.edges.filter(e=>e.w>=m).length>700&&m<mx)m++;$("minw").value=m;render();fit()}
$("view").onchange=e=>setView(e.target.value);["etype","minw","showel","size","q"].forEach(i=>$(i).addEventListener("input",render));
window.addEventListener("resize",fit);setView("core");
</script></body></html>"""


def main() -> None:
    p = argparse.ArgumentParser(description="Network analysis of crawled Telegram channels")
    p.add_argument("--out-dir", "-o", default="data-crawl", type=Path,
                   help="Crawl directory (default data-crawl)")
    p.add_argument("--ext-min-sources", type=int, default=3,
                   help="Extended network: an unfetched channel must be referenced by >= N core channels (3)")
    p.add_argument("--ext-min-weight", type=int, default=5,
                   help="Extended network: and have >= N links in total (5)")
    p.add_argument("--ext-max", type=int, default=150,
                   help="Extended network: max. number of added unfetched channels (150)")
    p.add_argument("--since", default="all", metavar="YYYY-MM-DD|all",
                   help="Count only posts from this date onwards (default: all = whole history)")
    p.add_argument("--until", default="all", metavar="YYYY-MM-DD|all",
                   help="Count only posts up to this date, inclusive")
    a = p.parse_args()
    since = None if a.since == "all" else a.since
    until = None if a.until == "all" else a.until
    for name, value in (("--since", since), ("--until", until)):
        if value:
            try:
                datetime.strptime(value, "%Y-%m-%d")
            except ValueError:
                p.error(f"{name}: invalid date '{value}', expected YYYY-MM-DD or all")
    if not (a.out_dir / "channel_links.csv").exists():
        raise SystemExit(f"{a.out_dir / 'channel_links.csv'} is missing - run crawl.py or link_graph.py first")
    run(a.out_dir, a.ext_min_sources, a.ext_min_weight, a.ext_max, since, until)


if __name__ == "__main__":
    main()
