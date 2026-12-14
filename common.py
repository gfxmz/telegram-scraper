"""
Shared helpers for the Telegram scraper toolkit.
===============================================

Pure standard-library utilities used by both the Telegram-connected
scripts (fetch_raw.py, crawl.py and the fetch_* extras) and the offline
tools (link_graph.py, discover_channels.py, analyze_network.py).  This
module must stay importable WITHOUT telethon, so the offline analysis
tools never require the Telegram library.

Contents:
  - channel-name normalization and plausibility checks,
  - channel-list loading (`--channels` files),
  - date parsing for `--since` / `--until`,
  - JSONL/CSV reading, tail repair and scanning,
  - crawl-state helpers (crawl_state.json),
  - logging setup.

Output-file names (constants): scraper.log, crawl_state.json,
crawl_nodes.csv, crawl_graph.graphml, channel_links.csv,
discovered_channels.csv.
"""

from __future__ import annotations

import csv
import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

SESSION_NAME = "telegram_scraper_session"
LOG_FILE = Path("scraper.log")

# If Telegram asks to wait longer than this many seconds while resolving
# a channel name (contacts.ResolveUsername has a strict daily quota -
# realistic when crawling through hundreds of names), we abort instead
# of sleeping for hours.  See resolve_block.json handling in fetch_raw.py.
DEFAULT_MAX_FLOOD_WAIT = 900

STATE_FILE = "crawl_state.json"
NODES_FILE = "crawl_nodes.csv"
GRAPHML_FILE = "crawl_graph.graphml"
LINKS_FILE = "channel_links.csv"
DISCOVERED_FILE = "discovered_channels.csv"

# The 34 message columns written by fetch_raw.py (SPEC_DATA_FORMAT.md).
COLS = [
    "message_id", "channel_username", "channel_id", "date_utc", "edit_date_utc",
    "fetch_ts_utc", "text_raw", "entities_json", "caption_flag", "grouped_id",
    "reply_to_msg_id", "fwd_from_id", "fwd_from_name", "fwd_original_date_utc",
    "fwd_channel_post_id", "post_author", "via_bot_id", "views", "forwards",
    "reactions_json", "reactions_total", "replies_count", "replies_channel_id",
    "media_type", "media_count", "webpage_url", "webpage_site", "webpage_title",
    "has_video", "pinned", "noforwards", "restriction_reason", "ttl_period", "silent",
]

# A valid Telegram username: letter first, then letters/digits/_, 4-32
# characters (4-character names are collector names), no "__" and no
# trailing "_".
_USERNAME_RE = re.compile(r"^[a-z][a-z0-9_]{3,31}$")


def plausible_channel_name(name: str) -> bool:
    if not _USERNAME_RE.match(name):
        return False
    if name.endswith("_") or "__" in name:
        return False
    if name.endswith("bot"):  # bot usernames MUST end with "bot"
        return False
    return True


def normalize_channel(name: str) -> str:
    """Lower-case canonical username from `@name`, `t.me/name` or `name`."""
    name = name.strip()
    name = name.split("t.me/")[-1] if "t.me/" in name else name
    return name.lstrip("@").rstrip("/").lower()


def parse_date(value: str) -> datetime:
    """'2024-01-01' -> datetime at UTC midnight (argparse type)."""
    try:
        return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise argparse_date_error(value)


def argparse_date_error(value: str):
    import argparse
    return argparse.ArgumentTypeError(
        f"invalid date '{value}', expected YYYY-MM-DD")


def load_channels(paths: list[Path]) -> list[str]:
    """Read channel lists: one channel per line, '#' = comment.
    Formats: `name`, `@name` or `https://t.me/name`.  Duplicates removed
    (first occurrence wins).  Read as utf-8-sig so a BOM from PowerShell
    editors does not corrupt the first name."""
    channels: list[str] = []
    seen: set[str] = set()
    for path in paths:
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if not line.strip() or line.startswith("#"):
                continue
            ch = normalize_channel(line)
            if ch and ch not in seen:
                seen.add(ch)
                channels.append(ch)
    return channels


def iso(dt) -> str | None:
    return dt.astimezone(timezone.utc).isoformat() if dt else None


def load_json(path: Path) -> dict:
    """Load a JSON file, or {} when missing / corrupted."""
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def dump_json(path: Path, obj) -> None:
    """Atomic JSON write: tmp file + replace, so a crash never leaves a
    half-written file behind."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def repair_tail(path: Path) -> None:
    """An interrupted write (Ctrl+C, crash) leaves an unfinished last
    line; appending another line would glue the two into one corrupt
    row.  Truncate the file back to the last complete line."""
    if not path.exists() or path.stat().st_size == 0:
        return
    with path.open("rb+") as f:
        f.seek(-1, os.SEEK_END)
        if f.read(1) == b"\n":
            return
        size = f.seek(0, os.SEEK_END)
        pos = size
        while pos > 0:
            step = min(65536, pos)
            pos -= step
            f.seek(pos)
            chunk = f.read(step)
            nl = chunk.rfind(b"\n")
            if nl != -1:
                f.truncate(pos + nl + 1)
                return
        f.truncate(0)


def scan_jsonl(path: Path) -> dict:
    """Message IDs and date range of the WHOLE file (not just the last
    fetch).  Corrupt lines are skipped."""
    ids: list[int] = []
    dmin = dmax = None
    if path.exists():
        with path.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ids.append(r["message_id"])
                d = r.get("date_utc")
                if d:
                    dmin = d if dmin is None or d < dmin else dmin
                    dmax = d if dmax is None or d > dmax else dmax
    id_range = [min(ids), max(ids)] if ids else [0, 0]
    return {
        "ids": ids,
        "n": len(ids),
        "id_range": id_range,
        "gaps": (id_range[1] - id_range[0] + 1 - len(ids)) if ids else 0,
        "date_min": dmin,
        "date_max": dmax,
    }


def generate_csv(jsonl_path: Path, csv_path: Path, logger: logging.Logger | None = None) -> None:
    """Rewrite <channel>.csv from <channel>.jsonl (QUOTE_ALL, UTF-8 BOM).
    Corrupt lines are skipped with a warning instead of aborting a
    multi-hour run."""
    bad = 0
    with jsonl_path.open(encoding="utf-8") as fin, \
         csv_path.open("w", encoding="utf-8-sig", newline="") as fout:
        w = csv.DictWriter(fout, fieldnames=COLS, quoting=csv.QUOTE_ALL)
        w.writeheader()
        for line in fin:
            line = line.strip()
            if not line:
                continue
            try:
                w.writerow(json.loads(line))
            except (json.JSONDecodeError, ValueError):
                bad += 1
    if bad and logger:
        logger.warning(f"{jsonl_path.name}: skipped {bad} corrupt line(s) while writing CSV")


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def setup_logging(name: str = "scraper") -> logging.Logger:
    # Foreign-language channels -> titles/exceptions may contain characters
    # outside the default Windows console codec (cp1250/cp1252), which can
    # crash the whole process in the middle of a multi-hour fetch.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")

    logger = logging.getLogger(name)
    if logger.handlers:          # avoid duplicate handlers on re-import
        return logger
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
# Language heuristics (crawl "focus" mode, extras channel selection)
# ---------------------------------------------------------------------------

# Post counts as "in language X" when the text contains at least one
# characteristic-script character.  Cheap but good enough to separate
# language layers (e.g. Polish vs Russian) inside one crawl.
LANG_PATTERNS = {
    "pl": re.compile(r"[ąćęłńóśźżĄĆĘŁŃÓŚŹŻ]"),
    "ru": re.compile(r"[а-яёА-ЯЁ]"),
    "uk": re.compile(r"[іїєґІЇЄҐ]"),
}


# ---------------------------------------------------------------------------
# Crawl state (crawl_state.json) - shared with the offline tools
# ---------------------------------------------------------------------------

def load_state(out_dir: Path) -> dict:
    path = out_dir / STATE_FILE
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"nodes": {}, "expanded_levels": []}


def save_state(out_dir: Path, state: dict) -> None:
    path = out_dir / STATE_FILE
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# Node statuses treated as "fetched" (targets of --refresh).
FETCHED_STATUSES = ("done", "restricted", "empty")


def status_for_fetched(out_dir: Path, channel: str, n_total: int) -> str:
    """A channel fetched without errors but with zero messages is NOT
    "done": either Telegram blocks it for the fetching account's country
    (e.g. rt_russian in the EU - restriction_reason in _meta.json), or it
    is empty.  Such channels have only incoming edges, so they can never
    become candidate sources and must be flagged in data-quality reports."""
    if n_total:
        return "done"
    meta_path = out_dir / f"{channel}_meta.json"
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if meta.get("restricted") or meta.get("restriction_reason"):
                return "restricted"
        except json.JSONDecodeError:
            pass
    return "empty"


def migrate_statuses(out_dir: Path, state: dict) -> list[str]:
    """Fix state written by earlier versions: 'done' with 0 messages."""
    changed = []
    for ch, n in state["nodes"].items():
        if n.get("status") == "done" and not n.get("n_messages"):
            new = status_for_fetched(out_dir, ch, 0)
            if new != "done":
                n["status"] = new
                changed.append(f"{ch}->{new}")
    return changed
