"""
Odkrywanie nowych kanalow na podstawie channel_links.csv
=====================================================================
Kanaly wspominane (mention) lub bedace zrodlem forwardow, ktorych NIE
MA jeszcze na Twoich listach do pobierania (--channels), sa kandydatami
do rozszerzenia korpusu. Ten modul agreguje je z channel_links.csv
(wynik link_graph.py) do jednej tabeli, gotowej do przejrzenia recznie
przed dopisaniem do listy kanalow.

Uzycie (osobno, po zbudowaniu channel_links.csv):
    python discover_channels.py --out-dir data \
        --channels channels/channels-pl.txt --channels channels/channels-ru.txt

Domyslnie wypisuje data/odkryte_kanaly.csv o kolumnach:
  channel                - znaleziona nazwa kanalu (nie na liscie --channels)
  mention_count            - suma wag wszystkich krawedzi (mention + forward)
                              prowadzacych do tego kanalu
  mention_count_type       - rozbicie sumy: "mention:X, forward:Y"
  mentioned_in_channels    - lista kanalow zrodlowych, posortowana malejaco
                              wg wagi, polaczona "|"
  n_source_channels        - z ilu roznych kanalow zrodlowych pochodzi
  last_updated              - czas wygenerowania tego wiersza (UTC)

Wazna uwaga: cele nierozwiazane (target_resolved=False w
channel_links.csv, czyli "id:<channel_id>" i "name:<nazwa>" z
niezidentyfikowanych forwardow) sa POMIJANE - nie mozna ich dopisac
do listy kanalow, bo nie znamy ich prawdziwej nazwy uzytkownika.
Widac je nadal w samym channel_links.csv, jesli chcesz je przejrzec
recznie (np. sprawdzic username po ID przez Telethon/webowy klient).
"""

from __future__ import annotations

import argparse
import csv
import logging
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from link_graph import normalize_channel

logger = logging.getLogger("discover_channels")


def load_tracked_channels(channel_files: list[Path]) -> set[str]:
    """Wczytuje kanaly juz obecne na listach --channels (te same pliki,
    co podaje sie do fetch_raw.py) - zeby ich nie zglaszac jako 'nowe'."""
    tracked: set[str] = set()
    for path in channel_files:
        if not path.exists():
            logger.warning(f"Plik z lista kanalow nie istnieje, pomijam: {path}")
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            tracked.add(normalize_channel(line))
    return tracked


def load_already_fetched_channels(out_dir: Path) -> set[str]:
    """Kanaly, dla ktorych juz istnieje <channel>.jsonl w out_dir - te tez
    nie sa 'nowe', nawet jesli operator nie ma ich juz na biezacej liscie
    --channels (np. usunieta z pliku po pobraniu)."""
    return {p.stem for p in out_dir.glob("*.jsonl")}


def discover(
    links_path: Path, tracked: set[str]
) -> list[dict]:
    # target -> {"mention": weight, "forward": weight, "sources": {source: total_weight}}
    agg: dict[str, dict] = defaultdict(lambda: {"mention": 0, "forward": 0, "sources": defaultdict(int)})

    with links_path.open(encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            if row["target_resolved"] != "True":
                continue  # "id:123" / "name:xxx" - nie da sie dopisac do listy
            target = row["target"]
            if target in tracked:
                continue  # juz pobierany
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
            f"Nie znaleziono {links_path}. Uruchom najpierw fetch_raw.py "
            f"(albo link_graph.py --out-dir {out_dir}), zeby zbudowac graf powiazan."
        )

    tracked = load_tracked_channels(channel_files)
    tracked |= load_already_fetched_channels(out_dir)
    logger.info(f"Kanalow juz sledzonych/pobranych: {len(tracked)}")

    rows = discover(links_path, tracked)
    out_path = output or (out_dir / "odkryte_kanaly.csv")
    write_csv(rows, out_path)
    logger.info(f"Znaleziono {len(rows)} nowych kandydatow -> {out_path}")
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
        description="Wykrywa nowe kanaly (niesledzone) na podstawie channel_links.csv",
    )
    p.add_argument("--out-dir", "-o", default="data", metavar="KATALOG",
                    help="Katalog z channel_links.csv (domyslnie: data)")
    p.add_argument(
        "--channels", "-c", required=True, action="append", metavar="PLIK",
        help="Plik z lista juz sledzonych kanalow (ten sam, co dla fetch_raw.py). "
             "Mozna podac kilkukrotnie.",
    )
    p.add_argument("--output", type=Path, default=None,
                    help="Sciezka wyjsciowa (domyslnie: <out-dir>/odkryte_kanaly.csv)")
    args = p.parse_args()

    out_dir = Path(args.out_dir)
    if not out_dir.exists():
        raise SystemExit(f"Katalog nie istnieje: {out_dir}")

    channel_files = [Path(p) for p in args.channels]
    run(out_dir, channel_files, args.output)


if __name__ == "__main__":
    main()
