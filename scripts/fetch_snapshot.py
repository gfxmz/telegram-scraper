"""
Metric snapshots and change detection: views, reactions, edits, deletions.
==========================================================================
Why:
  - views/reactions stored in <channel>.jsonl are a snapshot from the
    moment of fetching; for posts from recent days they are immature.  A
    second snapshot gives the growth curve and matured values for
    resonance analysis;
  - posts DELETED after the first fetch: the ID is in <channel>.jsonl
    but is no longer in the channel (narrative management: what
    disappears, and when);
  - posts EDITED after the first fetch: a changed edit_date or text (the
    original text stays in <channel>.jsonl - it is never overwritten).

Saved to <out-dir>/snapshots/ (link_graph.py does not read it):
  <channel>_<YYYYMMDD>.jsonl          full rows (34 fields) from today's read
  <channel>_<YYYYMMDD>_changes.csv    message_id, date_utc, change (deleted |
                                      edited | text_changed), old/new edit_date
  <channel>_<YYYYMMDD>_log.json       window, counts, errors

Window: --days N (the last N days; default 60), --since YYYY-MM-DD
optionally with --until YYYY-MM-DD, or --all (the channel's whole
history; for large channels this takes hours - recommended for smaller
layers only).

Usage:
  python fetch_snapshot.py --lang pl --all
  python fetch_snapshot.py --channels channels/start.txt --days 30
Same-day resuming: appends from the last saved ID.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from telethon import errors
from telethon.tl.types import Message
from tqdm import tqdm

# fetch_raw.py and the shared modules live one and two levels up.
_ROOT_DIR = Path(__file__).resolve().parent.parent
for _p in (str(_ROOT_DIR / "scripts"), str(_ROOT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from common import iso, parse_date, repair_tail, scan_jsonl, setup_logging
from extras_common import add_common_args, check_inputs, make_client, resolve_channels
from fetch_raw import (
    FloodStop, ResolveBlocked, log_resolve_blocked, raw_username, resolve_entity, row_from,
)


def _h(text: str | None) -> str:
    return hashlib.sha1((text or "").encode("utf-8")).hexdigest()


def stored_index(path: Path, since_iso: str | None, until_iso: str | None) -> dict[int, tuple]:
    """message_id -> (date_utc, edit_date_utc, text hash) from the
    original fetch, within the window."""
    idx = {}
    with path.open(encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            d = r.get("date_utc") or ""
            if since_iso and d < since_iso:
                continue
            if until_iso and d >= until_iso:
                continue
            idx[r["message_id"]] = (d, r.get("edit_date_utc"), _h(r.get("text_raw")))
    return idx


def recent_snapshots(sdir: Path, channel: str, label: str, oldest: str) -> tuple[list[dict], str | None]:
    """(logs of completed snapshots since day `oldest`, the date of an
    unfinished snapshot with the same window - to be finished)."""
    pat = re.compile(re.escape(channel) + r"_(\d{8})(_\w+)?\.jsonl")
    done, unfinished = [], None
    for p in sorted(sdir.glob(f"{channel}_*.jsonl")):
        m = pat.fullmatch(p.name)
        if not m or m.group(1) < oldest:
            continue
        log = p.with_name(p.stem + "_log.json")
        if log.exists():
            done.append(json.loads(log.read_text(encoding="utf-8")))
        elif (m.group(2) or "") == label:
            unfinished = m.group(1)
    return done, unfinished


async def snapshot_channel(client, channel: str, out_dir: Path, logger, days: int | None,
                           max_flood_wait: int, stamp: str,
                           since: datetime | None = None, until: datetime | None = None,
                           max_age_days: int = 0) -> dict:
    res = {"status": "ok", "flood_wait_seconds": None}
    src = out_dir / f"{channel}.jsonl"
    if not src.exists():
        res["status"] = "missing"
        return res
    sdir = out_dir / "snapshots"
    sdir.mkdir(parents=True, exist_ok=True)
    # Window in the name: a 60-day snapshot must not overwrite a full one
    # from the same day.
    if since:
        label = f"_since{since:%Y%m%d}" + (f"_until{until:%Y%m%d}" if until else "")
    else:
        label = f"_{days}d" if days else ""
    if max_age_days:
        oldest = (datetime.strptime(stamp, "%Y%m%d") - timedelta(days=max_age_days)).strftime("%Y%m%d")
        need = since or (datetime.now(timezone.utc) - timedelta(days=days) if days else None)
        done, unfinished = recent_snapshots(sdir, channel, label, oldest)
        if any(d["since"] is None or (need and d["since"] <= need.isoformat()) for d in done):
            logger.info(f"[{channel}] a snapshot from the last {max_age_days} days already exists - skipping")
            res["status"] = "skipped"
            return res
        stamp = unfinished or stamp
    stamp += label
    snap = sdir / f"{channel}_{stamp}.jsonl"
    changes_path = sdir / f"{channel}_{stamp}_changes.csv"
    log_path = sdir / f"{channel}_{stamp}_log.json"

    try:
        entity = await resolve_entity(client, channel, out_dir, logger, max_flood_wait)
    except ResolveBlocked as e:
        return {"status": "resolve_blocked", "flood_wait_seconds": e.seconds}
    except FloodStop as e:
        res.update(status="flood_stop", flood_wait_seconds=e.seconds)
        return res
    except (ValueError, TypeError, errors.RPCError) as e:
        logger.error(f"[{channel}] snapshot: channel unavailable: {e}")
        res["status"] = "unavailable"
        return res

    if since is None and days:
        since = datetime.now(timezone.utc) - timedelta(days=days)
    stored = scan_jsonl(src)
    # Lower bound: from the date (--days / --since) or from the oldest
    # fetched message.
    since_iso = since.isoformat() if since else None
    until_iso = (until + timedelta(days=1)).isoformat() if until else None
    repair_tail(snap)
    resume_id = scan_jsonl(snap)["id_range"][1]
    username = raw_username(entity) or channel
    fetch_ts = datetime.now(timezone.utc).isoformat()
    errors_list: list[str] = []
    until_excl = (until + timedelta(days=1)) if until else None

    with snap.open("a", encoding="utf-8") as f:
        pbar = tqdm(desc=f"{channel} (snapshot)", unit=" msg", dynamic_ncols=True)
        min_id = resume_id or (0 if since else max(stored["id_range"][0] - 1, 0))
        while True:
            try:
                kw = {"reverse": True, "min_id": min_id}
                if since is not None and not min_id:
                    kw["offset_date"] = since
                stop = False
                async for msg in client.iter_messages(entity, **kw):
                    if until_excl and msg.date and msg.date >= until_excl:
                        stop = True
                        break
                    if not isinstance(msg, Message):
                        continue
                    f.write(json.dumps(row_from(msg, username, entity.id, fetch_ts),
                                       ensure_ascii=False) + "\n")
                    min_id = msg.id
                    pbar.update(1)
                break
            except errors.FloodWaitError as e:
                if e.seconds > max_flood_wait:
                    res.update(status="flood_stop", flood_wait_seconds=e.seconds)
                    break
                errors_list.append(f"FloodWaitError({e.seconds}s)")
                await asyncio.sleep(e.seconds + 1)
            except (errors.ChannelPrivateError, errors.ChannelInvalidError) as e:
                errors_list.append(str(e))
                res["status"] = "unavailable"
                break
        pbar.close()
    if res["status"] != "ok":
        return res

    # --- comparison with the original fetch ---
    old = stored_index(src, since_iso, until_iso)
    new: dict[int, tuple] = {}
    with snap.open(encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            new[r["message_id"]] = (r.get("date_utc"), r.get("edit_date_utc"), _h(r.get("text_raw")))
    # A deletion can only be established below the highest ID of the
    # original fetch.
    max_old = max(old) if old else 0
    changes = []
    for mid, (d, ed, th) in sorted(old.items()):
        if mid not in new:
            changes.append((mid, d, "deleted", ed, None))
            continue
        _, ned, nth = new[mid]
        if nth != th:
            changes.append((mid, d, "text_changed", ed, ned))
        elif ned != ed:
            changes.append((mid, d, "edited", ed, ned))
    with changes_path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, quoting=csv.QUOTE_ALL)
        w.writerow(["message_id", "date_utc", "change", "old_edit_date_utc", "new_edit_date_utc"])
        w.writerows(changes)
    summary = {
        "channel": channel,
        "snapshot_fetch_ts_utc": fetch_ts,
        "since": since_iso,
        "until": iso(until) if until else None,
        "all_history": since is None and until is None,
        "n_snapshot": len(new),
        "n_compared": len(old),
        "n_new_after_first_fetch": sum(1 for m in new if m > max_old),
        "n_deleted": sum(1 for c in changes if c[2] == "deleted"),
        "n_text_changed": sum(1 for c in changes if c[2] == "text_changed"),
        "n_edited": sum(1 for c in changes if c[2] == "edited"),
        "errors": errors_list,
    }
    log_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info(f"[{channel}] snapshot: {len(new)} msgs, deleted {summary['n_deleted']}, "
                f"text changed {summary['n_text_changed']}, edited {summary['n_edited']}")
    return res


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Metric snapshot + deleted/edited post detection")
    add_common_args(p)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--days", type=int, default=60, metavar="N",
                   help="The last N days (default 60)")
    g.add_argument("--all", action="store_true", help="The channel's whole fetched history")
    g.add_argument("--since", type=parse_date, default=None, metavar="YYYY-MM-DD",
                   help="From the given date to today (or to --until)")
    p.add_argument("--until", type=parse_date, default=None, metavar="YYYY-MM-DD",
                   help="With --since: up to this date, inclusive")
    p.add_argument("--max-age-days", type=int, default=0, metavar="N",
                   help="Skip a channel if it already has a completed snapshot of at least this "
                        "window from the last N days, and finish an interrupted one "
                        "(default 0 = always a new one)")
    return p.parse_args()


async def main() -> None:
    load_dotenv()
    logger = setup_logging()
    args = parse_args()
    if not check_inputs(args, logger):
        return
    channels = resolve_channels(args)
    days = None if args.all or args.since else args.days
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    scope = (f"from {args.since.date()}" if args.since else
             "full history" if days is None else f"{days} days")
    if args.until:
        scope += f" to {args.until.date()}"
    logger.info(f"Snapshot ({scope}) for {len(channels)} channels: {', '.join(channels)}")
    out_dir = Path(args.out_dir)
    blocked: list[str] = []
    async with make_client(args) as client:
        for i, ch in enumerate(channels, 1):
            logger.info(f"[snapshot {i}/{len(channels)}] {ch}")
            res = await snapshot_channel(client, ch, out_dir, logger, days, args.max_flood_wait,
                                         stamp, since=args.since, until=args.until,
                                         max_age_days=args.max_age_days)
            if res["status"] == "resolve_blocked":
                blocked.append(ch)
                continue
            if res["status"] == "flood_stop":
                logger.error(f"Paused: FloodWait {res['flood_wait_seconds']}s. "
                             f"Re-run (on the same day it resumes at {ch}).")
                break
    logger.info("Snapshots: done.")
    if blocked:
        log_resolve_blocked(logger, blocked)


if __name__ == "__main__":
    asyncio.run(main())
