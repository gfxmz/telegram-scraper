# Data Fetching Specification — Telegram Channel Data

**Version:** 1.0 · **Project:** discourse analysis of a Russian-language channel
**Purpose of the document:** definition of a data schema that makes every analysis in the research plan feasible

---

## Table of contents

1. [Overriding principle](#1-overriding-principle)
2. [File formats](#2-file-formats)
3. [Column schema](#3-column-schema)
4. [CSV header — ready to paste](#4-csv-header--ready-to-paste)
5. [Channel metadata — a separate file](#5-channel-metadata--a-separate-file)
6. [Fetch session log](#6-fetch-session-log)
7. [The fetching script](#7-the-fetching-script)
8. [Quality control immediately after fetching](#8-quality-control-immediately-after-fetching)
9. [Second views snapshot](#9-second-views-snapshot)
10. [Checklist](#10-checklist)

---

## 1. Overriding principle

**Fetching does not process.** The task of this stage is to faithfully capture what the API returns, in as raw a form as possible. Every cleaning step, normalization, footer removal, and character stripping happens later, in the analysis scripts, on a copy — and is logged.

The previous dataset was lost analytically precisely because fetching "cleaned up" the text, removing punctuation. That decision was irreversible and invisible until the audit. The rule is: **if you are not sure whether a field will be useful — save it.** An unused column costs bytes. A missing column costs a re-fetch.

## 2. File formats

| File | Format | Role |
|---|---|---|
| `messages.jsonl` | JSON Lines, UTF-8 | **Primary dataset.** One object per line, nested fields preserved |
| `messages.csv` | CSV, UTF-8 with BOM, RFC 4180 | A derived file, generated from the primary dataset, for quick review and work in R |
| `channel_meta.json` | JSON | Channel metadata at the moment of fetching |
| `fetch_log.json` | JSON | Parameters of the fetch session |

Rationale for JSONL: the `entities`, `reactions`, and `media` fields are nested structures. In CSV they have to be serialized into a string, which is lossy and error-prone when parsed. JSONL preserves the structure, is streamable, and is readable line by line.

When generating the CSV: UTF-8 encoding, comma separator, `QUOTE_ALL` quoting, double quote as the escape character, newline characters **preserved inside fields** (not replaced with spaces — paragraph layout is a stylistic feature).

---

## 3. Column schema

### 3.1. Identification and time

| Column | Type | Source (Telethon) | Why |
|---|---|---|---|
| `message_id` | int | `msg.id` | Primary key, detecting gaps left by deleted posts |
| `channel_username` | str | constant | Identification when merging corpora |
| `channel_id` | int | `msg.peer_id.channel_id` | Unambiguous identification, robust to renames |
| `date_utc` | str ISO 8601 | `msg.date` | Timeline; **save with an offset**, convert to Moscow time in the analysis |
| `edit_date_utc` | str \| null | `msg.edit_date` | **Important:** a post edited after publication is a trace of editorial correction or a reaction to criticism |
| `fetch_ts_utc` | str ISO 8601 | fetch time | **Critical** — views are a snapshot; without this you cannot compute the post's age at the moment of measurement |

The `fetch_ts_utc` column is the one most often forgotten, and its absence breaks the entire reach model from the research protocol (the view/age correction). Views accumulate over time, so a value only makes sense paired with the moment of reading.

### 3.2. Content — the most important part

| Column | Type | Source | Why |
|---|---|---|---|
| `text_raw` | str | `msg.message` | **Raw text with full punctuation.** Do not use `.text`, do not trim, do not normalize, do not remove emoji |
| `entities_json` | str (JSON) | `msg.entities` | Bold, italics, links, block quotes, spoilers, mentions |
| `caption_flag` | bool | whether the text is a medium caption | A caption follows a different stylistic convention than a text post |

**`text_raw` is the only field whose damage is irreversible.** Save it exactly as the API returns it — with quotation marks, dashes, emoji, newlines, and double spaces. Anything you consider noise you can remove later, on a copy.

**`entities_json`** is a field the previous dataset did not have at all, and it opens up three new analyses. First, the `MessageEntityBlockquote` entity means a block quote — so you partially recover the marking of quoted speech, even if the editors do not use quotation marks. Second, `MessageEntityTextUrl` and `MessageEntityUrl` give you the **channel's network of references**, from which you reconstruct its information environment. Third, the distribution of bold and italics is a stylometric feature robust to topic — a partial compensation for the risk of losing punctuation.

Entity serialization format: a list of objects `{"type": "...", "offset": int, "length": int, "url": "..." }`. Offsets are counted in UTF-16, which matters for texts with emoji — save them without recalculating and remember this when later mapping onto a Python string.

### 3.3. Structure and provenance

| Column | Type | Source | Why |
|---|---|---|---|
| `grouped_id` | int \| null | `msg.grouped_id` | **Albums.** Several messages form one post; only one of them carries the text |
| `reply_to_msg_id` | int \| null | `msg.reply_to.reply_to_msg_id` | Internal threads, references to earlier posts |
| `fwd_from_id` | int \| null | `msg.fwd_from.from_id` | Source channel of the repost |
| `fwd_from_name` | str \| null | `msg.fwd_from.from_name` | Source name when the ID is unavailable |
| `fwd_original_date_utc` | str \| null | `msg.fwd_from.date` | **Retransmission lag** — how much time passed since the original |
| `fwd_channel_post_id` | int \| null | `msg.fwd_from.channel_post` | Identification of the specific source post |
| `post_author` | str \| null | `msg.post_author` | Author byline, if the channel uses one — **priceless for stylometry** |
| `via_bot_id` | int \| null | `msg.via_bot_id` | Publication via a bot, a trace of automation |

The `grouped_id` field is a trap that is easy to forget about. An album of photos is formally several messages with consecutive identifiers, of which only one has text. Without this field you will count several "empty posts" where there was one post with a gallery — which distorts corpus counts, the length distribution, and the publication rhythm.

The `post_author` field is worth checking right away in the pilot. If the channel signs its posts, you get an **external authorship label** against which you can validate stylometry — and that turns an exploratory analysis into an analysis with ground truth. A rare and very valuable situation.

### 3.4. Reception metrics

| Column | Type | Source | Why |
|---|---|---|---|
| `views` | int \| null | `msg.views` | Reach (after age correction) |
| `forwards` | int \| null | `msg.forwards` | Amplification |
| `reactions_json` | str (JSON) | `msg.reactions.results` | **Preserve the structure**, do not glue into a string |
| `reactions_total` | int | sum | Convenience |
| `replies_count` | int \| null | `msg.replies.replies` | Number of comments in the discussion group |
| `replies_channel_id` | int \| null | `msg.replies.channel_id` | Identifier of the discussion group |

Format of `reactions_json`: `[{"emoticon": "👍", "count": 9}, {"custom_emoji_id": 123456, "count": 3}]`. The distinction between standard and custom emoji matters — custom reactions are available exclusively to Premium subscribers, so their share is an **approximate indicator of the economic composition of the audience**.

`replies_count` is a new variable that was not present in the previous dataset. Comments measure something entirely different from reactions and forwards: willingness to speak up. A post with a high comment count and low reaction valence is a controversial post — a category you will not catch with the three earlier metrics.

If the channel has an attached discussion group, **consider fetching the comments themselves as a second corpus**. That opens up reception analysis at the level of text, not just counts. Ethical note: comments come from private individuals, so a different regime applies — anonymization and no verbatim quoting.

### 3.5. Media

| Column | Type | Source | Why |
|---|---|---|---|
| `media_type` | str \| null | type of the `msg.media` object | `photo`, `video`, `document`, `webpage`, `poll`, `null` |
| `media_count` | int | number in the album | Post format |
| `webpage_url` | str \| null | `msg.media.webpage.url` | External references |
| `webpage_site` | str \| null | `msg.media.webpage.site_name` | **Repertoire of cited sources** |
| `webpage_title` | str \| null | `msg.media.webpage.title` | Context of the reference |
| `has_video` | bool | derived | Format affects reach — a control needed in models |

The `webpage_site` column gives a **list of media the channel cites**, along with frequencies. That is a quantitative map of its information base — a standalone result, easy to obtain.

### 3.6. Technical and moderation

| Column | Type | Source | Why |
|---|---|---|---|
| `pinned` | bool | `msg.pinned` | Pinning is a signal of editorial priority |
| `noforwards` | bool | `msg.noforwards` | Forwarding block — a deliberate limitation of reach |
| `restriction_reason` | str \| null | `msg.restriction_reason` | Platform restrictions, a trace of moderation |
| `ttl_period` | int \| null | `msg.ttl_period` | A post with an expiration time |
| `silent` | bool | `msg.silent` | Publication without notification |

These fields are empty in most of the corpus, but their non-empty occurrences are usually interesting. `restriction_reason` and `noforwards` are direct traces of conflict with the platform or of a deliberate strategy of limiting visibility.

---

## 4. CSV header — ready to paste

```
message_id,channel_username,channel_id,date_utc,edit_date_utc,fetch_ts_utc,text_raw,entities_json,caption_flag,grouped_id,reply_to_msg_id,fwd_from_id,fwd_from_name,fwd_original_date_utc,fwd_channel_post_id,post_author,via_bot_id,views,forwards,reactions_json,reactions_total,replies_count,replies_channel_id,media_type,media_count,webpage_url,webpage_site,webpage_title,has_video,pinned,noforwards,restriction_reason,ttl_period,silent
```

Thirty-four columns. The previous dataset had eight.

---

## 5. Channel metadata — a separate file

`channel_meta.json`, written once per fetch session:

```json
{
  "channel_id": 0,
  "username": "",
  "title": "",
  "about": "",
  "participants_count": 0,
  "created_date": "",
  "linked_chat_id": null,
  "verified": false,
  "restricted": false,
  "restriction_reason": [],
  "fetch_ts_utc": "",
  "fetch_range_from": "",
  "fetch_range_to": ""
}
```

`participants_count` is important: the subscriber base changes over time, so raw views are not comparable between periods even after correcting for post age. If you have access to historical subscriber counts — for example from TGStat or from your own earlier fetches — build a separate series out of them and use it as a control variable in reach models.

`linked_chat_id` tells you whether a discussion group with comments exists.

---

## 6. Fetch session log

`fetch_log.json` — a required element of the replication package:

```json
{
  "fetch_started_utc": "",
  "fetch_finished_utc": "",
  "library": "telethon",
  "library_version": "",
  "python_version": "",
  "n_messages_fetched": 0,
  "id_range": [0, 0],
  "gaps_count": 0,
  "errors": [],
  "flood_wait_events": 0
}
```

---

## 7. The fetching script

The code below is a skeleton to be filled in with credentials. The key parts carry comments explaining why they are written exactly this way.

```python
import json, asyncio, csv
from datetime import datetime, timezone
from telethon import TelegramClient
from telethon.tl.types import (
    MessageMediaPhoto, MessageMediaDocument, MessageMediaWebPage, MessageMediaPoll,
    DocumentAttributeVideo,
)

API_ID   = 0                 # from my.telegram.org
API_HASH = ""
CHANNEL  = "channel_name"
OUT_JSONL = "data/raw/messages.jsonl"

def iso(dt):
    return dt.astimezone(timezone.utc).isoformat() if dt else None

def ser_entities(ents):
    """Keep the offsets in UTF-16 exactly as the API returns them. Do not recalculate."""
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

def ser_reactions(reactions):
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
        out.append(item); total += r.count
    return json.dumps(out, ensure_ascii=False), total

def media_info(msg):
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
            info["media_type"] = "video"; info["has_video"] = True
    elif isinstance(m, MessageMediaWebPage):
        info["media_type"] = "webpage"
        wp = getattr(m, "webpage", None)
        if wp is not None:
            info["webpage_url"]   = getattr(wp, "url", None)
            info["webpage_site"]  = getattr(wp, "site_name", None)
            info["webpage_title"] = getattr(wp, "title", None)
    elif isinstance(m, MessageMediaPoll):
        info["media_type"] = "poll"
    else:
        info["media_type"] = type(m).__name__
    return info

def row_from(msg, channel_username, channel_id, fetch_ts):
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
        # Do not use msg.text (it appends markdown), do not strip(),
        # do not remove newline characters or double spaces.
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

async def main():
    fetch_ts = datetime.now(timezone.utc).isoformat()
    async with TelegramClient("session", API_ID, API_HASH) as client:
        ent = await client.get_entity(CHANNEL)
        full = await client(__import__("telethon").tl.functions.channels.GetFullChannelRequest(ent))
        meta = {
            "channel_id": ent.id, "username": getattr(ent, "username", None),
            "title": ent.title, "about": full.full_chat.about,
            "participants_count": full.full_chat.participants_count,
            "linked_chat_id": full.full_chat.linked_chat_id,
            "verified": bool(getattr(ent, "verified", False)),
            "restricted": bool(getattr(ent, "restricted", False)),
            "fetch_ts_utc": fetch_ts,
        }
        with open("data/raw/channel_meta.json", "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)

        n = 0
        with open(OUT_JSONL, "w", encoding="utf-8") as f:
            async for msg in client.iter_messages(ent, reverse=True):
                f.write(json.dumps(
                    row_from(msg, meta["username"], ent.id, fetch_ts),
                    ensure_ascii=False) + "\n")
                n += 1
                if n % 2000 == 0:
                    print(n, flush=True)
        print("Fetched:", n)

asyncio.run(main())
```

Generating the CSV from the primary dataset:

```python
import json, csv
COLS = ["message_id","channel_username","channel_id","date_utc","edit_date_utc",
        "fetch_ts_utc","text_raw","entities_json","caption_flag","grouped_id",
        "reply_to_msg_id","fwd_from_id","fwd_from_name","fwd_original_date_utc",
        "fwd_channel_post_id","post_author","via_bot_id","views","forwards",
        "reactions_json","reactions_total","replies_count","replies_channel_id",
        "media_type","media_count","webpage_url","webpage_site","webpage_title",
        "has_video","pinned","noforwards","restriction_reason","ttl_period","silent"]

with open("data/raw/messages.jsonl", encoding="utf-8") as fin, \
     open("data/raw/messages.csv", "w", encoding="utf-8-sig", newline="") as fout:
    w = csv.DictWriter(fout, fieldnames=COLS, quoting=csv.QUOTE_ALL)
    w.writeheader()
    for line in fin:
        w.writerow(json.loads(line))
```

Note: `iter_messages(..., reverse=True)` fetches from the oldest posts first. On a large channel Telegram will apply rate limits — Telethon handles them automatically, but log the number of such events and expect a runtime on the order of hours for 90 thousand messages.

---

## 8. Quality control immediately after fetching

Run it immediately, before you consider the fetch finished. Five tests take a minute and catch all the problems that appeared previously.

```python
import json, collections
rows = [json.loads(l) for l in open("data/raw/messages.jsonl", encoding="utf-8")]
txt = "\n".join(r["text_raw"] for r in rows[:5000])

# TEST 1 — punctuation present. Previously: all zeros.
print({c: txt.count(c) for c in ['"','«','»','—','–',':',';','(',')','!','?','…']})

# TEST 2 — newline characters preserved
print("multiline:", sum("\n" in r["text_raw"] for r in rows))

# TEST 3 — formatting entities present
print("with entities:", sum(bool(r["entities_json"]) for r in rows))

# TEST 4 — identifier coverage
ids = [r["message_id"] for r in rows]
print("coverage:", round(len(ids)/(max(ids)-min(ids)+1), 4))

# TEST 5 — albums
g = [r["grouped_id"] for r in rows if r["grouped_id"]]
print("messages in albums:", len(g), "| unique albums:", len(set(g)))
```

Pass conditions:

| Test | Condition | If not met |
|---|---|---|
| 1 | Quotation marks and colons present, counts on the order of hundreds | **The fetch is still cleaning the text — stop and find the cause** |
| 2 | Some messages are multiline | Newline characters are being removed |
| 3 | A significant share of messages have entities | Entities are not being saved |
| 4 | Coverage saved as a number | The result itself is data, not an error — gaps are deleted posts |
| 5 | Result saved | If albums occur, account for them when counting posts |

Test one is the one whose absence cost the previous dataset. Run it before you shut down the computer.

---

## 9. Second views snapshot

A solution worth considering if you have time. Repeat the fetch of metadata only (without content) after two to four weeks and save it as `views_snapshot_2.csv` with the columns `message_id`, `views`, `forwards`, `reactions_total`, `fetch_ts_utc`.

Two snapshots let you estimate the **views accumulation rate** for each post individually, instead of assuming a shared curve. This significantly improves the age-correction model of the reach analysis and turns a methodological problem into an analytical variable: a post that collects views quickly and then stops behaves differently from a post with slow, long accumulation. That difference is a result in itself.

---

## 10. Checklist

- [ ] `text_raw` taken from `msg.message`, with no processing at all
- [ ] `entities_json` saved
- [ ] `fetch_ts_utc` in every row
- [ ] `grouped_id` saved
- [ ] `reactions_json` in structural form, not a glued-together string
- [ ] `replies_count` saved
- [ ] `post_author` checked — if non-empty, you have ground truth for stylometry
- [ ] `channel_meta.json` with the subscriber count
- [ ] `fetch_log.json` with library versions
- [ ] Tests 1–5 run and results saved
- [ ] Backup of `messages.jsonl` outside the working directory
- [ ] `data/raw/` set to read-only

Perform the last item with the command `chmod -R a-w data/raw/`. It protects the raw dataset from accidental overwriting by a cleaning script — a mistake that happens to everyone exactly once.
