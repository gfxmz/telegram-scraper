"""
Comments under channel posts (the discussion group attached to a channel).
==========================================================================
Why: comment sections are the audience's only voice (and a place where
bot accounts are active).  Some channels also post their "source in the
first comment".

Two modes, selected automatically:
  group_history  the full history of the discussion group (100 messages
                 per request, fast).  Works when the group is public or
                 the account is a member.
  replies_api    when the group's history is unavailable: comments post
                 by post (messages.getReplies - as seen by a logged-out
                 reader of the channel).  One request per post, therefore
                 only --fallback-max-posts of the newest posts with
                 comments.

PRIVACY (GDPR, art. 89): commenters are mostly private persons.  We do
not store names, usernames, phone numbers or account IDs.  The author is
stored as a pseudonym: sha256(salt + user_id)[:16].  The salt lives in
.env (COMMENTS_SALT) or in the .comments_salt file (created on first
run; do not share it together with the data).  The same author has the
same pseudonym across all channels, so account activity (e.g.
coordinated accounts) can be studied without identifying anyone.
Accounts posting AS a channel (public entities) are stored by name.

Results in <out-dir>/comments/ (a separate directory: link_graph.py
does not read it):
  <channel>_comments.jsonl     one comment per line (+ copies of channel
                               posts inside the group, is_channel_post_copy=True)
  <channel>_comments_log.json  mode, status, counts, errors

Usage:
  python fetch_comments.py --lang pl --extra channels/extra.txt
  python fetch_comments.py --channels channels/start.txt --since 2024-01-01
Resuming: the same command appends only newer comments.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import secrets
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from telethon import errors
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.types import Channel, Message, PeerChannel, PeerUser, User
from tqdm import tqdm

# fetch_raw.py and the shared modules live one and two levels up.
_ROOT_DIR = Path(__file__).resolve().parent.parent
for _p in (str(_ROOT_DIR / "scripts"), str(_ROOT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from common import iso, load_json, parse_date, repair_tail, setup_logging
from extras_common import add_common_args, check_inputs, make_client, resolve_channels
from fetch_raw import (
    FloodStop, ResolveBlocked, _with_flood_wait, log_resolve_blocked, media_info,
    resolve_entity, raw_username, ser_entities, ser_reactions,
)

SALT_FILE = Path(".comments_salt")


def get_salt() -> str:
    salt = os.getenv("COMMENTS_SALT")
    if salt:
        return salt
    if SALT_FILE.exists():
        return SALT_FILE.read_text(encoding="utf-8").strip()
    salt = secrets.token_hex(16)
    SALT_FILE.write_text(salt, encoding="utf-8")
    return salt


def pseudonym(salt: str, user_id: int) -> str:
    return hashlib.sha256(f"{salt}:{user_id}".encode()).hexdigest()[:16]


def comment_row(msg: Message, channel: str, channel_id: int, group_id: int,
                salt: str, fetch_ts: str, source: str,
                copy_map: dict[int, int], thread_post_id: int | None = None) -> dict:
    fwd = getattr(msg, "fwd_from", None)
    rt = getattr(msg, "reply_to", None)
    reply_to_msg_id = getattr(rt, "reply_to_msg_id", None) if rt else None
    reply_to_top_id = getattr(rt, "reply_to_top_id", None) if rt else None

    # A copy of the channel's post inside the group (Telegram creates it
    # automatically and comments hang under it): a forward from our own
    # channel carrying the post number.
    fwd_peer = getattr(fwd, "from_id", None) if fwd else None
    is_copy = bool(fwd and isinstance(fwd_peer, PeerChannel) and fwd_peer.channel_id == channel_id
                   and getattr(fwd, "channel_post", None))
    if is_copy:
        copy_map[msg.id] = fwd.channel_post
    if thread_post_id is None:
        top = reply_to_top_id or reply_to_msg_id
        thread_post_id = fwd.channel_post if is_copy else copy_map.get(top) if top else None

    author_type, author_hash, author_channel = "unknown", None, None
    fid = getattr(msg, "from_id", None)
    sender = getattr(msg, "sender", None)
    if isinstance(fid, PeerUser):
        author_type = "bot" if isinstance(sender, User) and sender.bot else "user"
        author_hash = pseudonym(salt, fid.user_id)
    elif isinstance(fid, PeerChannel):
        if fid.channel_id == group_id:
            author_type = "group_anonymous"      # anonymous group admin
        else:
            author_type = "channel"
            uname = raw_username(sender) if isinstance(sender, Channel) else None
            author_channel = uname.lower() if uname else f"id:{fid.channel_id}"
    elif fid is None and is_copy:
        author_type = "channel_post_copy"

    reactions_json, reactions_total = ser_reactions(getattr(msg, "reactions", None))
    mi = media_info(msg)
    return {
        "comment_id": msg.id,
        "group_id": group_id,
        "channel_username": channel,
        "thread_post_id": thread_post_id,
        "is_channel_post_copy": is_copy,
        "date_utc": iso(msg.date),
        "edit_date_utc": iso(getattr(msg, "edit_date", None)),
        "fetch_ts_utc": fetch_ts,
        "text_raw": msg.message or "",
        "entities_json": ser_entities(msg.entities),
        "reply_to_msg_id": reply_to_msg_id,
        "reply_to_top_id": reply_to_top_id,
        "author_type": author_type,
        "author_hash": author_hash,
        "author_channel": author_channel,
        "via_bot_id": getattr(msg, "via_bot_id", None),
        "fwd_from_channel_id": getattr(fwd_peer, "channel_id", None) if fwd_peer else None,
        "fwd_from_name": getattr(fwd, "from_name", None) if fwd else None,
        "reactions_json": reactions_json,
        "reactions_total": reactions_total,
        "media_type": mi["media_type"],
        "webpage_url": mi["webpage_url"],
        "webpage_site": mi["webpage_site"],
        "source": source,
    }


def load_existing(path: Path) -> tuple[int, dict[int, int], set[int], int]:
    """(max comment_id in group mode, copy->post map, posts fetched via
    replies_api, number of rows)."""
    max_id, copy_map, done_posts, n = 0, {}, set(), 0
    if path.exists():
        with path.open(encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                n += 1
                if r["source"] == "group_history":
                    max_id = max(max_id, r["comment_id"])
                    if r["is_channel_post_copy"] and r["thread_post_id"]:
                        copy_map[r["comment_id"]] = r["thread_post_id"]
                elif r["thread_post_id"]:
                    done_posts.add(r["thread_post_id"])
    return max_id, copy_map, done_posts, n


def posts_with_replies(out_dir: Path, channel: str, since: datetime | None,
                       until: datetime | None) -> list[int]:
    """IDs of the channel's posts that have comments (from
    <channel>.jsonl), newest first, within the [since, until] window."""
    path = out_dir / f"{channel}.jsonl"
    out = []
    if not path.exists():
        return out
    since_s = iso(since) if since else None
    until_s = (until + timedelta(days=1)).isoformat() if until else None
    with path.open(encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            d = r.get("date_utc") or ""
            if (r.get("replies_count") or 0) > 0 \
                    and (not since_s or d >= since_s) \
                    and (not until_s or d < until_s):
                out.append(r["message_id"])
    return sorted(out, reverse=True)


async def fetch_comments(client, channel: str, out_dir: Path, logger: logging.Logger,
                         since: datetime | None, until: datetime | None, salt: str,
                         max_flood_wait: int, fallback_max_posts: int,
                         force_replies: bool) -> dict:
    cdir = out_dir / "comments"
    cdir.mkdir(parents=True, exist_ok=True)
    path = cdir / f"{channel}_comments.jsonl"
    log_path = cdir / f"{channel}_comments_log.json"
    log = load_json(log_path)
    log.update({"channel": channel, "started_utc": datetime.now(timezone.utc).isoformat(),
                "since": iso(since) if since else None,
                "until": iso(until) if until else None})
    res = {"status": "ok", "n_new": 0, "flood_wait_seconds": None}
    until_excl = (until + timedelta(days=1)) if until else None

    def write_log():
        log["finished_utc"] = datetime.now(timezone.utc).isoformat()
        log["n_total"] = load_existing(path)[3]
        log_path.write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")

    try:
        entity = await resolve_entity(client, channel, out_dir, logger, max_flood_wait)
        full = await _with_flood_wait(lambda: client(GetFullChannelRequest(entity)),
                                      channel, logger, max_flood_wait)
    except ResolveBlocked as e:
        return {"status": "resolve_blocked", "flood_wait_seconds": e.seconds}
    except FloodStop as e:
        res.update(status="flood_stop", flood_wait_seconds=e.seconds)
        return res
    except (ValueError, TypeError, errors.RPCError) as e:
        logger.error(f"[{channel}] comments: channel unavailable: {e}")
        log.update(status="unavailable", error=str(e))
        write_log()
        res["status"] = "unavailable"
        return res

    linked_id = full.full_chat.linked_chat_id
    log["linked_chat_id"] = linked_id
    if not linked_id:
        logger.info(f"[{channel}] no discussion group - the channel has no comments")
        log["status"] = "no_comments"
        write_log()
        res["status"] = "no_comments"
        return res
    group = next((c for c in full.chats if c.id == linked_id), None)
    if group is not None:
        log["group_title"] = getattr(group, "title", None)
        log["group_username"] = raw_username(group)

    repair_tail(path)
    max_id, copy_map, done_posts, _ = load_existing(path)
    fetch_ts = datetime.now(timezone.utc).isoformat()
    errors_list: list[str] = []
    n_new = 0

    with path.open("a", encoding="utf-8") as f:
        # --- mode 1: group history ---
        group_ok = False
        if group is not None and not force_replies:
            pbar = tqdm(desc=f"{channel} (comments)", unit=" cmt", dynamic_ncols=True)
            while True:
                try:
                    kw = {"reverse": True, "min_id": max_id}
                    if since is not None and not max_id:
                        kw["offset_date"] = since
                    stop = False
                    async for msg in client.iter_messages(group, **kw):
                        if until_excl and msg.date and msg.date >= until_excl:
                            stop = True
                            break
                        if not isinstance(msg, Message):
                            continue
                        f.write(json.dumps(comment_row(msg, channel, entity.id, linked_id, salt,
                                                       fetch_ts, "group_history", copy_map),
                                           ensure_ascii=False) + "\n")
                        max_id = msg.id
                        n_new += 1
                        pbar.update(1)
                    group_ok = True
                    break
                except errors.FloodWaitError as e:
                    if e.seconds > max_flood_wait:
                        res.update(status="flood_stop", flood_wait_seconds=e.seconds)
                        break
                    logger.warning(f"[{channel}] FloodWait - waiting {e.seconds}s")
                    await asyncio.sleep(e.seconds + 1)
                except (errors.ChannelPrivateError, errors.ChatAdminRequiredError,
                        errors.ChannelInvalidError) as e:
                    logger.info(f"[{channel}] group history unavailable ({type(e).__name__}) "
                                f"- switching to post-by-post comments")
                    errors_list.append(f"group_history: {type(e).__name__}")
                    break
            pbar.close()
            log["mode"] = "group_history"

        # --- mode 2: post by post ---
        if not group_ok and res["status"] == "ok":
            log["mode"] = "replies_api"
            posts = [p for p in posts_with_replies(out_dir, channel, since, until)
                     if p not in done_posts]
            posts = posts[:fallback_max_posts]
            log["replies_api_posts_planned"] = len(posts)
            for pid in tqdm(posts, desc=f"{channel} (post by post)", unit=" post", dynamic_ncols=True):
                rows: list[dict] | None = None
                for _attempt in range(3):
                    try:
                        # buffer the whole thread: after a FloodWait the
                        # post is retried without duplicates
                        rows = [comment_row(msg, channel, entity.id, linked_id, salt, fetch_ts,
                                            "replies_api", copy_map, thread_post_id=pid)
                                async for msg in client.iter_messages(entity, reply_to=pid, reverse=True)
                                if isinstance(msg, Message)]
                        break
                    except errors.FloodWaitError as e:
                        if e.seconds > max_flood_wait:
                            res.update(status="flood_stop", flood_wait_seconds=e.seconds)
                            break
                        logger.warning(f"[{channel}] FloodWait - waiting {e.seconds}s")
                        await asyncio.sleep(e.seconds + 1)
                    except errors.RPCError as e:
                        errors_list.append(f"post {pid}: {type(e).__name__}")
                        break
                if res["status"] != "ok" or len(errors_list) > 50:
                    if len(errors_list) > 50:
                        logger.error(f"[{channel}] too many errors - aborting channel")
                    break
                for r in rows or []:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
                n_new += len(rows or [])

    log.update(status=res["status"], n_new=n_new, errors=errors_list[-50:])
    write_log()
    res["n_new"] = n_new
    logger.info(f"[{channel}] comments: +{n_new} ({log.get('mode')}, {res['status']})")
    return res


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Comments under channel posts (pseudonymized)")
    add_common_args(p)
    p.add_argument("--since", type=parse_date, default=None, metavar="YYYY-MM-DD",
                   help="Only comments from this date onwards (on first fetch of a channel)")
    p.add_argument("--until", type=parse_date, default=None, metavar="YYYY-MM-DD",
                   help="Only comments up to this date, inclusive")
    p.add_argument("--fallback-max-posts", type=int, default=3000, metavar="N",
                   help="In post-by-post mode: at most N newest posts with comments per "
                        "channel (default 3000; one request per post)")
    p.add_argument("--force-replies", action="store_true",
                   help="Always post-by-post mode (testing / comparison)")
    return p.parse_args()


async def main() -> None:
    load_dotenv()
    logger = setup_logging()
    args = parse_args()
    if not check_inputs(args, logger):
        return
    channels = resolve_channels(args)
    logger.info(f"Comments for {len(channels)} channels: {', '.join(channels)}")
    salt = get_salt()
    out_dir = Path(args.out_dir)
    blocked: list[str] = []
    async with make_client(args) as client:
        for i, ch in enumerate(channels, 1):
            logger.info(f"[comments {i}/{len(channels)}] {ch}")
            res = await fetch_comments(client, ch, out_dir, logger, args.since, args.until,
                                       salt, args.max_flood_wait, args.fallback_max_posts,
                                       args.force_replies)
            if res["status"] == "resolve_blocked":
                blocked.append(ch)
                continue
            if res["status"] == "flood_stop":
                logger.error(f"Paused: FloodWait {res['flood_wait_seconds']}s. "
                             f"Re-run later - it will resume at {ch}.")
                break
    logger.info("Comments: done.")
    if blocked:
        log_resolve_blocked(logger, blocked)


if __name__ == "__main__":
    asyncio.run(main())
