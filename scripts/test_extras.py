"""
Tests of the extra fetching features (no Telegram connection):
  - history backfill (fetch_raw.backfill_channel), incl. resuming after an
    interruption,
  - fetch_since / fetch_until and the date range in _log/_meta on resume (--refresh),
  - date-window fetching (--since / --until),
  - language-focused crawl (crawl.focus_crawl),
  - comments with pseudonymization (fetch_comments.py), both modes,
  - snapshot and deleted/edited post detection (fetch_snapshot.py),
  - media sampling (fetch_media.py),
  - date filtering in network analysis (analyze_network.py).

Run:  python test_extras.py
"""
from __future__ import annotations

import asyncio
import csv
import json
import logging
import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

# crawl.py / fetch_raw.py live in the project root, shared modules in scripts/.
ROOT = Path(__file__).resolve().parent.parent
for _p in (str(ROOT), str(ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from telethon import errors
from telethon.tl.types import (
    Channel, Message, MessageEntityMention, MessageFwdHeader, MessageReplies,
    MessageReplyHeader, PeerChannel, PeerUser, User,
)

import analyze_network
import crawl
import dedupe_channels
import fetch_comments
import fetch_media
import fetch_raw
import fetch_snapshot

LOG = logging.getLogger("test_extras")
T0 = datetime(2021, 6, 1, tzinfo=timezone.utc)


def chan(cid, username, megagroup=False):
    return Channel(id=cid, title=f"Title {username}", photo=None, date=T0,
                   username=username, megagroup=megagroup, broadcast=not megagroup)


def msg(cid, mid, text="text", days=0, **kw):
    return Message(id=mid, peer_id=PeerChannel(cid), date=T0 + timedelta(days=days),
                   message=text, **kw)


def mention(cid, mid, target, text_prefix="see"):
    text = f"{text_prefix} @{target}"
    return msg(cid, mid, text, entities=[MessageEntityMention(offset=len(text_prefix) + 1,
                                                              length=len(target) + 1)])


class FakeClient:
    """Minimal client: get_entity, GetFullChannel, iter_messages,
    get_messages, download_media.  flood_after[cid]=n -> FloodWait after
    n messages (once)."""

    def __init__(self, entities, messages, linked=None, replies=None, private_groups=(),
                 flood_after=None, flood_seconds=99999):
        self.entities, self.messages = entities, messages
        self.linked = linked or {}
        self.replies = replies or {}
        self.private_groups = set(private_groups)
        self.flood_after = dict(flood_after or {})
        self.flood_seconds = flood_seconds

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get_entity(self, name):
        if name not in self.entities:
            raise ValueError(f'No user has "{name}" as username')
        return self.entities[name]

    async def __call__(self, request):
        ent = request.channel
        linked = self.linked.get(ent.id)
        chats = [linked] if linked is not None else []
        return SimpleNamespace(full_chat=SimpleNamespace(
            about="", participants_count=100, linked_chat_id=linked.id if linked else None),
            chats=chats)

    async def iter_messages(self, entity, reverse=False, min_id=0, offset_id=0,
                            offset_date=None, reply_to=None, limit=None):
        if reply_to is not None:
            for m in self.replies.get((entity.id, reply_to), []):
                yield m
            return
        if entity.id in self.private_groups:
            raise errors.ChannelPrivateError(request=None)
        ms = sorted(self.messages.get(entity.id, []), key=lambda m: m.id)
        if reverse:
            ms = [m for m in ms if m.id > min_id and (offset_date is None or m.date >= offset_date)]
        else:
            ms = [m for m in reversed(ms) if not offset_id or m.id < offset_id]
        for i, m in enumerate(ms):
            if self.flood_after.get(entity.id) == i:
                del self.flood_after[entity.id]
                raise errors.FloodWaitError(request=None, capture=self.flood_seconds)
            yield m

    async def get_messages(self, entity, ids):
        by_id = {m.id: m for m in self.messages.get(entity.id, [])}
        return [by_id.get(i) for i in ids]

    async def download_media(self, message, file, thumb=None):
        Path(file).write_bytes(f"img{message.id}-{thumb}".encode())
        return file


def read_jsonl(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


# ---------------------------------------------------------------------------

def test_backfill_and_refresh(tmp: Path) -> None:
    out = tmp / "bf"
    ents = {"kan": chan(1, "Kan")}
    all_msgs = {1: [msg(1, i, f"post {i}", days=i * 60) for i in range(1, 11)]}  # 2021-07 .. 2023-02
    since = T0 + timedelta(days=330)  # ~2022-04: only ids >= 6 fetched

    client = FakeClient(ents, all_msgs)
    r = asyncio.run(fetch_raw.fetch_channel(client, "kan", out, LOG, since=since))
    assert r["n_total"] == 5, r
    log = json.loads((out / "kan_log.json").read_text(encoding="utf-8"))
    assert log["fetch_since"] is not None

    # --refresh (resume) must not erase fetch_since, and the date range
    # covers the whole file
    all_msgs[1].append(msg(1, 11, "new", days=700))
    asyncio.run(fetch_raw.fetch_channel(client, "kan", out, LOG, since=since))
    log = json.loads((out / "kan_log.json").read_text(encoding="utf-8"))
    meta = json.loads((out / "kan_meta.json").read_text(encoding="utf-8"))
    assert log["fetch_since"] is not None, "refresh erased fetch_since"
    assert meta["fetch_range_from"].startswith("2022"), meta["fetch_range_from"]

    # backfill interrupted by a FloodWait (longer than the limit) after 2 messages
    client_fw = FakeClient(ents, all_msgs, flood_after={1: 2})
    r = asyncio.run(fetch_raw.backfill_channel(client_fw, "kan", out, LOG, max_flood_wait=60))
    assert r["status"] == "flood_stop", r
    part = out / f"kan{fetch_raw.BACKFILL_PART_SUFFIX}"
    assert part.exists() and len(read_jsonl(part)) == 2
    # simulate a truncated write: an incomplete last line
    with part.open("a", encoding="utf-8") as f:
        f.write('{"message_id": 3, "trunca')

    # resume finishes without duplicates, ascending order
    r = asyncio.run(fetch_raw.backfill_channel(client, "kan", out, LOG))
    assert r["status"] == "ok" and r["n_new"] == 5, r
    ids = [x["message_id"] for x in read_jsonl(out / "kan.jsonl")]
    assert ids == list(range(1, 12)), ids
    assert not part.exists()
    log = json.loads((out / "kan_log.json").read_text(encoding="utf-8"))
    assert log["fetch_since"] is None and log["backfill"]["complete"]
    assert log["n_messages_total"] == 11 and log["gaps_count"] == 0
    meta = json.loads((out / "kan_meta.json").read_text(encoding="utf-8"))
    assert meta["fetch_range_from"].startswith("2021")
    with (out / "kan.csv").open(encoding="utf-8-sig") as f:
        assert len(list(csv.DictReader(f))) == 11

    # second time: nothing to do, no API calls
    r = asyncio.run(fetch_raw.backfill_channel(FakeClient({}, {}), "kan", out, LOG))
    assert r["status"] == "skipped", r
    # refresh after a backfill keeps the backfill record
    asyncio.run(fetch_raw.fetch_channel(client, "kan", out, LOG))
    log = json.loads((out / "kan_log.json").read_text(encoding="utf-8"))
    assert log["backfill"]["complete"] and log["fetch_since"] is None

    # backfill with --until: only down to that date
    out2 = tmp / "bf2"
    asyncio.run(fetch_raw.fetch_channel(client, "kan", out2, LOG, since=since))
    until = T0 + timedelta(days=200)
    r = asyncio.run(fetch_raw.backfill_channel(client, "kan", out2, LOG, until=until))
    ids = [x["message_id"] for x in read_jsonl(out2 / "kan.jsonl")]
    assert ids == list(range(4, 12)), ids
    r = asyncio.run(fetch_raw.backfill_channel(FakeClient({}, {}), "kan", out2, LOG, until=until))
    assert r["status"] == "skipped"
    print("OK  backfill + refresh")


def test_date_window(tmp: Path) -> None:
    """--since + --until fetch exactly the window (both ends inclusive)."""
    out = tmp / "win"
    ents = {"kan": chan(1, "Kan")}
    all_msgs = {1: [msg(1, i, f"post {i}", days=i * 60) for i in range(1, 11)]}
    client = FakeClient(ents, all_msgs)
    since = T0 + timedelta(days=330)   # ~2022-04-27
    until = T0 + timedelta(days=520)   # ~2022-11-03 -> ids 6, 7, 8
    r = asyncio.run(fetch_raw.fetch_channel(client, "kan", out, LOG, since=since, until=until))
    ids = [x["message_id"] for x in read_jsonl(out / "kan.jsonl")]
    assert ids == [6, 7, 8], ids
    assert r["n_total"] == 3, r
    log = json.loads((out / "kan_log.json").read_text(encoding="utf-8"))
    assert log["fetch_since"] is not None and log["fetch_until"] is not None
    print("OK  date window (--since/--until)")


def test_focus(tmp: Path) -> None:
    out = tmp / "focus"
    # Polish text as DATA here: the focus mode detects the language layer
    # by Polish diacritics, so the sample posts must contain them.
    PL = "Wiadomość źródłowa"
    names = ["pl_a", "pl_b", "pl_c", "pl_d", "ru_y", "ru_q", "ru_x"]
    ents = {n: chan(10 + i, n) for i, n in enumerate(names)}
    cid = {n: ents[n].id for n in names}

    def ms(owner, targets, polish=True):
        prefix = PL if polish else "Новости"
        return [mention(cid[owner], i + 1, t, prefix) for i, t in enumerate(targets)]

    messages = {
        cid["pl_a"]: ms("pl_a", ["pl_c", "pl_c", "ru_y", "ru_x", "pl_d", "pl_d"]),
        cid["pl_b"]: ms("pl_b", ["pl_c", "ru_y", "ru_y"]),
        cid["pl_c"]: ms("pl_c", ["pl_d", "ru_q", "ru_q"]),
        cid["pl_d"]: ms("pl_d", ["ru_x"]),
        cid["ru_y"]: ms("ru_y", ["ru_q", "ru_q", "ru_q"], polish=False),
        cid["ru_q"]: [], cid["ru_x"]: [],
    }
    seeds = tmp / "focus_seeds.txt"
    seeds.write_text("pl_a\npl_b\n", encoding="utf-8")
    fake = FakeClient(ents, messages)
    crawl.TelegramClient = lambda *a, **k: fake
    crawl.get_session = lambda name: name
    args = SimpleNamespace(
        seeds=[str(seeds)], out_dir=str(out), depth=0, max_per_level=20, min_mentions=3,
        min_sources=1, link_types="mention,forward", include_groups=False, since=None,
        until=None, since_seeds=False, until_seeds=False, limit=None, refresh=False,
        reexpand=False, max_flood_wait=900,
        session="x", focus_lang="pl", focus_seeds=[], focus_min_share=0.3, focus_rounds=3,
        focus_max_per_round=40, focus_min_sources=2, focus_min_mentions=2, focus_since=None,
        focus_until=None, backfill=False, backfill_until=None, backfill_min_depth=0,
    )
    assert asyncio.run(crawl.crawl(args, LOG))
    st = json.loads((out / "crawl_state.json").read_text(encoding="utf-8"))["nodes"]
    assert st["pl_c"]["crawl_mode"] == "focus" and st["pl_c"]["focus_round"] == 1
    assert st["pl_c"]["status"] == "done" and st["pl_c"]["depth"] == 1
    assert st["ru_y"]["focus_round"] == 1, "pointed at by 2 PL channels"
    assert st["ru_x"]["focus_round"] == 3, "ru_x: the second source (pl_d) only in round 3"
    assert st["pl_d"]["focus_round"] == 2, "pl_d enters only when pl_c becomes a source"
    # ru_q is pointed at by pl_c and ru_y - but ru_y is not a PL channel, so it has 1 source
    assert "ru_q" not in st, "a Russian channel cannot be a focus source"
    assert st["pl_a"]["lang_share"]["pl"] == 1.0 and st["ru_y"]["lang_share"]["pl"] == 0.0
    assert crawl.lang_channels(out, "pl", 0.3) == ["pl_a", "pl_b", "pl_c", "pl_d"]
    # re-run after completion: no new rounds or channels
    n_before = len(st)
    assert asyncio.run(crawl.crawl(args, LOG))
    st2 = json.loads((out / "crawl_state.json").read_text(encoding="utf-8"))["nodes"]
    assert len(st2) == n_before, "a restart must not schedule further rounds"
    # interruption after round 2 (nodes pending): restart delivers exactly round 3
    for ch in ("ru_x",):
        st2.pop(ch)
        for p in out.glob(f"{ch}*"):  # a channel with a file is excluded from selection
            p.unlink()
    st2["pl_d"]["status"] = "pending"
    state = crawl.load_state(out)
    state["nodes"] = st2
    crawl.save_state(out, state)
    assert asyncio.run(crawl.crawl(args, LOG))
    st3 = json.loads((out / "crawl_state.json").read_text(encoding="utf-8"))["nodes"]
    assert st3["pl_d"]["status"] == "done" and len(st3) == n_before
    assert st3["ru_x"]["focus_round"] == 3
    crawl.finalize(args, LOG)
    with (out / "crawl_nodes.csv").open(encoding="utf-8-sig") as f:
        assert {r["channel"]: r for r in csv.DictReader(f)}["pl_c"]["crawl_mode"] == "focus"
    print("OK  focus crawl")


def test_comments(tmp: Path) -> None:
    out = tmp / "comm"
    out.mkdir()
    kan = chan(1, "kan")
    grp = chan(500, "kan_chat", megagroup=True)
    user = User(id=777001, username="jan_private", first_name="Jan", bot=False)
    bot = User(id=888, username="spam_bot", bot=True)
    other = chan(42, "other_channel")

    copy = Message(id=10, peer_id=PeerChannel(500), date=T0, message="channel post",
                   fwd_from=MessageFwdHeader(date=T0, from_id=PeerChannel(1), channel_post=5))
    c1 = Message(id=11, peer_id=PeerChannel(500), date=T0, message="source: t.me/xyz",
                 from_id=PeerUser(777001), reply_to=MessageReplyHeader(reply_to_msg_id=10))
    c1._sender = user
    c2 = Message(id=12, peer_id=PeerChannel(500), date=T0, message="reply",
                 from_id=PeerUser(888), reply_to=MessageReplyHeader(reply_to_msg_id=11, reply_to_top_id=10))
    c2._sender = bot
    c3 = Message(id=13, peer_id=PeerChannel(500), date=T0, message="as a channel",
                 from_id=PeerChannel(42), reply_to=MessageReplyHeader(reply_to_msg_id=10))
    c3._sender = other
    fake = FakeClient({"kan": kan}, {500: [copy, c1, c2, c3]}, linked={1: grp})
    os.environ["COMMENTS_SALT"] = "test-salt"
    salt = fetch_comments.get_salt()

    r = asyncio.run(fetch_comments.fetch_comments(fake, "kan", out, LOG, None, None, salt, 900, 100, False))
    assert r["status"] == "ok" and r["n_new"] == 4, r
    rows = read_jsonl(out / "comments" / "kan_comments.jsonl")
    by = {x["comment_id"]: x for x in rows}
    assert by[10]["is_channel_post_copy"] and by[10]["thread_post_id"] == 5
    assert by[11]["thread_post_id"] == 5 and by[12]["thread_post_id"] == 5
    assert by[11]["author_type"] == "user" and len(by[11]["author_hash"]) == 16
    assert by[12]["author_type"] == "bot"
    assert by[13]["author_type"] == "channel" and by[13]["author_channel"] == "other_channel"
    raw = (out / "comments" / "kan_comments.jsonl").read_text(encoding="utf-8")
    assert "777001" not in raw and "jan_private" not in raw and "Jan" not in raw, "personal data!"
    # resume: a new comment under an old post (thread recognized from the stored map)
    c4 = Message(id=14, peer_id=PeerChannel(500), date=T0, message="later",
                 from_id=PeerUser(777001), reply_to=MessageReplyHeader(reply_to_msg_id=10))
    fake.messages[500].append(c4)
    r = asyncio.run(fetch_comments.fetch_comments(fake, "kan", out, LOG, None, None, salt, 900, 100, False))
    rows = read_jsonl(out / "comments" / "kan_comments.jsonl")
    assert r["n_new"] == 1 and rows[-1]["thread_post_id"] == 5
    assert rows[-1]["author_hash"] == by[11]["author_hash"], "same author = same pseudonym"

    # post-by-post mode when the group history is private
    out2 = tmp / "comm2"
    out2.mkdir()
    posts = [msg(1, 5, "post", replies=MessageReplies(replies=2, replies_pts=0)),
             msg(1, 6, "no comments")]
    with (out2 / "kan.jsonl").open("w", encoding="utf-8") as f:
        for p in posts:
            f.write(json.dumps(fetch_raw.row_from(p, "kan", 1, "x"), ensure_ascii=False) + "\n")
    fake2 = FakeClient({"kan": kan}, {}, linked={1: grp}, private_groups={500},
                       replies={(1, 5): [c1, c2]})
    r = asyncio.run(fetch_comments.fetch_comments(fake2, "kan", out2, LOG, None, None, salt, 900, 100, False))
    rows = read_jsonl(out2 / "comments" / "kan_comments.jsonl")
    log = json.loads((out2 / "comments" / "kan_comments_log.json").read_text(encoding="utf-8"))
    assert log["mode"] == "replies_api" and len(rows) == 2
    assert all(x["thread_post_id"] == 5 and x["source"] == "replies_api" for x in rows)

    # channel without a discussion group
    out3 = tmp / "comm3"
    r = asyncio.run(fetch_comments.fetch_comments(FakeClient({"kan": kan}, {}), "kan", out3, LOG,
                                                  None, None, salt, 900, 100, False))
    assert r["status"] == "no_comments"
    print("OK  comments")


def test_snapshot(tmp: Path) -> None:
    out = tmp / "snap"
    kan = chan(1, "kan")
    orig = [msg(1, i, f"post {i}", days=i) for i in range(1, 6)]
    client = FakeClient({"kan": kan}, {1: orig})
    asyncio.run(fetch_raw.fetch_channel(client, "kan", out, LOG))
    now = [m for m in orig if m.id != 3]
    now[2] = msg(1, 4, "post 4 EDITED", days=4, edit_date=T0 + timedelta(days=30))
    now.append(msg(1, 6, "new", days=6))
    client2 = FakeClient({"kan": kan}, {1: now})
    asyncio.run(fetch_snapshot.snapshot_channel(client2, "kan", out, LOG, None, 900, "20261212"))
    with (out / "snapshots" / "kan_20261212_changes.csv").open(encoding="utf-8-sig") as f:
        ch = {int(r["message_id"]): r["change"] for r in csv.DictReader(f)}
    assert ch == {3: "deleted", 4: "text_changed"}, ch
    log = json.loads((out / "snapshots" / "kan_20261212_log.json").read_text(encoding="utf-8"))
    assert log["n_snapshot"] == 5 and log["n_new_after_first_fetch"] == 1
    assert len(read_jsonl(out / "kan.jsonl")) == 5, "the original file must stay untouched"
    # --since: posts before the boundary are not compared (they must not
    # pretend to be deleted)
    asyncio.run(fetch_snapshot.snapshot_channel(client2, "kan", out, LOG, None, 900, "20261213",
                                                since=T0 + timedelta(days=4)))
    with (out / "snapshots" / "kan_20261213_since20210605_changes.csv").open(encoding="utf-8-sig") as f:
        ch = {int(r["message_id"]): r["change"] for r in csv.DictReader(f)}
    assert ch == {4: "text_changed"}, ch
    # a fresher fuller snapshot suffices; an unfinished one from yesterday is finished
    sdir = out / "snapshots"
    r = asyncio.run(fetch_snapshot.snapshot_channel(client2, "kan", out, LOG, 60, 900, "20261214", max_age_days=7))
    assert r["status"] == "skipped" and not list(sdir.glob("*20261214*"))
    for p in sdir.glob("kan_2026121[23]*"):
        p.unlink()
    rows = [fetch_raw.row_from(m, "kan", 1, "x") for m in now[:2]]
    (sdir / "kan_20261213.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    asyncio.run(fetch_snapshot.snapshot_channel(client2, "kan", out, LOG, None, 900, "20261214", max_age_days=7))
    assert [r["message_id"] for r in read_jsonl(sdir / "kan_20261213.jsonl")] == [1, 2, 4, 5, 6]
    assert (sdir / "kan_20261213_log.json").exists() and not list(sdir.glob("*20261214*"))
    print("OK  snapshot")


def test_media(tmp: Path) -> None:
    out = tmp / "media"
    out.mkdir()
    kan = chan(1, "kan")
    rows, msgs = [], []
    for i in range(1, 41):
        m = msg(1, i, "x", days=i)            # 40 days -> 2 months
        rows.append(dict(fetch_raw.row_from(m, "kan", 1, "x"),
                         media_type="photo" if i % 2 else "video"))
        msgs.append(SimpleNamespace(id=i, media=object()) if i != 3 else None)
    with (out / "kan.jsonl").open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    s1 = fetch_media.sample_posts(out / "kan.jsonl", {"photo", "video"}, 5, 42, "kan", None, None)
    s2 = fetch_media.sample_posts(out / "kan.jsonl", {"photo", "video"}, 5, 42, "kan", None, None)
    assert s1 == s2 and len(s1) == 10, "reproducible sampling, 5 per month"
    fake = FakeClient({"kan": kan}, {1: []})
    fake.messages[1] = [m for m in msgs if m]
    asyncio.run(fetch_media.media_channel(fake, "kan", out, LOG, {"photo", "video"}, 30, 42, None, None, 900))
    with (out / "media" / "kan_manifest.csv").open(encoding="utf-8-sig") as f:
        man = list(csv.DictReader(f))
    st = {int(r["message_id"]): r["status"] for r in man}
    assert st[3] == "deleted" and sum(v == "ok" for v in st.values()) == 39
    vid = next(r for r in man if r["media_type"] == "video")
    assert (out / "media" / vid["file"]).read_bytes().endswith(b"-1"), "video = thumbnail"
    # a second run fetches nothing
    asyncio.run(fetch_media.media_channel(fake, "kan", out, LOG, {"photo", "video"}, 30, 42, None, None, 900))
    with (out / "media" / "kan_manifest.csv").open(encoding="utf-8-sig") as f:
        assert len(list(csv.DictReader(f))) == 40
    print("OK  media")


def test_network_window(tmp: Path) -> None:
    """Network analysis counts only posts inside the date window."""
    out = tmp / "net"
    ents = {"kan_a": chan(1, "kan_a"), "kan_b": chan(2, "kan_b")}
    old, new = 0, 300                       # 2021-06-01 and 2022-03-28
    def at(cid, mid, target, days):
        m = mention(cid, mid, target)
        m.date = T0 + timedelta(days=days)
        return m
    edge = msg(1, 9, "see @kan_b", entities=[MessageEntityMention(offset=4, length=6)])
    edge.date = datetime(2022, 1, 1, tzinfo=timezone.utc)      # exactly the boundary: included
    before = msg(1, 8, "see @kan_b", entities=[MessageEntityMention(offset=4, length=6)])
    before.date = datetime(2021, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
    msgs = {1: [at(1, i, "kan_b", old) for i in range(1, 6)] + [before, edge, at(1, 10, "kan_b", new)],
            2: [at(2, 1, "kan_a", old)]}
    client = FakeClient(ents, msgs)
    for ch in ents:
        asyncio.run(fetch_raw.fetch_channel(client, ch, out, LOG))
    full = crawl.build_link_graph(out).read_bytes()

    def results():
        with (out / "analysis" / "edges_metrics.csv").open(encoding="utf-8-sig") as f:
            e = {(r["source"], r["target"]): int(r["weight"]) for r in csv.DictReader(f) if r.get("target")}
        with (out / "analysis" / "nodes_metrics.csv").open(encoding="utf-8-sig") as f:
            return e, {r["channel"]: r for r in csv.DictReader(f)}

    analyze_network.run(out, 3, 5, 150, since="2022-01-01")   # window from the boundary
    e, n = results()
    assert e == {("kan_a", "kan_b"): 2}, e
    assert n["kan_a"]["n_messages"] == "2" and n["kan_a"]["n_messages_all"] == "8"
    assert n["kan_b"]["n_messages"] == "0"
    assert "posts from 2022-01-01" in (out / "analysis" / "report.md").read_text(encoding="utf-8")
    analyze_network.run(out, 3, 5, 150)                       # whole history, despite the cache
    e, n = results()
    assert e == {("kan_a", "kan_b"): 8, ("kan_b", "kan_a"): 1}, e
    assert (out / "channel_links.csv").read_bytes() == full, "the crawl's file stays untouched"
    print("OK  date filter in network analysis")


def test_resolve_without_names(tmp: Path) -> None:
    """A real Telethon client with a stubbed connection: no name lookup
    for channels known from _meta.json or the session."""
    from telethon import TelegramClient, functions
    from telethon.sessions import SQLiteSession

    out = tmp / "res"
    out.mkdir()
    known, seen, renamed = chan(1, "known"), chan(2, "from_session"), chan(3, "new_name")
    for c in (known, seen, renamed):
        c.access_hash = 1000 + c.id
    online = {c.id: c for c in (known, seen, renamed)}
    sent = []

    class Offline(TelegramClient):
        async def __call__(self, request, *a, **k):
            sent.append(type(request).__name__)
            if isinstance(request, functions.channels.GetChannelsRequest):
                return SimpleNamespace(chats=[online[c.channel_id] for c in request.id])
            if isinstance(request, functions.contacts.ResolveUsernameRequest):
                raise errors.FloodWaitError(request=None, capture=66294)
            raise AssertionError(request)

    async def scenario():
        session = SQLiteSession(str(tmp / "test"))
        session.process_entities(SimpleNamespace(users=[], chats=[known, seen]))
        old = chan(3, "old_name")
        old.access_hash = 1003
        session.process_entities(SimpleNamespace(users=[], chats=[old]))
        client = Offline(session, 1, "x")
        (out / "other_name_meta.json").write_text('{"channel_id": 1}', encoding="utf-8")
        e = await fetch_raw.resolve_entity(client, "other_name", out, LOG, 900)
        assert e.id == 1                               # via channel_id from meta
        e = await fetch_raw.resolve_entity(client, "from_session", out, LOG, 900)
        assert e.id == 2                               # via the name from the session
        assert sent == ["GetChannelsRequest"] * 2, sent
        sent.clear()
        for name in ("old_name", "unknown"):           # stale name / unknown name
            try:
                await fetch_raw.resolve_entity(client, name, out, LOG, 900)
                raise AssertionError("should have raised ResolveBlocked")
            except fetch_raw.ResolveBlocked as ex:
                assert ex.seconds > 60000
        # block remembered: the second time it does not ask for the name again
        assert sent.count("ResolveUsernameRequest") == 1, sent
        session.close()

    asyncio.run(scenario())
    assert fetch_raw.resolve_block_until() > datetime.now(timezone.utc)
    print("OK  identifiers instead of names")


def test_blocked_crawl_continues(tmp: Path) -> None:
    """Name block: the channel is postponed, the rest is fetched, the
    focus round does not continue; after the block the same command
    finishes the work."""
    out = tmp / "blk"
    seeds = tmp / "blk_seeds.txt"
    seeds.write_text("kan_a\nkan_b\n", encoding="utf-8")
    ents = {"kan_a": chan(1, "kan_a"), "kan_b": chan(2, "kan_b")}

    class Blocking(FakeClient):
        blocked = {"kan_a"}

        async def get_entity(self, name):
            if name in self.blocked:
                raise errors.FloodWaitError(request=None, capture=66294)
            return await super().get_entity(name)

    fetch_raw.RESOLVE_BLOCK_FILE.unlink(missing_ok=True)
    fake = Blocking(ents, {1: [msg(1, 1)], 2: [msg(2, 1)]})
    crawl.TelegramClient = lambda *a, **k: fake
    crawl.get_session = lambda name: name
    args = SimpleNamespace(
        seeds=[str(seeds)], out_dir=str(out), depth=0, max_per_level=20, min_mentions=3,
        min_sources=1, link_types="mention,forward", include_groups=False, since=None,
        until=None, since_seeds=False, until_seeds=False, limit=None, refresh=True,
        refresh_max_age=20, reexpand=False,
        max_flood_wait=900, session="x", focus_lang=None, focus_seeds=[], backfill=False)
    # kan_b was fetched earlier in the session: we simulate bypassing the name lookup
    real = fetch_raw.resolve_entity

    async def resolve(client, channel, *a):
        return ents[channel] if channel == "kan_b" else await real(client, channel, *a)
    fetch_raw.resolve_entity = resolve
    try:
        asyncio.run(crawl.crawl(args, LOG))
        st = crawl.load_state(out)["nodes"]
        assert st["kan_a"]["status"] == "pending" and st["kan_b"]["status"] == "done", st
        fetch_raw.RESOLVE_BLOCK_FILE.unlink()
        fake.blocked = set()
        stamp = st["kan_b"]["updated_utc"]
        assert asyncio.run(crawl.crawl(args, LOG))
        st = crawl.load_state(out)["nodes"]
        assert st["kan_a"]["status"] == "done"
        assert st["kan_b"]["updated_utc"] == stamp, "--refresh-max-age skips freshly refreshed channels"
    finally:
        fetch_raw.resolve_entity = real
    print("OK  a name block does not stop fetching")


def test_duplicates(tmp: Path) -> None:
    out = tmp / "dup"
    e = chan(7, "new")
    c = chan(8, "quotes")
    both = msg(8, 3, "@old and @new", entities=[MessageEntityMention(offset=0, length=5),
                                                MessageEntityMention(offset=9, length=5)])
    client = FakeClient({"old": e, "new": e, "quotes": c},
                        {7: [msg(7, 1), msg(7, 2)], 8: [mention(8, 1, "old"), mention(8, 2, "new"), both]})
    asyncio.run(fetch_raw.fetch_channel(client, "quotes", out, LOG))
    asyncio.run(fetch_raw.fetch_channel(client, "old", out, LOG))
    # 1) automatic detection at fetch time
    r = asyncio.run(fetch_raw.fetch_channel(client, "new", out, LOG))
    assert r["status"] == "duplicate" and r["duplicate_of"] == "old"
    assert not (out / "new.jsonl").exists()
    (out / "channel_aliases.json").unlink()
    # 2) an old duplicate on disk: post 1 only in "old", post 3 only in "new"
    for sfx in (".jsonl", "_meta.json", "_log.json"):
        shutil.copy(out / f"old{sfx}", out / f"new{sfx}")
    rows = read_jsonl(out / "new.jsonl")
    with (out / "new.jsonl").open("w", encoding="utf-8") as f:
        for row in (rows[1], dict(rows[1], message_id=3)):
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    crawl.save_state(out, {"expanded_levels": [], "nodes": {
        "old": {"depth": 1, "status": "done", "discovered_from": ["x"], "n_messages": 2},
        "new": {"depth": 4, "status": "done", "discovered_from": ["y"], "n_messages": 2}}})
    assert dedupe_channels.find_duplicates(out) == [("new", ["old"])]
    assert dedupe_channels.merge_duplicate(out, "new", "old", crawl.load_state(out)) == 1
    assert [x["message_id"] for x in read_jsonl(out / "new.jsonl")] == [1, 2, 3]
    assert not (out / "old.jsonl").exists() and (out / "_duplicates" / "old.jsonl").exists()
    st = crawl.load_state(out)["nodes"]
    assert st["old"]["status"] == "duplicate" and st["new"]["depth"] == 1
    assert dedupe_channels.find_duplicates(out) == []
    # both names count in the graph as one channel; a post with both - once
    with crawl.build_link_graph(out).open(encoding="utf-8-sig") as f:
        e = {(r["source"], r["target"]): int(r["weight"]) for r in csv.DictReader(f)}
    assert e == {("quotes", "new"): 3}, e
    print("OK  channel duplicates")


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    os.environ.setdefault("API_ID", "1")
    os.environ.setdefault("API_HASH", "x")
    tmp = Path(tempfile.mkdtemp())
    cwd = os.getcwd()
    try:
        os.chdir(tmp)  # .comments_salt etc. do not land in the repository
        test_backfill_and_refresh(tmp)
        test_date_window(tmp)
        test_focus(tmp)
        test_comments(tmp)
        test_snapshot(tmp)
        test_media(tmp)
        test_network_window(tmp)
        test_duplicates(tmp)
        test_resolve_without_names(tmp)
        test_blocked_crawl_continues(tmp)
        print("OK - test_extras: all assertions passed")
    finally:
        os.chdir(cwd)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
