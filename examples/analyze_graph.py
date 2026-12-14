"""
Example analysis of channel_links.csv (the output of link_graph.py)
with networkx: basic network statistics + export to GraphML for Gephi.

Requires: pip install networkx

Usage:
    python examples/analyze_graph.py --links data/channel_links.csv
    python examples/analyze_graph.py --links data/channel_links.csv --export graph.graphml
    python examples/analyze_graph.py --links data/channel_links.csv --type forward
"""
from __future__ import annotations

import argparse
import csv
from collections import Counter
from pathlib import Path

try:
    import networkx as nx
except ImportError:
    raise SystemExit(
        "networkx is missing. Install it: pip install networkx --break-system-packages"
    )


def load_graph(links_path: Path, link_type: str | None = None) -> nx.DiGraph:
    """Loads channel_links.csv as a directed graph. Each edge carries the
    attributes: link_type, weight, target_resolved.
    If source/target appear simultaneously as a mention and a forward,
    they will become two separate edges only if the graph is a
    multigraph - here, for simplicity, we merge them (summing the
    weight) into a single DiGraph, unless --type is given and we filter
    down to one kind of edge."""
    G = nx.DiGraph()
    with links_path.open(encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            if link_type and row["link_type"] != link_type:
                continue
            s, t, w = row["source"], row["target"], int(row["weight"])
            if G.has_edge(s, t):
                G[s][t]["weight"] += w
                G[s][t]["types"].add(row["link_type"])
            else:
                G.add_edge(s, t, weight=w, types={row["link_type"]})
    return G


def print_stats(G: nx.DiGraph, top_n: int = 15) -> None:
    print(f"Nodes: {G.number_of_nodes()}   Edges: {G.number_of_edges()}")
    print()

    in_weight = Counter()
    for u, v, data in G.edges(data=True):
        in_weight[v] += data["weight"]

    print(f"--- Top {top_n} most linked/forwarded channels (in-weight) ---")
    for channel, w in in_weight.most_common(top_n):
        in_deg = G.in_degree(channel)
        print(f"  {channel:<30} total_weight={w:<6} unique_sources={in_deg}")
    print()

    out_weight = Counter()
    for u, v, data in G.edges(data=True):
        out_weight[u] += data["weight"]

    print(f"--- Top {top_n} channels linking/forwarding the most (out-weight) ---")
    for channel, w in out_weight.most_common(top_n):
        out_deg = G.out_degree(channel)
        print(f"  {channel:<30} total_weight={w:<6} unique_targets={out_deg}")
    print()

    if G.number_of_nodes() > 2:
        try:
            und = G.to_undirected()
            components = list(nx.connected_components(und))
            largest = max(components, key=len)
            print(f"Connected components (undirected): {len(components)}, "
                  f"the largest spans {len(largest)} nodes ({len(largest)/G.number_of_nodes():.0%})")
        except Exception:
            pass


def main() -> None:
    p = argparse.ArgumentParser(description="Analysis of the graph of links between channels")
    p.add_argument("--links", "-l", required=True, type=Path,
                    help="Path to channel_links.csv (the output of link_graph.py)")
    p.add_argument("--type", choices=["mention", "forward"], default=None,
                    help="Limit the analysis to one edge type (default: both)")
    p.add_argument("--export", type=Path, default=None,
                    help="Save the graph as GraphML under this path (for loading into Gephi)")
    p.add_argument("--top", type=int, default=15, help="How many entries to show in the rankings")
    args = p.parse_args()

    if not args.links.exists():
        raise SystemExit(f"File not found: {args.links}")

    G = load_graph(args.links, link_type=args.type)
    print_stats(G, top_n=args.top)

    if args.export:
        # GraphML does not support set-typed attributes - convert to string
        G2 = G.copy()
        for _, _, data in G2.edges(data=True):
            if "types" in data:
                data["types"] = ",".join(sorted(data["types"]))
        nx.write_graphml(G2, args.export)
        print(f"\nGraph saved to {args.export} (open it in Gephi)")


if __name__ == "__main__":
    main()
