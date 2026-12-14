"""
Test crawl.py on a simulated channel network (no Telegram connection).

Network:
  seed_a  --mention x5-->  kanal_b
  seed_a  --mention x1-->  kanal_rare         (below threshold 3)
  seed_a  --mention x5-->  payments_bot       (bot name - filtered out)
  seed_a  --forward x3-->  kanal_fwd          (outside corpus, name from msg.forward.chat)
  kanal_b --mention x4-->  kanal_d
  kanal_b --mention x3-->  jan_kowalski       (user -> not_channel)
  kanal_b --mention x3-->  grupa_czat         (megagroup -> group_skipped)
  kanal_b --mention x3-->  Seed_A (capital letters!) (already in crawl)
  kanal_d --mention x9-->  kanal_e            (level 3 - beyond --depth 2)

Run:  python test_crawl.py
"""
from __future__ import annotations

import asyncio
import csv
import json
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
for _p in (str(ROOT), str(ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from telethon.tl.types import (  # noqa: E402
    Channel, Message, MessageEntityMention, MessageFwdHeader, PeerChannel, User,
)

import crawl  # noqa: E402
import fetch_raw  # noqa: E402
from link_graph import build_link_graph, load_fwd_id_map  # noqa: E402

DATE = datetime(2025, 1, 1, tzinfo=timezone.utc)


def chan(cid, username, megagroup=False):
    return Channel(id=cid, title=f"Title {username}", photo=None, date=DATE,
                   username=username, megagroup=megagroup, broadcast=not megagroup)


ENTITIES = {
    "seed_a": chan(1, "Seed_A"),           # the API returns capital letters
    "kanal_b": chan(2, "kanal_b"),
    "kanal_d": chan(4, "kanal_d"),
    "kanal_e": chan(5, "kanal_e"),
    "kanal_fwd": chan(77, "kanal_fwd"),
    "grupa_czat": chan(6, "grupa_czat", megagroup=True),
    "jan_kowalski": User(id=100, username="jan_kowalski", bot=False),
}


def mention_msgs(cid, start_id, target, n):
    text = f"see @{target} !"
    return [Message(id=start_id + i, peer_id=PeerChannel(cid), date=DATE, message=text,
                    entities=[MessageEntityMention(offset=5, length=len(target) + 1)])
            for i in range(n)]


def fwd_msgs(cid, start_id, src_id, n):
    out = []
    for i in range(n):
        m = Message(id=start_id + i, peer_id=PeerChannel(cid), date=DATE, message="fwd",
                    fwd_from=MessageFwdHeader(date=DATE, from_id=PeerChannel(src_id)))
        # the way Telethon does it after receiving a message (Forward.chat):
        m._forward = SimpleNamespace(chat=ENTITIES["kanal_fwd"])
        out.append(m)
    return out


MESSAGES = {
    1: mention_msgs(1, 1, "kanal_b", 5) + mention_msgs(1, 10, "kanal_rare", 1)
       + mention_msgs(1, 20, "payments_bot", 5) + fwd_msgs(1, 30, 77, 3),
    2: mention_msgs(2, 1, "kanal_d", 4) + mention_msgs(2, 10, "jan_kowalski", 3)
       + mention_msgs(2, 20, "grupa_czat", 3) + mention_msgs(2, 30, "Seed_A", 3),
    4: mention_msgs(4, 1, "kanal_e", 9),
    5: [], 77: [],
}


class FakeClient:
    calls: list[str] = []

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get_entity(self, name):
        FakeClient.calls.append(name)
        if name not in ENTITIES:
            raise ValueError(f'No user has "{name}" as username')
        return ENTITIES[name]

    async def __call__(self, request):
        return SimpleNamespace(full_chat=SimpleNamespace(
            about="", participants_count=1234, linked_chat_id=None))

    async def iter_messages(self, entity, reverse=True, min_id=0, offset_date=None):
        for m in MESSAGES.get(entity.id, []):
            if m.id > min_id and (offset_date is None or m.date >= offset_date):
                yield m


def run_crawl(out_dir: Path, seeds: Path, depth: int) -> None:
    args = SimpleNamespace(
        seeds=[str(seeds)], out_dir=str(out_dir), depth=depth, max_per_level=20,
        min_mentions=3, min_sources=1, link_types="mention,forward",
        include_groups=False, since=None, until=None, since_seeds=False,
        until_seeds=False, limit=None,
        refresh=False, reexpand=False, max_flood_wait=900, session="x",
        focus_lang=None, focus_seeds=[], backfill=False,
    )
    import logging
    logger = logging.getLogger("test_crawl")
    asyncio.run(crawl.crawl(args, logger))
    crawl.finalize(args, logger)


def main() -> None:
    import os
    os.environ.setdefault("API_ID", "1")
    os.environ.setdefault("API_HASH", "x")
    crawl.TelegramClient = FakeClient
    crawl.get_session = lambda name: name

    # --- pure functions ---
    assert crawl.plausible_channel_name("rybar")
    assert not crawl.plausible_channel_name("donat_olw_bot")
    assert not crawl.plausible_channel_name("abc")          # too short
    assert not crawl.plausible_channel_name("1kanal")       # starts with a digit
    assert not crawl.plausible_channel_name("bad__kanal")
    assert fetch_raw.entity_kind(ENTITIES["jan_kowalski"]) == "user"
    assert fetch_raw.entity_kind(ENTITIES["grupa_czat"]) == "group"
    assert fetch_raw.entity_kind(ENTITIES["kanal_b"]) == "channel"

    tmp = Path(tempfile.mkdtemp())
    fetch_raw.RESOLVE_BLOCK_FILE = tmp / "resolve_block.json"
    try:
        seeds = tmp / "seeds.txt"
        seeds.write_text("@Seed_A\n", encoding="utf-8")
        out = tmp / "crawl"

        # --- stage 1: depth=1 ---
        run_crawl(out, seeds, depth=1)
        st = json.loads((out / "crawl_state.json").read_text(encoding="utf-8"))["nodes"]
        assert st["seed_a"]["status"] == "done" and st["seed_a"]["depth"] == 0
        assert st["kanal_b"]["depth"] == 1 and st["kanal_b"]["status"] == "done"
        assert st["kanal_b"]["discovered_from"] == ["seed_a"]
        assert "kanal_fwd" in st, "a forward from outside the corpus should be resolved via fwd_id_map"
        assert st["kanal_fwd"]["discovery_forward"] == 3
        assert "kanal_rare" not in st, "below --min-mentions"
        assert "payments_bot" not in st, "bots filtered out by name"
        assert "kanal_d" not in st, "depth=1 must not expand level 1"
        assert load_fwd_id_map(out) == {77: "kanal_fwd"}

        # --- stage 2: same command with a larger --depth -> adds level 2 ---
        FakeClient.calls.clear()
        run_crawl(out, seeds, depth=2)
        st = json.loads((out / "crawl_state.json").read_text(encoding="utf-8"))["nodes"]
        assert "seed_a" not in FakeClient.calls, "already fetched channels are not fetched again"
        assert st["kanal_d"]["depth"] == 2 and st["kanal_d"]["status"] == "done"
        assert st["jan_kowalski"]["status"] == "not_channel"
        assert st["jan_kowalski"]["kind"] == "user"
        assert st["grupa_czat"]["status"] == "group_skipped"
        assert "kanal_e" not in st, "level 3 beyond --depth 2"
        assert st["seed_a"]["depth"] == 0, "a 'Seed_A' mention must not create a duplicate"

        # --- graph: normalized sources, no Seed_A/seed_a duplicate ---
        build_link_graph(out)
        with (out / "channel_links.csv").open(encoding="utf-8-sig") as f:
            edges = list(csv.DictReader(f))
        sources = {e["source"] for e in edges}
        assert "Seed_A" not in sources and "seed_a" in sources
        fwd = [e for e in edges if e["link_type"] == "forward"]
        assert fwd and fwd[0]["target"] == "kanal_fwd" and fwd[0]["target_resolved"] == "True"

        with (out / "crawl_nodes.csv").open(encoding="utf-8-sig") as f:
            nodes = {r["channel"]: r for r in csv.DictReader(f)}
        assert nodes["kanal_d"]["discovered_from"] == "kanal_b"
        assert nodes["kanal_b"]["participants_count"] == "1234"
        assert (out / "crawl_graph.graphml").exists()
        # kanal_e should be visible as an unfetched candidate
        with (out / "discovered_channels.csv").open(encoding="utf-8-sig") as f:
            assert "kanal_e" in {r["channel"] for r in csv.DictReader(f)}

        print("OK - test_crawl: all assertions passed")
    finally:
        shutil.rmtree(tmp)


if __name__ == "__main__":
    main()
