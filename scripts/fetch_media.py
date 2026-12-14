"""
Stratified sample of images for visual-semiotics analysis.
==========================================================
Textual data store only the media type; here we download the images
themselves:
  photo -> the photo (largest size, usually 100-300 KB)
  video -> only the video thumbnail (jpg), not the video

Sampling: for every channel and every month we draw --per-month posts
with the given media type (seed --seed: the same command always picks
the same posts, so it can be repeated and finished).  Albums
(grouped_id) count as one post - the first element is taken.

Results in <out-dir>/media/:
  <channel>/<message_id>.jpg
  <channel>_manifest.csv   channel, message_id, date_utc, media_type, file,
                           bytes, sha256, status (ok | deleted | no_media | error)

Usage:
  python fetch_media.py --lang pl --per-month 10
  python fetch_media.py --channels channels/start.txt --per-month 30 --kinds photo
Estimate: 50 channels x ~50 months x 10 = ~25k images, ~3-4 GB.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import random
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv
from telethon import errors
from tqdm import tqdm

# fetch_raw.py and the shared modules live one and two levels up.
_ROOT_DIR = Path(__file__).resolve().parent.parent
for _p in (str(_ROOT_DIR / "scripts"), str(_ROOT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from common import iso, parse_date, setup_logging
from extras_common import add_common_args, check_inputs, make_client, resolve_channels
from fetch_raw import FloodStop, ResolveBlocked, _with_flood_wait, log_resolve_blocked, resolve_entity

MANIFEST_FIELDS = ["channel", "message_id", "date_utc", "media_type", "file", "bytes", "sha256", "status"]


def sample_posts(jsonl: Path, kinds: set[str], per_month: int, seed: int, channel: str,
                 since_iso: str | None, until_iso: str | None) -> list[dict]:
    by_month: dict[str, list[dict]] = defaultdict(list)
    seen_groups: set = set()
    with jsonl.open(encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("media_type") not in kinds:
                continue
            d = r.get("date_utc") or ""
            if since_iso and d < since_iso:
                continue
            if until_iso and d >= until_iso:
                continue
            g = r.get("grouped_id")
            if g is not None:
                if g in seen_groups:
                    continue
                seen_groups.add(g)
            by_month[d[:7]].append({"message_id": r["message_id"], "date_utc": d,
                                    "media_type": r["media_type"]})
    out = []
    for month in sorted(by_month):
        rows = by_month[month]
        rng = random.Random(f"{seed}:{channel}:{month}")
        out.extend(rng.sample(rows, min(per_month, len(rows))))
    return out


def load_manifest(path: Path) -> set[int]:
    if not path.exists():
        return set()
    with path.open(encoding="utf-8-sig") as f:
        return {int(r["message_id"]) for r in csv.DictReader(f) if r["status"] != "error"}


async def media_channel(client, channel: str, out_dir: Path, logger, kinds: set[str],
                        per_month: int, seed: int, since_iso: str | None,
                        until_iso: str | None, max_flood_wait: int) -> dict:
    res = {"status": "ok", "flood_wait_seconds": None}
    jsonl = out_dir / f"{channel}.jsonl"
    if not jsonl.exists():
        return {"status": "missing"}
    mdir = out_dir / "media"
    cdir = mdir / channel
    cdir.mkdir(parents=True, exist_ok=True)
    manifest = mdir / f"{channel}_manifest.csv"
    done = load_manifest(manifest)
    todo = [p for p in sample_posts(jsonl, kinds, per_month, seed, channel, since_iso, until_iso)
            if p["message_id"] not in done]
    if not todo:
        logger.info(f"[{channel}] media: nothing to fetch")
        return res
    try:
        entity = await resolve_entity(client, channel, out_dir, logger, max_flood_wait)
    except ResolveBlocked as e:
        return {"status": "resolve_blocked", "flood_wait_seconds": e.seconds}
    except FloodStop as e:
        return {"status": "flood_stop", "flood_wait_seconds": e.seconds}
    except (ValueError, TypeError, errors.RPCError) as e:
        logger.error(f"[{channel}] media: channel unavailable: {e}")
        return {"status": "unavailable"}

    new_file = not manifest.exists()
    with manifest.open("a", encoding="utf-8-sig" if new_file else "utf-8", newline="") as mf:
        w = csv.DictWriter(mf, fieldnames=MANIFEST_FIELDS, quoting=csv.QUOTE_ALL)
        if new_file:
            w.writeheader()
        pbar = tqdm(total=len(todo), desc=f"{channel} (media)", unit=" img", dynamic_ncols=True)
        for i in range(0, len(todo), 100):
            batch = todo[i:i + 100]
            try:
                msgs = await _with_flood_wait(
                    lambda: client.get_messages(entity, ids=[p["message_id"] for p in batch]),
                    channel, logger, max_flood_wait)
            except FloodStop as e:
                res.update(status="flood_stop", flood_wait_seconds=e.seconds)
                break
            for p, msg in zip(batch, msgs):
                row = {"channel": channel, **p, "file": None, "bytes": None, "sha256": None}
                if msg is None:
                    row["status"] = "deleted"
                elif msg.media is None:
                    row["status"] = "no_media"
                else:
                    target = cdir / f"{p['message_id']}.jpg"
                    try:
                        thumb = -1 if p["media_type"] == "video" else None
                        path = await _with_flood_wait(
                            lambda: client.download_media(msg, file=str(target), thumb=thumb),
                            channel, logger, max_flood_wait)
                        if path:
                            data = Path(path).read_bytes()
                            row.update(file=str(Path(path).relative_to(mdir)), bytes=len(data),
                                       sha256=hashlib.sha256(data).hexdigest(), status="ok")
                        else:
                            row["status"] = "no_media"
                    except FloodStop as e:
                        res.update(status="flood_stop", flood_wait_seconds=e.seconds)
                        break
                    except (errors.RPCError, OSError, ValueError) as e:
                        logger.debug(f"[{channel}] media {p['message_id']}: {e}")
                        row["status"] = "error"
                w.writerow(row)
                pbar.update(1)
            mf.flush()
            if res["status"] != "ok":
                break
        pbar.close()
    return res


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Stratified sample of images (photos + video thumbnails)")
    add_common_args(p)
    p.add_argument("--per-month", type=int, default=10, metavar="N",
                   help="Posts with an image per channel and month (default 10)")
    p.add_argument("--kinds", default="photo,video",
                   help="Media types: photo,video (default both; video = thumbnail only)")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--since", type=parse_date, default=None, metavar="YYYY-MM-DD")
    p.add_argument("--until", type=parse_date, default=None, metavar="YYYY-MM-DD")
    return p.parse_args()


async def main() -> None:
    load_dotenv()
    logger = setup_logging()
    args = parse_args()
    if not check_inputs(args, logger):
        return
    channels = resolve_channels(args)
    kinds = set(args.kinds.split(","))
    since_iso = iso(args.since) if args.since else None
    until_iso = (iso(args.until + timedelta(days=1)) if args.until else None)
    logger.info(f"Media ({args.per_month}/month, {sorted(kinds)}) for {len(channels)} channels")
    out_dir = Path(args.out_dir)
    blocked: list[str] = []
    async with make_client(args) as client:
        for i, ch in enumerate(channels, 1):
            logger.info(f"[media {i}/{len(channels)}] {ch}")
            res = await media_channel(client, ch, out_dir, logger, kinds, args.per_month,
                                      args.seed, since_iso, until_iso, args.max_flood_wait)
            if res["status"] == "resolve_blocked":
                blocked.append(ch)
                continue
            if res["status"] == "flood_stop":
                logger.error(f"Paused: FloodWait {res['flood_wait_seconds']}s. "
                             f"Re-run later - it will resume at {ch}.")
                break
    logger.info("Media: done.")
    if blocked:
        log_resolve_blocked(logger, blocked)


if __name__ == "__main__":
    asyncio.run(main())
