# Telegram Channel Scraper & Network Toolkit

Fetches the **complete post history** of public Telegram channels and
stores it **raw** — exactly as the API returns it, with no cleaning or
normalization. On top of that raw corpus it builds a **link graph**
between channels (who mentions whom, who forwards from whom) and can
**crawl** a whole channel network by snowballing: a seed channel → the
channels it references → the channels *they* reference → …

The message format is specified in [SPEC_DATA_FORMAT.md](SPEC_DATA_FORMAT.md):
34 columns, preserved punctuation, formatting entities, reactions, albums.

## The governing principle

**Fetching does not process.** No text cleaning, normalization or
punctuation removal happens during download. Cleaning is the job of your
own analysis scripts, run on a *copy* of the data.

## What's inside

| Script | What it does |
|---|---|
| `crawl.py` | **Snowball crawl: seeds → referenced channels → … (resumable)** |
| `fetch_raw.py` | **Fetch channels from an explicit list (full history, resumable)** |
| `scripts/analyze_network.py` | Full network analysis: rankings, communities, dependencies, interactive HTML graph, Gephi export — offline |
| `scripts/link_graph.py` | Build `channel_links.csv` (mentions + forwards) — offline |
| `scripts/discover_channels.py` | List referenced-but-not-yet-fetched channels |
| `scripts/fetch_comments.py` | Comments under posts (authors pseudonymized) |
| `scripts/fetch_snapshot.py` | Metric snapshots + deleted/edited post detection |
| `scripts/fetch_media.py` | Stratified monthly sample of images (video thumbnails included) |
| `scripts/dedupe_channels.py` | Merge the same channel fetched under two usernames |
| `scripts/extras_common.py` | Shared options of the three fetchers above |
| `scripts/common.py` | Shared helpers (names, dates, JSONL/CSV, crawl state) |
| `scripts/data_check.py` | Quality-control report over raw `*.jsonl` files |
| `scripts/login_once.py` | One-time login → portable session string for `.env` |
| `fetch_all.ps1` | PowerShell: all fetching steps in order, resumable |
| `quickstart.sh` / `quickstart.ps1` | Small-sample end-to-end pipeline test (bash / PowerShell) |
| `scripts/test_crawl.py`, `scripts/test_extras.py` | Offline test suites (simulated Telegram client) |
| `examples/analyze_graph.py` | Quick graph statistics + GraphML export |

The two entry points (`crawl.py`, `fetch_raw.py`) live in the project
root; all supporting tools are in `scripts/`, example channel lists in
`channels/`, and the standalone graph example in `examples/`.

Data directories (`data/`, `data-crawl/`, …) are created on first run
and are **not** part of the repository.

> **Security:** `.env` and `*.session` files give **full access to your
> Telegram account**. Never share them, never commit them (`.gitignore`
> covers both). If one leaks, terminate the session in Telegram
> (Settings → Devices) and log in again. The comment-pseudonymization
> salt (`.comments_salt` / `COMMENTS_SALT`) must not be published
> together with your data.

## Installation and configuration

Requirements: Python 3.10+ and a Telegram account with API credentials
from <https://my.telegram.org> (`API_ID`, `API_HASH`).

```
python -m pip install -r requirements.txt
```

Use `python -m pip`, not bare `pip` — it guarantees the packages land
in the same Python you run the scripts with (this matters when several
Python versions are installed).

Copy `.env.example` to `.env` and fill in:

```
API_ID = your_api_id
API_HASH = 'your_api_hash'
```

On first run Telethon asks for the phone number and the login code.
The session is saved to `telegram_scraper_session.session`, so later
runs need no login.

---

## Quick start: crawl from one channel

Commands for PowerShell (Windows), run in the project directory.

**1. Seed file**

```
Set-Content channels\start.txt olej_w_glowie -Encoding ascii
```

(`-Encoding ascii` because PowerShell with UTF-8 sometimes prepends an
invisible character that corrupts the channel name. Notepad works too:
one channel per line.)

**2. Small-sample test (a few minutes)**

```
python crawl.py --seeds channels/start.txt --depth 1 --max-per-level 5 --limit 20 --out-dir crawl_demo
```

If it ran without errors, you can delete `crawl_demo`.

**3. The real crawl: full history of all channels**

```
python crawl.py --seeds channels/start.txt --depth 1 --out-dir data-crawl
```

**4. Adding another level** (without refetching what exists)

```
python crawl.py --seeds channels/start.txt --depth 2 --out-dir data-crawl
```

**Interrupting and resuming:** Ctrl+C at any moment. Re-running **the
same command** resumes where it stopped.

**Faster version:** full history of the seed channels, but for
discovered channels only messages from a chosen **date range**:

```
python crawl.py --seeds channels/start.txt --depth 2 --since 2024-01-01 --until 2025-06-30 --out-dir data-crawl
```

---

## Crawl: how it works and its parameters

### Algorithm

```
level 0: seed channel(s)                    -> fetch in full
          pick the most referenced channels from their mentions/forwards
level 1: those channels                     -> fetch
          pick the next candidates from THEIR mentions/forwards
level 2: ...                                -> up to --depth
```

After each level the link graph is recomputed and the candidates for the
next level are picked **only from links leaving the channels of the
current level**.

### What each level changes

| Level | What is added | What the graph shows |
|---|---|---|
| 0 | only the seed channel | a "star": one channel and arrows to everything it mentions and forwards |
| 1 | up to 20 channels referenced by the seed | the **immediate neighbourhood**: whom content is taken from, who is promoted, plus links among these channels |
| 2 | up to 20 channels referenced by level 1 | a **wider ecosystem**: clusters, bridge channels between environments, channels referenced by many sources at once |
| 3+ | further levels | the network drifts from the topic toward large, generic channels |

`--max-per-level` limits the **whole level**, not each channel, so the
channel count grows linearly (1 → 21 → 41), not exponentially. For
analysing one environment **1–2 levels** usually suffice.

### How candidates are selected

- only targets with a known username count (`@name` mentions, `t.me/name`
  links, forwards from public channels),
- total mentions + forwards ≥ `--min-mentions`, distinct pointing
  channels ≥ `--min-sources`,
- **ordering:** distinct pointing channels first, then total weight. A
  channel referenced by 5 different channels matters more for the
  network than one mentioned 50 times by a single channel,
- rejected immediately: bot names (ending in `bot`) and names that are
  not valid Telegram usernames,
- rejected at fetch time: user accounts (`not_channel`) and discussion
  groups (`group_skipped`, unless `--include-groups`).

### Parameters

| Parameter | Default | Meaning |
|---|---|---|
| `--seeds` / `-c` | (required) | File with seed channels; can be given several times |
| `--out-dir` / `-o` | `data-crawl` | Common directory of the whole crawl |
| `--depth` / `-d` | `1` | Levels beyond the seeds (`0` = seeds only) |
| `--max-per-level` | `20` | Max. NEW channels per level (`0` = no limit) |
| `--min-mentions` | `3` | Min. total mentions + forwards |
| `--min-sources` | `1` | Min. number of DISTINCT pointing channels |
| `--link-types` | `mention,forward` | What counts for candidate selection: both, only `forward`, or only `mention` |
| `--since` | none | Discovered channels: only messages from this date (`YYYY-MM-DD`) |
| `--until` | none | Discovered channels: only messages up to this date, inclusive |
| `--since-seeds` / `--until-seeds` | no | Apply `--since` / `--until` to the seed channels too |
| `--include-groups` | no | Also fetch discovered discussion groups |
| `--refresh` | no | Pull new messages in already-fetched channels too |
| `--refresh-max-age` | `0` | With `--refresh`: skip channels refreshed in the last H hours |
| `--reexpand` | no | Re-select candidates (after changing thresholds or limits) |
| `--max-flood-wait` | `900` | Pause the crawl when Telegram asks to wait longer (seconds) |
| `--limit` / `-n` | none | **Tests only:** N messages per channel (the oldest!) |
| `--session` | `telegram_scraper_session` | Session file name |
| `--focus-lang` | none | Extra snowball within one language layer (`pl`, `ru`, `uk`) |
| `--backfill` | no | At the end, pull history older than `--since` (resumable) |

### Examples

```
# forwards only (a stronger signal than mentions), min. 2 distinct sources
python crawl.py --seeds channels/start.txt --depth 2 --link-types forward --min-sources 2 --out-dir data-crawl-fwd

# more channels per level after a finished crawl
python crawl.py --seeds channels/start.txt --depth 2 --max-per-level 40 --reexpand --out-dir data-crawl

# update the whole network with new posts after a few weeks
python crawl.py --seeds channels/start.txt --depth 2 --refresh --out-dir data-crawl
```

### Fetch time and Telegram limits

- The full history of a large channel usually takes 15–30 min (100–175k
  messages); large chat groups take over an hour. `--depth 1` with 20
  channels means several to a dozen-plus hours. A `--since`/`--until`
  window shortens this a lot.
- Telegram limits the number of channel-name lookups per day. When it
  asks to wait longer than `--max-flood-wait`, the crawl **saves its
  state and stops**, and the log states how long to wait. Then just run
  the same command again.

---

## Date ranges everywhere

Every fetcher accepts a contiguous window, both ends inclusive (UTC):

| Script | Options |
|---|---|
| `fetch_raw.py` | `--since`, `--until`, plus `--backfill` / `--backfill-until` to extend the window downwards later |
| `crawl.py` | `--since`, `--until` (discovered channels), `--since-seeds`, `--until-seeds`, `--focus-since`, `--focus-until`, `--backfill-until` |
| `scripts/fetch_comments.py` | `--since`, `--until` |
| `scripts/fetch_snapshot.py` | `--days N` (last N days), `--since`, `--until`, or `--all` |
| `scripts/fetch_media.py` | `--since`, `--until` |
| `link_graph.py` | `--since`, `--until` (recount edges within a window) |
| `analyze_network.py` | `--since`, `--until` (default: whole history) |
| `data_check.py` | `--since` |

Notes:

- `--since`/`--until` apply to channels fetched **from scratch**;
  history outside the window is not pulled later by resuming. Use
  `--backfill` to extend the window towards the past afterwards.
- If only `--until` is given, the fetch stops at that date (useful for
  freeze-corpus comparisons).

---

## Results and the Gephi export

In `--out-dir` (e.g. `data-crawl/`):

| File | Content |
|---|---|
| `<channel>.jsonl` | all messages of the channel, 34 fields (base dataset) |
| `<channel>.csv` | the same as CSV (UTF-8 BOM), for preview and work in R |
| `<channel>_meta.json` | channel metadata: title, description, subscribers, type |
| `<channel>_log.json` | fetch log: message counts, gaps, errors, `fetch_since` |
| `crawl_graph.graphml` | **graph for Gephi** (core of the network) |
| `crawl_nodes.csv` | list of crawled channels: level, status, type, title, subscribers, discovered from |
| `channel_links.csv` | **all** links (including to unfetched channels) |
| `discovered_channels.csv` | referenced but unfetched channels (below thresholds / beyond `--depth`) |
| `fwd_id_map.json` | `channel_id → username` of forward source channels |
| `crawl_state.json` | crawl state (for resuming), do not edit by hand |

### What is in `crawl_graph.graphml`

Open it in Gephi via *File → Open*.

- **Nodes:** every channel the crawl tried to fetch. Attributes:
  `label` (channel name, node caption in Gephi), `depth` (level),
  `status`, `kind` (`channel`/`group`/`user`/`bot`), `title`,
  `participants_count`, `n_messages`.
- **Edges:** only between those channels. Mentions and forwards of the
  same pair are merged into one edge with attributes `weight` (sum),
  `mention`, `forward` and `label` (e.g. `57 (m12/f45)` — the edge
  caption in Gephi).

What is **not** there (it is in `channel_links.csv`):

- unfetched referenced channels and edges to them,
- forwards from private channels without a username (`id:<channel_id>`),
- `first_seen_utc` / `last_seen_utc` on edges.

The core is deliberately limited: the full graph has hundreds of edges
from every channel to once-mentioned channels, and such a drawing is
unreadable.

**Gephi tips:**

- filter out skipped nodes: *Filters → Attributes → Equal → status = done*,
- color nodes by `depth`, size by `participants_count` or In-Degree,
- a separate view of forwards only: filter edges on `forward > 0`,
- layout: ForceAtlas 2; community detection: *Statistics → Modularity*.

The full network (including unfetched channels) can be exported from
`channel_links.csv`:

```
python examples/analyze_graph.py --links data-crawl/channel_links.csv --export data-crawl/graph_full.graphml
```

---

## Network analysis (`analyze_network.py`)

After every crawl, one command (no Telegram connection):

```
python scripts/analyze_network.py --out-dir data-crawl
```

By default the **whole fetched history** is counted. To reproduce a
fixed corpus window, use e.g. `--since 2022-01-01` (optionally with
`--until`). Filtered edges are written to
`analysis/links_window_<since>_<until>.csv`; `channel_links.csv` (whole
history, used by the crawl) stays untouched.

Results in `data-crawl/analysis/`:

| File | Content |
|---|---|
| `report.md` | channel rankings (PageRank, pointing channels, bridges, distributors, combined score), communities, strongest links, dependencies, data quality |
| `network.html` | interactive graph in the browser (offline): labelled nodes, numbers on edges, type and threshold filters, channel panel |
| `network_core.graphml` / `network_extended.graphml` | graphs for Gephi with metrics; nodes and edges carry a `label` attribute |
| `nodes_metrics.csv` / `edges_metrics.csv` | node and edge metrics |
| `narration_priority.csv` | channels with data ranked by network importance — an input list for narrative analysis |

The extended network = fetched channels + unfetched ones referenced by
≥ 3 fetched channels (`--ext-min-sources`, `--ext-min-weight`,
`--ext-max`).

Channel status for fetched channels without a single message:
`restricted` (Telegram blocks the channel for the fetching account's
country, e.g. `rt_russian` in the EU) or `empty`. They are never
candidate sources for the next level.

---

## Richer data for discourse analysis

| What | Command | Result | Purpose |
|---|---|---|---|
| Everything at once (resumable) | `.\fetch_all.ps1 -Seeds channels\start.txt` | see script | one command per update round |
| Language-layer snowball | `crawl.py ... --focus-lang pl --focus-seeds channels/extra.txt --focus-since 2022-01-01` | new nodes with `crawl_mode=focus` | a plain crawl picks candidates globally, so small local channels may never pass the threshold. Sources are only channels with ≥ 30% posts in the language (+ a forced list) |
| Older history (optional) | `crawl.py ... --backfill [--backfill-until YYYY-MM-DD]` | prepended to `<channel>.jsonl`, `backfill` in `_log.json` | channels fetched with `--since` can be completed backwards |
| Comments (optional) | `scripts/fetch_comments.py --lang pl --since 2022-01-01` | `comments/<channel>_comments.jsonl` | the audience's voice, bot accounts. Authors as pseudonyms `sha256(salt + id)[:16]`, no names or IDs |
| Snapshot | `scripts/fetch_snapshot.py --lang pl --since 2022-01-01` / `--all-crawl --days 60` | `snapshots/<channel>_<date>[_<window>]*.{jsonl,csv,json}` | matured view counts; posts deleted/edited after the first fetch |
| Images | `scripts/fetch_media.py --lang pl --per-month 10 --since 2022-01-01` | `media/<channel>/<id>.jpg` + manifest | visual-semiotics sampling (photos + video thumbnails) |
| Control corpus | `fetch_raw.py --channels channels/control.txt --out-dir data-control --since 2022-01-01` | `data-control/` | separating traits of one environment from traits of the medium |

Channel selection in `scripts/fetch_comments.py`, `scripts/fetch_snapshot.py`,
`scripts/fetch_media.py`: `--channels FILE`, `--lang pl [--min-share 0.3]
[--extra FILE]` (channels of that language from `crawl_state.json`), or
`--all-crawl`.

The `comments/`, `snapshots/`, `media/` directories are subdirectories
of `data-crawl/`, so `link_graph.py` and `analyze_network.py` do not
read them. Do not share the `.comments_salt` file together with the data.

**The name-lookup limit.** Telegram allows converting only ~200 names
to channels per day (then blocks for ~18 h). Known channels are
therefore opened by `channel_id` from `_meta.json` and a key from the
session file. When a block is active (`resolve_block.json`), channels
requiring a name lookup are postponed and the rest keeps fetching.
`--refresh-max-age 20` skips channels refreshed within the last 20
hours when resuming.

**Duplicate channels.** The same channel under a second username is
detected by `channel_id` and not fetched again (status `duplicate`).
Names are merged in `channel_aliases.json`, used when building the
graph. To clean up earlier data: `python scripts/dedupe_channels.py [--apply]`.

---

## Fetching a fixed list without a crawl (`fetch_raw.py`)

```
python fetch_raw.py --channels channels/channels-pl.txt --out-dir data
python fetch_raw.py --channels channels/channels-ru.txt --channels channels/channels-pl.txt
```

Channel file: one channel per line, `#` = comment. Formats: `name`,
`@name`, `https://t.me/name`. After fetching, the script recomputes
`channel_links.csv` and `discovered_channels.csv` for the whole
directory.

- **Resuming:** each channel resumes from the highest stored
  `message_id`.
- **Bots and users** on the list are skipped with a log entry (earlier
  they aborted the whole run).
- **Unavailable channels** (private, deleted, bad name) are skipped and
  the rest of the list continues.

`link_graph.py` computes two link types, kept deliberately separate
(the `link_type` column):

- **mention:** channel A mentions/links channel B in the text
  (`@name`, `t.me/name`, hidden link). A reference signal: quote,
  polemic or recommendation.
- **forward:** channel A forwards a post from channel B. Unambiguous
  amplification.

`target_resolved = False` marks a forward from a channel whose username
is unknown: `id:<channel_id>` or `name:<name>` — usually a private
channel.

---

## Discovering channels (`discover_channels.py`)

A list of referenced-but-not-fetched channels for **manual** review:

```
python scripts/discover_channels.py --out-dir data --channels channels/channels-pl.txt
```

Columns of `discovered_channels.csv`: `channel`, `mention_count`,
`mention_count_type` (e.g. `mention:4, forward:1`),
`mentioned_in_channels`, `n_source_channels`, `last_updated`.
The crawl makes this choice automatically; this file helps when you
want to decide yourself what to add.

---

## Quality control

```
python scripts/data_check.py report.csv data-crawl data-control
```

One row per channel: language shares, message/window counts, media and
forward shares, duplicate IDs, gaps between posting days, corrupted
lines, field-count consistency with the fetch log.

```
python scripts/test_crawl.py
python scripts/test_extras.py
```

`test_crawl.py` simulates a channel network without touching Telegram
and checks: level splitting and thresholds, rejection of bots/users/
groups, forward resolution, resuming with a larger `--depth`, absence
of duplicate nodes (e.g. `Seed_A` / `seed_a`).  `test_extras.py` covers
backfill, date windows, the language-focused crawl, comments,
snapshots, media, duplicates and the name-block path.

Before declaring a fetch complete, run the data-quality checks from
`SPEC_DATA_FORMAT.md` (punctuation present, multi-line posts, entities
present, identifier coverage, albums).  `gaps_count` in `_log.json` is
an expected value, not an error: gaps in `message_id` numbering are
deleted posts.

---

## Troubleshooting

### `ValueError: too many values to unpack (expected 5)` at startup

The session file was written by a newer Telethon than the one you run.
Update Telethon **in the same Python**:

```
python -m pip install -U telethon
python -c "import telethon; print(telethon.__version__)"
```

The version should be ≥ 1.40.

### I never receive the login code

`API_ID`/`API_HASH` are application keys. The login code protects the
account and cannot be skipped. Most common causes:

1. **The code arrived in the Telegram app, not by SMS.** Check the
   "Telegram" chat on another logged-in device.
2. **Wrong number format.** It must be the full international format,
   e.g. `+48123456789`.
3. **Server/VPS.** Telegram often withholds codes for datacenter IPs.
4. **FloodWait.** Too many login attempts; wait a dozen or so minutes.

Solution for cause 3: log in once on a regular computer and move the
session over via `.env`:

```
python scripts/login_once.py              # prints where Telegram sent the code
python scripts/login_once.py --force-sms  # force SMS
```

Paste the printed string into `.env` on the target machine as
`TG_SESSION_STRING = '...'`. The scripts will pick it up automatically.
Treat it like a password.

### The crawl stopped with a FloodWait message

Normal when many new channels appear: Telegram limits channel-name
lookups per day. The state is saved. Wait the time given in the log and
run the same command again.

### A channel has status `unavailable` / `not_channel` / `group_skipped`

Check `crawl_nodes.csv` and `scraper.log`:

- `unavailable`: the name does not exist or the channel is private,
- `not_channel`: the mention pointed at a user or a bot,
- `group_skipped`: a discussion group; add `--include-groups` if you
  want it fetched.

### Log

All Telegram-connected scripts write to `scraper.log` in the project
directory.
