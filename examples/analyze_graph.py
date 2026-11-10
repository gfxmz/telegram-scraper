"""
Przykład analizy channel_links.csv (wynik link_graph.py) przy pomocy
networkx: podstawowe statystyki sieci + eksport do GraphML pod Gephi.

Wymaga: pip install networkx

Uzycie:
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
        "Brak networkx. Zainstaluj: pip install networkx --break-system-packages"
    )


def load_graph(links_path: Path, link_type: str | None = None) -> nx.DiGraph:
    """Wczytuje channel_links.csv jako graf skierowany. Kazda krawedz
    niesie atrybuty: link_type, weight, target_resolved.
    Jesli source/target wystepuja jednoczesnie jako mention i forward,
    zostana dwie osobne krawedzie tylko gdy graf jest multigrafem -
    tu dla prostoty laczymy je (sumujac wage) w jeden DiGraph, chyba
    ze podano --type i filtrujemy do jednego rodzaju krawedzi."""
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
    print(f"Wezly: {G.number_of_nodes()}   Krawedzie: {G.number_of_edges()}")
    print()

    in_weight = Counter()
    for u, v, data in G.edges(data=True):
        in_weight[v] += data["weight"]

    print(f"--- Top {top_n} najczesciej linkowanych/przekazywanych kanalow (in-weight) ---")
    for channel, w in in_weight.most_common(top_n):
        in_deg = G.in_degree(channel)
        print(f"  {channel:<30} suma_wag={w:<6} unikalnych_zrodel={in_deg}")
    print()

    out_weight = Counter()
    for u, v, data in G.edges(data=True):
        out_weight[u] += data["weight"]

    print(f"--- Top {top_n} kanalow linkujacych/przekazujacych najwiecej (out-weight) ---")
    for channel, w in out_weight.most_common(top_n):
        out_deg = G.out_degree(channel)
        print(f"  {channel:<30} suma_wag={w:<6} unikalnych_celow={out_deg}")
    print()

    if G.number_of_nodes() > 2:
        try:
            und = G.to_undirected()
            components = list(nx.connected_components(und))
            largest = max(components, key=len)
            print(f"Skladowe spojnosci (nieskierowane): {len(components)}, "
                  f"najwieksza obejmuje {len(largest)} wezlow ({len(largest)/G.number_of_nodes():.0%})")
        except Exception:
            pass


def main() -> None:
    p = argparse.ArgumentParser(description="Analiza grafu powiazan miedzy kanalami")
    p.add_argument("--links", "-l", required=True, type=Path,
                    help="Sciezka do channel_links.csv (wynik link_graph.py)")
    p.add_argument("--type", choices=["mention", "forward"], default=None,
                    help="Ogranicz analize do jednego typu krawedzi (domyslnie: oba)")
    p.add_argument("--export", type=Path, default=None,
                    help="Zapisz graf jako GraphML pod tym sciezka (do wczytania w Gephi)")
    p.add_argument("--top", type=int, default=15, help="Ile pozycji pokazac w rankingach")
    args = p.parse_args()

    if not args.links.exists():
        raise SystemExit(f"Nie znaleziono pliku: {args.links}")

    G = load_graph(args.links, link_type=args.type)
    print_stats(G, top_n=args.top)

    if args.export:
        # GraphML nie obsluguje atrybutow typu set - konwertuj na string
        G2 = G.copy()
        for _, _, data in G2.edges(data=True):
            if "types" in data:
                data["types"] = ",".join(sorted(data["types"]))
        nx.write_graphml(G2, args.export)
        print(f"\nZapisano graf do {args.export} (otworz w Gephi)")


if __name__ == "__main__":
    main()
