"""
Shared parts of the extra fetchers (fetch_comments.py, fetch_snapshot.py,
fetch_media.py): channel-list selection, Telethon client, FloodWait
handling.

Channel list:
  --channels FILE            explicit list (as in fetch_raw.py), repeatable
  --lang pl [--min-share X]  all fetched channels of that language from
                             crawl_state.json in --out-dir (e.g. the whole
                             PL layer after a crawl with --focus-lang pl)
  --all-crawl                all fetched channels from crawl_state.json
  --extra FILE               extra channels appended to --lang
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from telethon import TelegramClient

# scripts/ helpers may need the fetch_raw.py entry point in the project root.
_ROOT_DIR = Path(__file__).resolve().parent.parent
if str(_ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(_ROOT_DIR))

from common import DEFAULT_MAX_FLOOD_WAIT, SESSION_NAME, LANG_PATTERNS, load_channels
from fetch_raw import get_session


def add_common_args(p: argparse.ArgumentParser, default_out: str = "data-crawl") -> None:
    p.add_argument("--channels", "-c", action="append", default=[], metavar="FILE",
                   help="File with a channel list (can be given several times)")
    p.add_argument("--lang", choices=sorted(LANG_PATTERNS), default=None,
                   help="Channels of the given language from crawl_state.json in --out-dir")
    p.add_argument("--min-share", type=float, default=0.3, metavar="X",
                   help="Language-share threshold for --lang (default 0.3)")
    p.add_argument("--all-crawl", action="store_true",
                   help="All fetched channels (status done) from crawl_state.json in --out-dir")
    p.add_argument("--extra", action="append", default=[], metavar="FILE",
                   help="Extra channels appended to --lang")
    p.add_argument("--out-dir", "-o", default=default_out, metavar="DIR",
                   help=f"Directory with channel data (default: {default_out})")
    p.add_argument("--session", default=SESSION_NAME, metavar="NAME")
    p.add_argument("--max-flood-wait", type=int, default=DEFAULT_MAX_FLOOD_WAIT, metavar="S",
                   help=f"Abort when FloodWait > S seconds (default {DEFAULT_MAX_FLOOD_WAIT})")


def resolve_channels(args) -> list[str]:
    out_dir = Path(args.out_dir)
    chans: list[str] = []
    if args.channels:
        chans.extend(load_channels([Path(p) for p in args.channels]))
    if args.all_crawl:
        from common import load_state
        for ch, n in sorted(load_state(out_dir)["nodes"].items()):
            if n.get("status") == "done" and ch not in chans:
                chans.append(ch)
    if args.lang:
        from crawl import lang_channels  # imported here: crawl.py is heavy
        for ch in lang_channels(out_dir, args.lang, args.min_share,
                                [Path(p) for p in args.extra]):
            if ch not in chans:
                chans.append(ch)
    return chans


def check_inputs(args, logger) -> bool:
    if not os.getenv("API_ID") or not os.getenv("API_HASH"):
        logger.critical("Missing API_ID or API_HASH in the .env file - aborting.")
        return False
    missing = [p for p in args.channels + args.extra if not Path(p).exists()]
    if missing:
        logger.critical(f"Channel files not found: {missing}")
        return False
    if not args.channels and not args.lang and not args.all_crawl:
        logger.critical("Give --channels FILE, --lang <code> or --all-crawl")
        return False
    return True


def make_client(args) -> TelegramClient:
    session = get_session(args.session)
    return TelegramClient(session, int(os.environ["API_ID"]), os.environ["API_HASH"])
