"""
Budowa grafu powiazan miedzy kanalami Telegram na podstawie danych
zebranych przez fetch_raw.py (SPEC_POBIERANIA.md).
=====================================================================

Dwa niezalezne zrodla krawedzi, zapisywane z oddzielnym `link_type`:

  mention  - kanal A wspomina/linkuje kanal B w tresci posta
             (entities_json: MessageEntityMention, MessageEntityUrl,
             MessageEntityTextUrl wskazujace na t.me/<kanal>)
  forward  - kanal A przekazuje (forward) post pochodzacy z kanalu B
             (fwd_from_id / fwd_from_name)

Rozroznienie jest celowe: forward to jednoznaczny dowod przeplywu
tresci (amplifikacja), mention to slabszy sygnal, ktory moze byc
odniesieniem, cytowaniem albo polemika. Zlanie ich w jedna wage
zatarloby te roznice.

Modul jest samodzielny (brak zaleznosci od telethona) - dziala na
plikach *.jsonl juz obecnych w katalogu wyjsciowym, wiec mozna go
uruchomic zarowno automatycznie po kazdym fetch_raw.py, jak i osobno,
w dowolnym momencie, na tym co juz jest pobrane:

    python link_graph.py --out-dir data

Wynik: <out-dir>/channel_links.csv - lista krawedzi (edge list) pod
networkx / Gephi / d3, agregowana z calego katalogu (nie tylko z
kanalow przetworzonych w biezacym uruchomieniu), zeby wagi byly zawsze
spojne z aktualnym stanem *.jsonl. Zgodnie z konwencja pozostalych
plikow pochodnych w projekcie (_meta.json, _log.json, .csv), plik jest
generowany od nowa przy kazdym uruchomieniu.

Kolumny channel_links.csv:
  source              - kanal zrodlowy (ten, ktory linkuje/przekazuje)
  target               - kanal docelowy (ten, do ktorego prowadzi link)
  link_type            - "mention" | "forward"
  weight                - liczba wystapien tej pary (source, target, type)
  target_resolved       - czy target to potwierdzona nazwa kanalu (True),
                           czy identyfikator zastepczy: "id:<channel_id>"
                           / "name:<fwd_from_name>" (False) - patrz nizej
  first_seen_utc         - data najwczesniejszego posta z ta krawedzia
  last_seen_utc          - data najpozniejszego posta z ta krawedzia
  source_channel_count   - z ilu roznych postow zrodlowych krawedz pochodzi
                            (== weight dla mention/forward liczonych 1x/post,
                            patrz uwaga w extract_links_from_row)

Uwaga o rozwiazywalnosci celu (target_resolved):
  - mention: target to nazwa kanalu wyciagnieta wprost z tekstu/URL,
    wiec zawsze "resolved" (chyba ze link prowadzi do prywatnego
    zaproszenia joinchat/+... - wtedy pomijamy, bo nie ma tam nazwy).
  - forward: jesli fwd_from_id znajduje sie w mapie zbudowanej z
    *_meta.json innych juz pobranych kanalow, target to jego username
    (resolved=True). Jesli nie - kanal zrodlowy forwardu nie jest (
    jeszcze) w naszym korpusie, wiec target to trwaly zastepczy
    identyfikator "id:<channel_id>" (resolved=False). channel_id jest
    stabilny w czasie, wiec te krawedzie mozna pozniej doszyc po
    dopisaniu brakujacego kanalu do listy pobierania - nie trzeba nic
    przeliczac wstecz. Gdy nawet fwd_from_id jest niedostepne (bardzo
    stare/ograniczone posty), fallback to "name:<fwd_from_name>".
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import re
import sys
from pathlib import Path

logger = logging.getLogger("link_graph")

# ---------------------------------------------------------------------------
# Pomocnicze: normalizacja nazwy kanalu (kopia z fetch_raw.py - modul ma byc
# uzywalny bez importu telethona/reszty skryptu).
# ---------------------------------------------------------------------------

def normalize_channel(name: str) -> str:
    name = name.strip()
    name = name.split("t.me/")[-1] if "t.me/" in name else name
    return name.lstrip("@").rstrip("/").lower()


# Sciezki t.me ktore NIE sa nazwa kanalu (linki systemowe / prywatne
# zaproszenia bez mozliwosci odzyskania nazwy).
_TME_NON_CHANNEL_PREFIXES = {"joinchat", "s", "c", "iv", "addstickers", "addemoji",
                              "addtheme", "share", "proxy", "socks", "bg", "login"}

_TME_URL_RE = re.compile(
    r"(?:https?://)?t\.me/(?:s/)?([A-Za-z0-9_+][A-Za-z0-9_]*)", re.IGNORECASE
)


def extract_channel_from_url(text: str) -> str | None:
    """Wyciaga nazwe kanalu z linku t.me/... . Zwraca None dla linkow
    prywatnych/systemowych (joinchat, +invite, c/<id>/... itd.), bo tam
    nie ma nazwy do odzyskania."""
    if not text:
        return None
    m = _TME_URL_RE.search(text)
    if not m:
        return None
    first_segment = m.group(1)
    if first_segment.startswith("+"):
        return None  # zaproszenie prywatne, np. t.me/+AbCdEf
    if first_segment.lower() in _TME_NON_CHANNEL_PREFIXES:
        return None
    return normalize_channel(first_segment)


def utf16_slice(text: str, offset: int, length: int) -> str:
    """Wycina fragment tekstu wg offsetu/dlugosci w jednostkach UTF-16,
    dokladnie tak jak liczy je Telegram API (offsety z entities_json sa
    zapisane bez przeliczania - patrz SPEC_POBIERANIA.md par. 3.2)."""
    if not text:
        return ""
    encoded = text.encode("utf-16-le")
    start, end = offset * 2, (offset + length) * 2
    return encoded[start:end].decode("utf-16-le", errors="replace")


# ---------------------------------------------------------------------------
# Mapa channel_id -> username, budowana z *_meta.json w calym out_dir.
# Potrzebna do rozwiazywania fwd_from_id na nazwe kanalu.
# ---------------------------------------------------------------------------

def build_channel_id_map(out_dir: Path) -> dict[int, str]:
    id_map: dict[int, str] = {}
    for meta_path in out_dir.glob("*_meta.json"):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as e:
            logger.warning(f"Nie mozna odczytac {meta_path}: {e}")
            continue
        cid = meta.get("channel_id")
        uname = meta.get("username")
        if cid is not None and uname:
            id_map[int(cid)] = normalize_channel(uname)
    return id_map


# ---------------------------------------------------------------------------
# Ekstrakcja krawedzi z pojedynczej wiadomosci (wiersza jsonl)
# ---------------------------------------------------------------------------

def extract_links_from_row(
    row: dict, channel_id_to_username: dict[int, str]
) -> list[tuple[str, str, bool]]:
    """Zwraca liste (target, link_type, target_resolved) dla jednej
    wiadomosci. Moze zwrocic wiele mention'ow (kilka linkow w jednym
    poscie) i co najwyzej jeden forward (post ma najwyzej jedno zrodlo
    przekazania)."""
    edges: list[tuple[str, str, bool]] = []
    source = row.get("channel_username")
    text = row.get("text_raw") or ""

    # --- mentions / linki w tresci (entities_json) ---
    ents_raw = row.get("entities_json")
    if ents_raw:
        try:
            ents = json.loads(ents_raw)
        except json.JSONDecodeError:
            ents = []
        seen_in_this_message: set[str] = set()  # nie duplikuj tej samej
        # krawedzi kilka razy w obrebie jednego posta (np. ta sama nazwa
        # kanalu wspomniana i jako @mention, i jako URL nizej w tekscie)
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
            # MessageEntityMentionName celowo pominiete: to wzmianka
            # uzytkownika po user_id, nie kanalu.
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
# Budowa pelnego grafu z calego out_dir
# ---------------------------------------------------------------------------

def build_link_graph(out_dir: Path) -> Path:
    id_map = build_channel_id_map(out_dir)
    logger.info(f"Zmapowano {len(id_map)} kanalow (channel_id -> username) z *_meta.json")

    # klucz: (source, target, link_type) -> stats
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
                n_messages += 1
                date_utc = row.get("date_utc")
                for target, link_type, resolved in extract_links_from_row(row, id_map):
                    source = row.get("channel_username")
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

    out_path = out_dir / "channel_links.csv"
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

    logger.info(
        f"channel_links.csv: {len(edges)} krawedzi z {n_messages} wiadomosci "
        f"w {n_files} plikach *.jsonl -> {out_path}"
    )
    return out_path


# ---------------------------------------------------------------------------
# CLI - do uruchomienia osobno, bez fetch_raw.py / telethona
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
        description="Buduje graf powiazan (mentions + forwardy) z danych pobranych przez fetch_raw.py",
    )
    p.add_argument("--out-dir", "-o", default="data", metavar="KATALOG",
                    help="Katalog z plikami *.jsonl / *_meta.json (domyslnie: data)")
    args = p.parse_args()

    out_dir = Path(args.out_dir)
    if not out_dir.exists():
        logger.critical(f"Katalog nie istnieje: {out_dir}")
        sys.exit(1)

    build_link_graph(out_dir)


if __name__ == "__main__":
    main()
