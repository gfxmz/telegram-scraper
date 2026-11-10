"""
Pobieranie surowych danych z kanalow Telegram wg SPEC_POBIERANIA.md.
=====================================================================
Zasada nadrzedna ze specyfikacji: pobieranie nie przetwarza. Tekst i
wszystkie pola zapisywane sa dokladnie tak, jak zwraca Telethon.

Uzycie:
    python fetch_raw.py --channels channels-ru.txt
    python fetch_raw.py --channels channels-pl.txt --out-dir data
    python fetch_raw.py --channels channels-ru.txt --channels channels-pl.txt

Dla kazdego kanalu z pliku/plikow podanych parametrem --channels tworzy
w katalogu wyjsciowym (--out-dir, domyslnie "data") cztery pliki
nazwane nazwa kanalu:
  <channel>.jsonl        zbior podstawowy, 34 pola na wiadomosc
  <channel>.csv          pochodna CSV (QUOTE_ALL, UTF-8 z BOM)
  <channel>_meta.json    metadane kanalu w momencie pobrania
  <channel>_log.json     parametry i wynik sesji pobierania

Po przetworzeniu wszystkich kanalow z listy skrypt przelicza tez graf
powiazan miedzy WSZYSTKIMI kanalami obecnymi w out_dir (nie tylko z
biezacego uruchomienia):
  channel_links.csv      krawedzie source->target z podzialem na
                          mention/forward, z wagami — patrz link_graph.py.
                          Mozna go tez przeliczyc osobno, bez pobierania:
                          `python link_graph.py --out-dir data`
  odkryte_kanaly.csv     kanaly wspominane/przekazywane, ale jeszcze
                          niesledzone (nie ma ich na liscie --channels) —
                          kandydaci do rozszerzenia korpusu. Patrz
                          discover_channels.py. Mozna go tez przeliczyc
                          osobno: `python discover_channels.py --out-dir data
                          --channels channels/channels-pl.txt`

Wznawianie: jesli <channel>.jsonl juz istnieje, skrypt dopisuje tylko
wiadomosci nowsze niz najwyzsze zapisane message_id (wygodne przy
duzych kanalach, gdzie pobranie trwa godzinami — patrz punkt 7 spec).
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import os
import platform
import sys
from datetime import datetime, timezone
from pathlib import Path

import telethon
from dotenv import load_dotenv
from telethon import TelegramClient, errors
from telethon.sessions import StringSession

from link_graph import build_link_graph
from discover_channels import run as discover_channels_run
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.types import (
    Message,
    MessageMediaPhoto, MessageMediaDocument, MessageMediaWebPage, MessageMediaPoll,
    DocumentAttributeVideo,
)
from tqdm import tqdm

SESSION_NAME = "telegram_scraper_session"
LOG_FILE = Path("fetch_raw.log")

COLS = [
    "message_id", "channel_username", "channel_id", "date_utc", "edit_date_utc",
    "fetch_ts_utc", "text_raw", "entities_json", "caption_flag", "grouped_id",
    "reply_to_msg_id", "fwd_from_id", "fwd_from_name", "fwd_original_date_utc",
    "fwd_channel_post_id", "post_author", "via_bot_id", "views", "forwards",
    "reactions_json", "reactions_total", "replies_count", "replies_channel_id",
    "media_type", "media_count", "webpage_url", "webpage_site", "webpage_title",
    "has_video", "pinned", "noforwards", "restriction_reason", "ttl_period", "silent",
]


# ---------------------------------------------------------------------------
# Logowanie
# ---------------------------------------------------------------------------

def setup_logging() -> logging.Logger:
    # Kanaly obcojezyczne -> tytuly/wyjatki moga zawierac znaki spoza
    # domyslnego kodeka konsoli Windows (cp1250/cp1252), co potrafi
    # wywalic caly proces w polowie wielogodzinnego pobierania.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")

    logger = logging.getLogger("fetch_raw")
    logger.setLevel(logging.DEBUG)
    fmt = logging.Formatter("%(asctime)s  %(levelname)-8s  %(message)s")

    fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)

    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.INFO)
    ch.setFormatter(fmt)

    logger.addHandler(fh)
    logger.addHandler(ch)
    return logger


# ---------------------------------------------------------------------------
# Serializacja pol (zgodnie ze SPEC_POBIERANIA.md par. 7)
# ---------------------------------------------------------------------------

def iso(dt) -> str | None:
    return dt.astimezone(timezone.utc).isoformat() if dt else None


def ser_entities(ents) -> str | None:
    """Zachowaj offsety w UTF-16 tak, jak zwraca API. Nie przeliczaj."""
    if not ents:
        return None
    out = []
    for e in ents:
        item = {"type": type(e).__name__, "offset": e.offset, "length": e.length}
        for attr in ("url", "language", "document_id", "user_id"):
            if hasattr(e, attr):
                item[attr] = getattr(e, attr)
        out.append(item)
    return json.dumps(out, ensure_ascii=False)


def ser_reactions(reactions) -> tuple[str | None, int]:
    if not reactions or not getattr(reactions, "results", None):
        return None, 0
    out, total = [], 0
    for r in reactions.results:
        rt = r.reaction
        item = {"count": r.count}
        if hasattr(rt, "emoticon"):
            item["emoticon"] = rt.emoticon
        if hasattr(rt, "document_id"):
            item["custom_emoji_id"] = rt.document_id
        out.append(item)
        total += r.count
    return json.dumps(out, ensure_ascii=False), total


def media_info(msg: Message) -> dict:
    m = msg.media
    info = {"media_type": None, "webpage_url": None, "webpage_site": None,
             "webpage_title": None, "has_video": False}
    if m is None:
        return info
    if isinstance(m, MessageMediaPhoto):
        info["media_type"] = "photo"
    elif isinstance(m, MessageMediaDocument):
        info["media_type"] = "document"
        doc = getattr(m, "document", None)
        if doc and any(isinstance(a, DocumentAttributeVideo) for a in doc.attributes):
            info["media_type"] = "video"
            info["has_video"] = True
    elif isinstance(m, MessageMediaWebPage):
        info["media_type"] = "webpage"
        wp = getattr(m, "webpage", None)
        if wp is not None:
            info["webpage_url"] = getattr(wp, "url", None)
            info["webpage_site"] = getattr(wp, "site_name", None)
            info["webpage_title"] = getattr(wp, "title", None)
    elif isinstance(m, MessageMediaPoll):
        info["media_type"] = "poll"
    else:
        info["media_type"] = type(m).__name__
    return info


def row_from(msg: Message, channel_username: str, channel_id: int, fetch_ts: str) -> dict:
    ents = ser_entities(msg.entities)
    reactions_json, reactions_total = ser_reactions(getattr(msg, "reactions", None))
    fwd = getattr(msg, "fwd_from", None)
    rep = getattr(msg, "replies", None)
    mi = media_info(msg)
    return {
        "message_id": msg.id,
        "channel_username": channel_username,
        "channel_id": channel_id,
        "date_utc": iso(msg.date),
        "edit_date_utc": iso(getattr(msg, "edit_date", None)),
        "fetch_ts_utc": fetch_ts,
        # KLUCZOWE: msg.message to surowy tekst z pelna interpunkcja.
        # Nie uzywaj msg.text (dokleja skladnie markdown), nie stosuj strip(),
        # nie usuwaj znakow nowej linii ani podwojnych spacji.
        "text_raw": msg.message or "",
        "entities_json": ents,
        "caption_flag": bool(msg.media is not None and msg.message),
        "grouped_id": getattr(msg, "grouped_id", None),
        "reply_to_msg_id": getattr(getattr(msg, "reply_to", None), "reply_to_msg_id", None),
        "fwd_from_id": getattr(getattr(fwd, "from_id", None), "channel_id", None) if fwd else None,
        "fwd_from_name": getattr(fwd, "from_name", None) if fwd else None,
        "fwd_original_date_utc": iso(getattr(fwd, "date", None)) if fwd else None,
        "fwd_channel_post_id": getattr(fwd, "channel_post", None) if fwd else None,
        "post_author": getattr(msg, "post_author", None),
        "via_bot_id": getattr(msg, "via_bot_id", None),
        "views": getattr(msg, "views", None),
        "forwards": getattr(msg, "forwards", None),
        "reactions_json": reactions_json,
        "reactions_total": reactions_total,
        "replies_count": getattr(rep, "replies", None) if rep else None,
        "replies_channel_id": getattr(rep, "channel_id", None) if rep else None,
        "media_type": mi["media_type"],
        "media_count": 1 if msg.media else 0,
        "webpage_url": mi["webpage_url"],
        "webpage_site": mi["webpage_site"],
        "webpage_title": mi["webpage_title"],
        "has_video": mi["has_video"],
        "pinned": bool(getattr(msg, "pinned", False)),
        "noforwards": bool(getattr(msg, "noforwards", False)),
        "restriction_reason": json.dumps(
            [r.reason for r in (msg.restriction_reason or [])], ensure_ascii=False
        ) if getattr(msg, "restriction_reason", None) else None,
        "ttl_period": getattr(msg, "ttl_period", None),
        "silent": bool(getattr(msg, "silent", False)),
    }


def generate_csv(jsonl_path: Path, csv_path: Path) -> None:
    with jsonl_path.open(encoding="utf-8") as fin, \
         csv_path.open("w", encoding="utf-8-sig", newline="") as fout:
        w = csv.DictWriter(fout, fieldnames=COLS, quoting=csv.QUOTE_ALL)
        w.writeheader()
        for line in fin:
            line = line.strip()
            if line:
                w.writerow(json.loads(line))


# ---------------------------------------------------------------------------
# Pobieranie jednego kanalu
# ---------------------------------------------------------------------------

async def fetch_channel(
    client: TelegramClient, channel: str, out_dir: Path, logger: logging.Logger,
    limit: int | None = None,
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = out_dir / f"{channel}.jsonl"
    meta_path = out_dir / f"{channel}_meta.json"
    log_path = out_dir / f"{channel}_log.json"
    csv_path = out_dir / f"{channel}.csv"

    # Wznawianie: znajdz najwyzsze juz zapisane message_id.
    resume_from_id = 0
    if jsonl_path.exists():
        with jsonl_path.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                resume_from_id = max(resume_from_id, json.loads(line)["message_id"])
    if resume_from_id:
        logger.info(f"[{channel}] wznawiam od message_id > {resume_from_id}")

    try:
        entity = await client.get_entity(channel)
        full = await client(GetFullChannelRequest(entity))
    except (errors.ChannelPrivateError, errors.ChannelInvalidError, ValueError) as e:
        logger.error(f"[{channel}] kanal niedostepny: {e}")
        return

    fetch_ts = datetime.now(timezone.utc).isoformat()
    username = getattr(entity, "username", None) or channel
    meta = {
        "channel_id": entity.id,
        "username": username,
        "title": entity.title,
        "about": full.full_chat.about,
        "participants_count": full.full_chat.participants_count,
        "created_date": iso(getattr(entity, "date", None)),
        "linked_chat_id": full.full_chat.linked_chat_id,
        "verified": bool(getattr(entity, "verified", False)),
        "restricted": bool(getattr(entity, "restricted", False)),
        "restriction_reason": [
            {"platform": r.platform, "reason": r.reason, "text": r.text}
            for r in (getattr(entity, "restriction_reason", None) or [])
        ],
        "fetch_ts_utc": fetch_ts,
        "fetch_range_from": None,
        "fetch_range_to": None,
    }

    fetch_started = datetime.now(timezone.utc).isoformat()
    errors_list: list[str] = []
    flood_wait_events = 0
    n_new = 0
    min_date_seen = None
    max_date_seen = None
    max_id_seen = resume_from_id

    mode = "a" if resume_from_id else "w"
    limit_reached = False
    with jsonl_path.open(mode, encoding="utf-8") as f:
        pbar = tqdm(desc=channel, unit=" wiad", dynamic_ncols=True)
        min_id_for_iter = resume_from_id
        while True:
            try:
                async for msg in client.iter_messages(entity, reverse=True, min_id=min_id_for_iter):
                    if not isinstance(msg, Message):
                        continue  # pomija MessageService (zdarzenia kanalu, nie posty)
                    row = row_from(msg, username, entity.id, fetch_ts)
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
                    n_new += 1
                    max_id_seen = max(max_id_seen, msg.id)
                    if msg.date:
                        if min_date_seen is None:
                            min_date_seen = msg.date
                        max_date_seen = msg.date
                    pbar.update(1)
                    if limit is not None and n_new >= limit:
                        limit_reached = True
                        break  # tylko wewnetrzna petla async for
                break  # pelna historia pobrana bez przerwania (albo limit)
            except errors.FloodWaitError as e:
                flood_wait_events += 1
                logger.warning(f"[{channel}] FloodWait — czekam {e.seconds}s")
                errors_list.append(f"FloodWaitError({e.seconds}s) @ id>{max_id_seen}")
                await asyncio.sleep(e.seconds + 1)
                min_id_for_iter = max_id_seen  # wznow od ostatniej zapisanej wiadomosci
                continue
            except (errors.ChannelPrivateError, errors.ChannelInvalidError) as e:
                logger.error(f"[{channel}] przerwano: {e}")
                errors_list.append(str(e))
                break
        pbar.close()

    fetch_finished = datetime.now(timezone.utc).isoformat()

    if min_date_seen:
        meta["fetch_range_from"] = iso(min_date_seen)
    if max_date_seen:
        meta["fetch_range_to"] = iso(max_date_seen)
    with meta_path.open("w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)

    # Statystyki pokrycia liczone na calym pliku (stare + nowe wiadomosci).
    ids = []
    with jsonl_path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                ids.append(json.loads(line)["message_id"])
    id_range = [min(ids), max(ids)] if ids else [0, 0]
    gaps = (id_range[1] - id_range[0] + 1 - len(ids)) if ids else 0

    fetch_log = {
        "fetch_started_utc": fetch_started,
        "fetch_finished_utc": fetch_finished,
        "library": "telethon",
        "library_version": telethon.__version__,
        "python_version": platform.python_version(),
        "n_messages_fetched": n_new,
        "n_messages_total": len(ids),
        "id_range": id_range,
        "gaps_count": gaps,
        "errors": errors_list,
        "flood_wait_events": flood_wait_events,
        # Jesli podano --limit i zostal osiagniety, pobranie NIE jest
        # pelne (celowo) - nie mylic z bledem/przerwaniem. Kolejne
        # uruchomienie bez --limit dokonczy historie od tego miejsca
        # (wznawianie po message_id, patrz resume_from_id).
        "requested_limit": limit,
        "limit_reached": limit_reached,
    }
    with log_path.open("w", encoding="utf-8") as f:
        json.dump(fetch_log, f, ensure_ascii=False, indent=2)

    generate_csv(jsonl_path, csv_path)
    limit_note = " (LIMIT — pobranie czesciowe, celowo)" if limit_reached else ""
    logger.info(
        f"[{channel}] gotowe: +{n_new} nowych, {len(ids)} razem, "
        f"luki={gaps}, flood_wait={flood_wait_events}{limit_note} -> {out_dir}"
    )


# ---------------------------------------------------------------------------
# Wczytywanie listy kanalow
# ---------------------------------------------------------------------------

def normalize_channel(line: str) -> str:
    line = line.strip()
    line = line.split("t.me/")[-1] if "t.me/" in line else line
    return line.lstrip("@").rstrip("/").lower()


def load_channels(paths: list[Path]) -> list[str]:
    channels: list[str] = []
    seen: set[str] = set()
    for path in paths:
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.startswith("#"):
                continue
            ch = normalize_channel(line)
            if ch and ch not in seen:
                seen.add(ch)
                channels.append(ch)
    return channels


# ---------------------------------------------------------------------------
# Sesja Telethon: plik *.session (domyslnie) albo przenosna StringSession
# z .env (TG_SESSION_STRING) - patrz login_once.py. Przydatne, gdy na
# docelowej maszynie (np. VPS) kod aktywacyjny Telegrama nie dochodzi.
# ---------------------------------------------------------------------------

def get_session(session_name: str) -> str | StringSession:
    session_string = os.getenv("TG_SESSION_STRING")
    if session_string:
        return StringSession(session_string)
    return session_name


# ---------------------------------------------------------------------------
# Glowna funkcja
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Pobieranie surowych danych z kanalow Telegram wg SPEC_POBIERANIA.md",
    )
    p.add_argument(
        "--channels", "-c", required=True, action="append", metavar="PLIK",
        help="Plik z lista kanalow (jeden kanal/wiersz; @nazwa, nazwa lub t.me/nazwa). "
             "Mozna podac kilka razy, aby polaczyc kilka plikow.",
    )
    p.add_argument(
        "--out-dir", "-o", default="data", metavar="KATALOG",
        help="Katalog na pliki wynikowe (domyslnie: data)",
    )
    p.add_argument(
        "--session", default=SESSION_NAME, metavar="NAZWA",
        help=f"Nazwa pliku sesji Telethon (domyslnie: {SESSION_NAME})",
    )
    p.add_argument(
        "--limit", "-n", type=int, default=None, metavar="N",
        help="Pobierz maksymalnie N nowych wiadomosci na kanal (przydatne do "
             "szybkiego sprawdzenia, czy wszystko dziala). Domyslnie: bez limitu "
             "— pelna historia. Kolejne uruchomienie bez --limit dokonczy "
             "pobieranie od miejsca, w ktorym limit zostal osiagniety.",
    )
    return p.parse_args()


async def main() -> None:
    load_dotenv()
    logger = setup_logging()
    args = parse_args()

    api_id_raw = os.getenv("API_ID")
    api_hash = os.getenv("API_HASH")
    if not api_id_raw or not api_hash:
        logger.critical("Brak API_ID lub API_HASH w pliku .env — przerywam.")
        return
    api_id = int(api_id_raw)

    channel_files = [Path(p) for p in args.channels]
    missing = [str(p) for p in channel_files if not p.exists()]
    if missing:
        logger.critical(f"Nie znaleziono plikow z kanalami: {missing}")
        return

    channels = load_channels(channel_files)
    logger.info(f"Wczytano {len(channels)} kanalow z {[str(p) for p in channel_files]}: {channels}")

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.limit is not None:
        logger.info(f"Tryb testowy: limit {args.limit} wiadomosci/kanal")

    session = get_session(args.session)
    if isinstance(session, StringSession):
        logger.info("Uzywam TG_SESSION_STRING z .env (StringSession) - bez logowania telefonem")

    async with TelegramClient(session, api_id, api_hash) as client:
        for ch in channels:
            await fetch_channel(client, ch, out_dir, logger, limit=args.limit)

    logger.info("Wszystkie kanaly przetworzone.")

    # Graf powiazan (mentions + forwardy) jest przeliczany od nowa na
    # podstawie CALEGO out_dir (nie tylko kanalow z tego uruchomienia) -
    # tak samo jak _meta.json/_log.json/.csv, zeby zawsze odzwierciedlal
    # aktualny stan danych. Patrz link_graph.py.
    logger.info("Buduje graf powiazan miedzy kanalami...")
    links_path = build_link_graph(out_dir)
    logger.info(f"Graf powiazan zapisany: {links_path}")

    # Nowe kanaly (wspominane/przekazywane, ale jeszcze niesledzone) -
    # kandydaci do rozszerzenia listy --channels. Patrz discover_channels.py.
    logger.info("Szukam nowo odkrytych kanalow...")
    discovered_path = discover_channels_run(out_dir, channel_files)
    logger.info(f"Lista odkrytych kanalow zapisana: {discovered_path}")


if __name__ == "__main__":
    asyncio.run(main())
