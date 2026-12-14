"""
Fetch raw data from Telegram channels according to SPEC_DATA_FORMAT.md.
=======================================================================
The governing rule of the spec: fetching does not process.  Text and all
fields are stored exactly as Telethon returns them.

Usage:
    python fetch_raw.py --channels channels-ru.txt
    python fetch_raw.py --channels channels-pl.txt --out-dir data
    python fetch_raw.py --channels channels-ru.txt --channels channels-pl.txt
    python fetch_raw.py --channels channels-pl.txt --since 2022-01-01 --until 2024-12-31

For every channel from the file(s) given with --channels it creates in
the output directory (--out-dir, default "data") four files named after
the channel:
  <channel>.jsonl        base dataset, 34 fields per message
  <channel>.csv          derived CSV (QUOTE_ALL, UTF-8 BOM)
  <channel>_meta.json    channel metadata at fetch time
  <channel>_log.json     parameters and results of the fetch session

After processing all channels from the list, the script also recomputes
the link graph between ALL channels present in out_dir (not only those
from the current run):
  channel_links.csv        source->target edges split into
                           mention/forward, with weights - see
                           link_graph.py.  Can also be recomputed
                           separately, without fetching:
                           `python link_graph.py --out-dir data`
  discovered_channels.csv  channels mentioned/forwarded but not yet
                           tracked (not on the --channels list) -
                           candidates for extending the corpus.  See
                           discover_channels.py.  Can also be computed
                           separately:
                           `python discover_channels.py --out-dir data
                           --channels channels/channels-pl.txt`

Resuming: if <channel>.jsonl already exists, the script appends only
messages newer than the highest stored message_id (convenient for large
channels where a fetch takes hours - see the spec).

Date window: --since/--until apply to channels fetched from scratch and
select a contiguous window of message dates (both ends inclusive, UTC).
Older history outside the window will NOT be pulled later by resuming;
use --backfill to extend the window downwards afterwards.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import platform
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import telethon
from dotenv import load_dotenv
from telethon import TelegramClient, errors
from telethon.sessions import StringSession

# Project layout: crawl.py and fetch_raw.py live in the project root,
# the shared modules live in scripts/.  Make scripts/ importable no
# matter where the script is started from.
_SCRIPTS_DIR = Path(__file__).resolve().parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from common import (DEFAULT_MAX_FLOOD_WAIT, SESSION_NAME, iso, load_channels,
                    load_json, parse_date, repair_tail, scan_jsonl, generate_csv, setup_logging)
from link_graph import (
    add_alias, build_link_graph, merge_fwd_id_map, normalize_channel as _norm,
)
from discover_channels import run as discover_channels_run
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.types import (
    Message, Channel, Chat, User, PeerChannel,
    MessageMediaPhoto, MessageMediaDocument, MessageMediaWebPage, MessageMediaPoll,
    DocumentAttributeVideo,
)
from tqdm import tqdm

# ---------------------------------------------------------------------------
# Serialization of fields (SPEC_DATA_FORMAT.md)
# ---------------------------------------------------------------------------

def ser_entities(ents) -> str | None:
    """Keep offsets in UTF-16 units exactly as the API returns them."""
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
        # CRITICAL: msg.message is the raw text with full punctuation.
        # Do not use msg.text (it re-joins markdown entities), do not
        # strip(), do not remove newlines or double spaces.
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


# ---------------------------------------------------------------------------
# Entity kind and username
# ---------------------------------------------------------------------------

def entity_kind(entity) -> str:
    """channel | group | user | bot | legacy_group.  An @name mention may
    point at any of these - we only fetch channel/group."""
    if isinstance(entity, User):
        return "bot" if entity.bot else "user"
    if isinstance(entity, Chat):
        return "legacy_group"
    if isinstance(entity, Channel):
        return "group" if entity.megagroup else "channel"
    return type(entity).__name__


def raw_username(entity) -> str | None:
    """Username from the API (unnormalized).  Channels with several
    usernames (Fragment collectors) have username=None and a list in
    `usernames`."""
    u = getattr(entity, "username", None)
    if u:
        return u
    for un in getattr(entity, "usernames", None) or []:
        if getattr(un, "active", False) and getattr(un, "username", None):
            return un.username
    return None


class FloodStop(Exception):
    """FloodWait longer than max_flood_wait - better to abort and come
    back later."""

    def __init__(self, seconds: int):
        super().__init__(f"FloodWait {seconds}s")
        self.seconds = seconds


async def _with_flood_wait(make_call, channel: str, logger: logging.Logger,
                           max_flood_wait: int, attempts: int = 3):
    for attempt in range(attempts):
        try:
            return await make_call()
        except errors.FloodWaitError as e:
            if e.seconds > max_flood_wait or attempt == attempts - 1:
                raise FloodStop(e.seconds) from e
            logger.warning(f"[{channel}] FloodWait - waiting {e.seconds}s")
            await asyncio.sleep(e.seconds + 1)


# ---------------------------------------------------------------------------
# Name -> entity WITHOUT unnecessary name lookups
# ---------------------------------------------------------------------------
# client.get_entity("name") sends ResolveUsername every time, and Telegram
# allows only ~200 of those per day (then blocks for ~18 h).  Therefore:
#   1) channel already fetched: channel_id from _meta.json + session key,
#   2) name known to the session (e.g. seen in forwards): session key,
#   3) only then a name lookup.
# The block only affects point 3.  Its end is remembered in a file so
# that subsequent steps do not ask in vain; channels requiring a name
# lookup are postponed (status resolve_blocked) while the rest keeps
# fetching.

RESOLVE_BLOCK_FILE = Path("resolve_block.json")


class ResolveBlocked(Exception):
    """Telegram temporarily disallows channel name lookups."""

    def __init__(self, seconds: int):
        super().__init__(f"name lookups blocked for another {seconds}s")
        self.seconds = seconds


def resolve_block_until() -> datetime | None:
    value = load_json(RESOLVE_BLOCK_FILE).get("until_utc")
    return datetime.fromisoformat(value) if value else None


def entity_usernames(entity) -> set[str]:
    names = {getattr(entity, "username", None)}
    names |= {getattr(u, "username", None) for u in getattr(entity, "usernames", None) or []}
    return {_norm(n) for n in names if n}


async def resolve_entity(client, channel: str, out_dir: Path, logger: logging.Logger,
                         max_flood_wait: int):
    session = getattr(client, "session", None)
    keys = []
    if session is not None:
        cid = load_json(out_dir / f"{channel}_meta.json").get("channel_id")
        if cid:
            keys.append(PeerChannel(cid))
        keys.append(channel)
    for key in keys:
        try:
            peer = session.get_input_entity(key)
        except ValueError:
            continue
        try:
            entity = await _with_flood_wait(
                lambda: client.get_entity(peer), channel, logger, max_flood_wait)
        except (errors.ChannelInvalidError, KeyError, ValueError):
            continue  # stale key - try another way
        # A username from the session may be stale (taken over by another
        # channel) - verify it.
        if isinstance(key, PeerChannel) or channel in entity_usernames(entity):
            return entity

    until = resolve_block_until()
    left = int((until - datetime.now(timezone.utc)).total_seconds()) if until else 0
    if left > 0:
        raise ResolveBlocked(left)
    try:
        return await _with_flood_wait(
            lambda: client.get_entity(channel), channel, logger, max_flood_wait)
    except FloodStop as e:
        until = datetime.now(timezone.utc) + timedelta(seconds=e.seconds + 60)
        RESOLVE_BLOCK_FILE.write_text(json.dumps({"until_utc": until.isoformat()}), encoding="utf-8")
        raise ResolveBlocked(e.seconds) from e


def log_resolve_blocked(logger: logging.Logger, channels: list[str]) -> None:
    until = resolve_block_until()
    when = f"{until.astimezone():%Y-%m-%d %H:%M}" if until else "later"
    logger.warning(f"Postponed {len(channels)} channels because Telegram blocks name lookups "
                   f"until {when}. Re-run after that time. Channels: {', '.join(channels)}")


def other_name_of(out_dir: Path, channel: str, channel_id: int) -> str | None:
    """The name under which the same channel (channel_id) is already fetched."""
    for p in sorted(out_dir.glob("*_meta.json")):
        name = p.name[:-len("_meta.json")]
        if name != channel and load_json(p).get("channel_id") == channel_id \
                and (out_dir / f"{name}.jsonl").exists():
            return name
    return None


# ---------------------------------------------------------------------------
# Fetching one channel
# ---------------------------------------------------------------------------

async def fetch_channel(
    client: TelegramClient, channel: str, out_dir: Path, logger: logging.Logger,
    limit: int | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    skip_groups: bool = False,
    max_flood_wait: int = DEFAULT_MAX_FLOOD_WAIT,
) -> dict:
    """Fetch one channel.  Returns a dict whose "status" field is:
      ok           - fetched (or resumed)
      not_channel  - the name points at a user/bot/legacy group, skipped
      group_skipped- it is a discussion group (megagroup) and skip_groups=True
      unavailable  - name does not exist / channel private / other API error
      flood_stop   - FloodWait > max_flood_wait; nothing saved, retry later
      resolve_blocked - a name lookup is needed and Telegram blocks it now
      duplicate    - the same channel is already fetched under another name
                     (duplicate_of)
    """
    result = {
        "channel": channel, "status": "ok", "kind": None, "title": None,
        "channel_id": None, "participants_count": None,
        "n_new": 0, "n_total": 0, "flood_wait_seconds": None, "error": None,
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = out_dir / f"{channel}.jsonl"
    meta_path = out_dir / f"{channel}_meta.json"
    log_path = out_dir / f"{channel}_log.json"
    csv_path = out_dir / f"{channel}.csv"

    # Resolve the name first and check it is a channel at all.  Without
    # this, a bot/user name (e.g. 'tribute', 'donat_olw_bot') ended in an
    # unhandled TypeError in GetFullChannelRequest, aborting the WHOLE run.
    try:
        entity = await resolve_entity(client, channel, out_dir, logger, max_flood_wait)
    except ResolveBlocked as e:
        logger.warning(f"[{channel}] postponing: {e}")
        result.update(status="resolve_blocked", flood_wait_seconds=e.seconds)
        return result
    except FloodStop as e:
        logger.error(f"[{channel}] FloodWait {e.seconds}s while fetching channel data "
                     f"(limit {max_flood_wait}s) - aborting, re-run later")
        result.update(status="flood_stop", flood_wait_seconds=e.seconds)
        return result
    except (ValueError, TypeError, errors.RPCError) as e:
        logger.error(f"[{channel}] channel unavailable: {e}")
        result.update(status="unavailable", error=str(e))
        return result

    kind = entity_kind(entity)
    result["kind"] = kind
    result["title"] = getattr(entity, "title", None) or getattr(entity, "first_name", None)
    if kind in ("user", "bot", "legacy_group"):
        logger.warning(f"[{channel}] not a channel ({kind}) - skipping")
        result["status"] = "not_channel"
        return result
    if kind == "group" and skip_groups:
        logger.info(f"[{channel}] discussion group (megagroup) - skipping (skip_groups)")
        result["status"] = "group_skipped"
        return result

    if not jsonl_path.exists():
        other = other_name_of(out_dir, channel, entity.id)
        if other:
            logger.warning(f"[{channel}] same channel as {other} - not fetching twice")
            add_alias(out_dir, channel, other)
            result.update(status="duplicate", duplicate_of=other, channel_id=entity.id)
            return result

    # Resuming: find the highest already-stored message_id.
    repair_tail(jsonl_path)
    old_log = load_json(log_path)
    resume_from_id = scan_jsonl(jsonl_path)["id_range"][1]
    if resume_from_id:
        logger.info(f"[{channel}] resuming from message_id > {resume_from_id}")

    try:
        full = await _with_flood_wait(
            lambda: client(GetFullChannelRequest(entity)), channel, logger, max_flood_wait)
    except FloodStop as e:
        logger.error(f"[{channel}] FloodWait {e.seconds}s - aborting, re-run later")
        result.update(status="flood_stop", flood_wait_seconds=e.seconds)
        return result
    except (ValueError, TypeError, errors.RPCError) as e:
        logger.error(f"[{channel}] channel unavailable: {e}")
        result.update(status="unavailable", error=str(e))
        return result

    fetch_ts = datetime.now(timezone.utc).isoformat()
    username = raw_username(entity) or channel
    result["channel_id"] = entity.id
    result["participants_count"] = full.full_chat.participants_count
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
        "entity_kind": kind,
    }

    fetch_started = datetime.now(timezone.utc).isoformat()
    errors_list: list[str] = []
    flood_wait_events = 0
    n_new = 0
    min_date_seen = None
    max_date_seen = None
    max_id_seen = resume_from_id
    # End of the requested window: --until is inclusive, so iterate up to
    # (but not including) midnight after the last requested day.
    until_excl = (until + timedelta(days=1)) if until else None

    # channel_id -> username of forward source channels (msg.forward.chat),
    # saved to fwd_id_map.json - see link_graph.py.
    fwd_resolved: dict[int, str] = {}

    mode = "a" if resume_from_id else "w"
    limit_reached = False
    with jsonl_path.open(mode, encoding="utf-8") as f:
        pbar = tqdm(desc=channel, unit=" msg", dynamic_ncols=True)
        min_id_for_iter = resume_from_id
        while True:
            try:
                iter_kwargs = {"reverse": True, "min_id": min_id_for_iter}
                # --since only applies when fetching from scratch: when
                # resuming, min_id is later anyway, and Telethon gives
                # min_id precedence over offset_date.
                if since is not None and not min_id_for_iter:
                    iter_kwargs["offset_date"] = since
                async for msg in client.iter_messages(entity, **iter_kwargs):
                    if not isinstance(msg, Message):
                        continue  # skip MessageService (channel events, not posts)
                    if until_excl and msg.date and msg.date >= until_excl:
                        break  # oldest-first: everything past the window end
                    row = row_from(msg, username, entity.id, fetch_ts)
                    fwd_id = row["fwd_from_id"]
                    if isinstance(fwd_id, int) and fwd_id not in fwd_resolved:
                        fwd_chat = getattr(getattr(msg, "forward", None), "chat", None)
                        fwd_uname = raw_username(fwd_chat) if fwd_chat is not None else None
                        if isinstance(fwd_uname, str):
                            fwd_resolved[fwd_id] = _norm(fwd_uname)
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
                        break  # only the inner async-for loop
                break  # full history fetched without interruption (or limit)
            except errors.FloodWaitError as e:
                flood_wait_events += 1
                logger.warning(f"[{channel}] FloodWait - waiting {e.seconds}s")
                errors_list.append(f"FloodWaitError({e.seconds}s) @ id>{max_id_seen}")
                await asyncio.sleep(e.seconds + 1)
                min_id_for_iter = max_id_seen  # resume from the last saved message
                continue
            except (errors.ChannelPrivateError, errors.ChannelInvalidError) as e:
                logger.error(f"[{channel}] interrupted: {e}")
                errors_list.append(str(e))
                break
        pbar.close()

    fetch_finished = datetime.now(timezone.utc).isoformat()

    # Coverage stats and the date range are computed over the WHOLE file
    # (old + new messages).  Earlier, fetch_range_from after a resume
    # showed only the date of the first NEW message.
    stats = scan_jsonl(jsonl_path)
    ids, id_range, gaps = stats["ids"], stats["id_range"], stats["gaps"]
    meta["fetch_range_from"] = stats["date_min"] or (iso(min_date_seen) if min_date_seen else None)
    meta["fetch_range_to"] = stats["date_max"] or (iso(max_date_seen) if max_date_seen else None)
    with meta_path.open("w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)

    # When resuming, the lower bound of the history does not change: carry
    # over fetch_since/fetch_until and the backfill record from the
    # previous log (earlier --refresh erased fetch_since and the channel
    # "pretended" to have full history).
    if resume_from_id:
        fetch_since_val = old_log.get("fetch_since")
        fetch_until_val = old_log.get("fetch_until")
    else:
        fetch_since_val = iso(since) if since else None
        fetch_until_val = iso(until) if until else None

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
        # If --limit was given and reached, the fetch is deliberately NOT
        # complete - do not confuse that with an error/interruption.  The
        # next run without --limit completes the history from that point
        # (resuming by message_id, see resume_from_id).
        "requested_limit": limit,
        "limit_reached": limit_reached,
        # --since/--until: history outside the window was NOT fetched
        # (deliberately).  Extend with --backfill.
        "fetch_since": fetch_since_val,
        "fetch_until": fetch_until_val,
    }
    if old_log.get("backfill"):
        fetch_log["backfill"] = old_log["backfill"]
    with log_path.open("w", encoding="utf-8") as f:
        json.dump(fetch_log, f, ensure_ascii=False, indent=2)

    if n_new or not csv_path.exists():
        generate_csv(jsonl_path, csv_path, logger)
    merge_fwd_id_map(out_dir, fwd_resolved)
    limit_note = " (LIMIT - partial fetch, deliberate)" if limit_reached else ""
    if since and not resume_from_id:
        limit_note += f" (from {since.date()})"
    if until and not resume_from_id:
        limit_note += f" (to {until.date()})"
    logger.info(
        f"[{channel}] done: +{n_new} new, {len(ids)} total, "
        f"gaps={gaps}, flood_wait={flood_wait_events}{limit_note} -> {out_dir}"
    )
    result.update(n_new=n_new, n_total=len(ids))
    return result


# ---------------------------------------------------------------------------
# Backfill: pulling history OLDER than the oldest stored message
# ---------------------------------------------------------------------------

BACKFILL_PART_SUFFIX = ".backfill.part"  # deliberately not *.jsonl: link_graph ignores it


def backfill_done(log: dict, until: datetime | None) -> bool:
    """Did an earlier backfill already cover the requested range?"""
    bf = log.get("backfill") or {}
    if not bf.get("complete"):
        return False
    if bf.get("until") is None:          # full history
        return True
    return until is not None and bf["until"] <= iso(until)


async def backfill_channel(
    client: TelegramClient, channel: str, out_dir: Path, logger: logging.Logger,
    until: datetime | None = None,
    max_flood_wait: int = DEFAULT_MAX_FLOOD_WAIT,
) -> dict:
    """Fetch messages older than the oldest stored one (e.g. channels
    fetched with --since 2022-01-01).  until=None -> to the channel start.

    Progress goes to <channel>.backfill.part (newest to oldest), so an
    interruption (Ctrl+C, FloodWait) loses nothing: the next run
    continues from the oldest stored ID.  Only after reaching the end is
    the part spliced IN FRONT OF <channel>.jsonl (ascending order by ID
    preserved) and _log.json, _meta.json and the CSV recomputed.

    Statuses: ok | skipped (nothing to do) | partial (interrupted, will
    resume) | unavailable | flood_stop | missing (no channel file)
    """
    result = {"channel": channel, "status": "ok", "n_new": 0, "n_total": 0,
              "flood_wait_seconds": None, "error": None}
    jsonl_path = out_dir / f"{channel}.jsonl"
    part_path = out_dir / f"{channel}{BACKFILL_PART_SUFFIX}"
    log_path = out_dir / f"{channel}_log.json"
    meta_path = out_dir / f"{channel}_meta.json"
    csv_path = out_dir / f"{channel}.csv"

    if not jsonl_path.exists():
        result["status"] = "missing"
        return result
    log = load_json(log_path)
    if backfill_done(log, until):
        result["status"] = "skipped"
        return result
    stats = scan_jsonl(jsonl_path)
    if not stats["n"]:
        result["status"] = "skipped"  # empty / blocked channel - nothing to start from
        return result

    repair_tail(part_path)
    part = scan_jsonl(part_path)
    offset_id = part["id_range"][0] if part["n"] else stats["id_range"][0]
    oldest_date = part["date_min"] or stats["date_min"]
    nothing_older = offset_id <= 1 or (until is not None and oldest_date and oldest_date <= iso(until))

    reached_end = nothing_older
    n_new = 0
    errors_list: list[str] = []
    fwd_resolved: dict[int, str] = {}
    if not nothing_older:
        try:
            entity = await resolve_entity(client, channel, out_dir, logger, max_flood_wait)
        except ResolveBlocked as e:
            result.update(status="resolve_blocked", flood_wait_seconds=e.seconds)
            return result
        except FloodStop as e:
            result.update(status="flood_stop", flood_wait_seconds=e.seconds)
            return result
        except (ValueError, TypeError, errors.RPCError) as e:
            logger.error(f"[{channel}] backfill: channel unavailable: {e}")
            result.update(status="unavailable", error=str(e))
            return result

        username = raw_username(entity) or channel
        fetch_ts = datetime.now(timezone.utc).isoformat()
        logger.info(f"[{channel}] backfill: older than message_id {offset_id}"
                    + (f", down to {until.date()}" if until else ", down to channel start")
                    + (f" (resuming, part has {part['n']})" if part["n"] else ""))
        with part_path.open("a", encoding="utf-8") as f:
            pbar = tqdm(desc=f"{channel} (backfill)", unit=" msg", dynamic_ncols=True)
            while True:
                try:
                    stopped_by_until = False
                    # no reverse: newest to oldest, id < offset_id
                    async for msg in client.iter_messages(entity, offset_id=offset_id):
                        if not isinstance(msg, Message):
                            continue
                        if until is not None and msg.date and msg.date < until:
                            stopped_by_until = True
                            break
                        row = row_from(msg, username, entity.id, fetch_ts)
                        fwd_id = row["fwd_from_id"]
                        if isinstance(fwd_id, int) and fwd_id not in fwd_resolved:
                            fwd_chat = getattr(getattr(msg, "forward", None), "chat", None)
                            fwd_uname = raw_username(fwd_chat) if fwd_chat is not None else None
                            if isinstance(fwd_uname, str):
                                fwd_resolved[fwd_id] = _norm(fwd_uname)
                        f.write(json.dumps(row, ensure_ascii=False) + "\n")
                        n_new += 1
                        offset_id = msg.id
                        pbar.update(1)
                    # end of history or reached --until
                    reached_end = True
                    if stopped_by_until:
                        logger.debug(f"[{channel}] backfill: reached {until.date()}")
                    break
                except errors.FloodWaitError as e:
                    if e.seconds > max_flood_wait:
                        errors_list.append(f"FloodWaitError({e.seconds}s) @ id<{offset_id}")
                        result.update(status="flood_stop", flood_wait_seconds=e.seconds)
                        break
                    logger.warning(f"[{channel}] backfill: FloodWait - waiting {e.seconds}s")
                    errors_list.append(f"FloodWaitError({e.seconds}s) @ id<{offset_id}")
                    await asyncio.sleep(e.seconds + 1)
                except (errors.ChannelPrivateError, errors.ChannelInvalidError) as e:
                    logger.error(f"[{channel}] backfill interrupted: {e}")
                    errors_list.append(str(e))
                    result.update(status="unavailable", error=str(e))
                    break
            pbar.close()
        merge_fwd_id_map(out_dir, fwd_resolved)

    if not reached_end:
        if result["status"] == "ok":
            result["status"] = "partial"
        result["n_new"] = n_new
        logger.warning(f"[{channel}] backfill incomplete (+{n_new}) - progress kept in "
                       f"{part_path.name}, re-run to continue")
        return result

    # --- merge: part (descending) reversed + existing file ---
    n_part = 0
    if part_path.exists() and part_path.stat().st_size:
        lines = [ln for ln in part_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        lines.reverse()
        n_part = len(lines)
        tmp = jsonl_path.with_name(jsonl_path.name + ".tmp")
        with tmp.open("w", encoding="utf-8") as out, jsonl_path.open(encoding="utf-8") as old:
            for ln in lines:
                out.write(ln + "\n")
            for ln in old:
                out.write(ln)
        tmp.replace(jsonl_path)
    if part_path.exists():
        part_path.unlink()

    stats = scan_jsonl(jsonl_path)
    log.update({
        "n_messages_total": stats["n"],
        "id_range": stats["id_range"],
        "gaps_count": stats["gaps"],
        "fetch_since": iso(until) if until else None,
        "backfill": {
            "complete": True,
            "until": iso(until) if until else None,
            "finished_utc": datetime.now(timezone.utc).isoformat(),
            "n_messages": n_part + (log.get("backfill") or {}).get("n_messages", 0),
            "errors": errors_list,
        },
    })
    with log_path.open("w", encoding="utf-8") as f:
        json.dump(log, f, ensure_ascii=False, indent=2)
    meta = load_json(meta_path)
    if meta:
        meta["fetch_range_from"] = stats["date_min"]
        meta["fetch_range_to"] = stats["date_max"]
        with meta_path.open("w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
    if n_part:
        generate_csv(jsonl_path, csv_path, logger)
    logger.info(f"[{channel}] backfill done: +{n_part} older, {stats['n']} total, "
                f"from {(stats['date_min'] or '')[:10]}")
    result.update(n_new=n_part, n_total=stats["n"])
    return result


# ---------------------------------------------------------------------------
# Telethon session: a *.session file (default) or a portable StringSession
# from .env (TG_SESSION_STRING) - see login_once.py.  Useful when the
# target machine (e.g. a VPS) does not receive the activation code.
# ---------------------------------------------------------------------------

def get_session(session_name: str) -> str | StringSession:
    session_string = os.getenv("TG_SESSION_STRING")
    if session_string:
        return StringSession(session_string)
    return session_name


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Fetch raw data from Telegram channels (SPEC_DATA_FORMAT.md)",
    )
    p.add_argument(
        "--channels", "-c", required=True, action="append", metavar="FILE",
        help="File with a channel list (one channel per line; @name, name or t.me/name). "
             "Can be given several times to combine multiple files.",
    )
    p.add_argument(
        "--out-dir", "-o", default="data", metavar="DIR",
        help="Directory for output files (default: data)",
    )
    p.add_argument(
        "--session", default=SESSION_NAME, metavar="NAME",
        help=f"Telethon session file name (default: {SESSION_NAME})",
    )
    p.add_argument(
        "--limit", "-n", type=int, default=None, metavar="N",
        help="Fetch at most N new messages per channel (useful to quickly check "
             "everything works). Default: no limit - full history. A later run "
             "without --limit continues from where the limit was reached.",
    )
    p.add_argument(
        "--since", type=parse_date, default=None, metavar="YYYY-MM-DD",
        help="Fetch only messages from this date onwards (applies to channels "
             "fetched from scratch). Older history will NOT be pulled later by "
             "resuming; extend it with --backfill.",
    )
    p.add_argument(
        "--until", type=parse_date, default=None, metavar="YYYY-MM-DD",
        help="Fetch only messages up to this date, inclusive (day-level window with --since).",
    )
    p.add_argument(
        "--max-flood-wait", type=int, default=DEFAULT_MAX_FLOOD_WAIT, metavar="S",
        help=f"Abort if Telegram asks to wait longer than S seconds "
             f"(default {DEFAULT_MAX_FLOOD_WAIT})",
    )
    p.add_argument(
        "--backfill", action="store_true",
        help="After fetching newer messages, also pull history OLDER than the "
             "oldest stored message (e.g. after an earlier --since). Resumable.",
    )
    p.add_argument(
        "--backfill-until", type=parse_date, default=None, metavar="YYYY-MM-DD",
        help="Backfill only down to this date (default: to the channel start)",
    )
    return p.parse_args()


async def main() -> None:
    load_dotenv()
    logger = setup_logging()
    args = parse_args()

    api_id_raw = os.getenv("API_ID")
    api_hash = os.getenv("API_HASH")
    if not api_id_raw or not api_hash:
        logger.critical("Missing API_ID or API_HASH in the .env file - aborting.")
        return
    api_id = int(api_id_raw)

    channel_files = [Path(p) for p in args.channels]
    missing = [str(p) for p in channel_files if not p.exists()]
    if missing:
        logger.critical(f"Channel files not found: {missing}")
        return

    channels = load_channels(channel_files)
    logger.info(f"Loaded {len(channels)} channels from {[str(p) for p in channel_files]}: {channels}")

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.limit is not None:
        logger.info(f"Test mode: limit {args.limit} messages/channel")

    session = get_session(args.session)
    if isinstance(session, StringSession):
        logger.info("Using TG_SESSION_STRING from .env (StringSession) - no phone login")

    async with TelegramClient(session, api_id, api_hash) as client:
        blocked: list[str] = []
        for ch in channels:
            res = await fetch_channel(client, ch, out_dir, logger, limit=args.limit,
                                      since=args.since, until=args.until,
                                      max_flood_wait=args.max_flood_wait)
            if res["status"] == "ok" and args.backfill:
                res = await backfill_channel(client, ch, out_dir, logger,
                                             until=args.backfill_until,
                                             max_flood_wait=args.max_flood_wait)
            if res["status"] == "resolve_blocked":
                blocked.append(ch)
                continue
            if res["status"] == "flood_stop":
                logger.error("Interrupted by a long FloodWait - the rest of the list will be "
                             "fetched on the next run.")
                break

        if blocked:
            log_resolve_blocked(logger, blocked)

    logger.info("All channels processed.")

    # The link graph (mentions + forwards) is recomputed from scratch over
    # the WHOLE out_dir (not only channels from this run) - same as
    # _meta.json/_log.json/.csv, so it always reflects the current state
    # of the data.  See link_graph.py.
    logger.info("Building the channel-link graph...")
    links_path = build_link_graph(out_dir)
    logger.info(f"Link graph saved: {links_path}")

    # Newly discovered channels (mentioned/forwarded but not yet tracked)
    # - candidates for extending the --channels list.  See
    # discover_channels.py.
    logger.info("Looking for newly discovered channels...")
    discovered_path = discover_channels_run(out_dir, channel_files)
    logger.info(f"Discovered-channel list saved: {discovered_path}")


if __name__ == "__main__":
    asyncio.run(main())
