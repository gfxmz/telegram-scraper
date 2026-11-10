# telegram-scraper — raw Telegram channel archive + channel link graph

[Wersja polska](README.pl.md)

A set of Python scripts (built on [Telethon](https://github.com/LonamiWebs/Telethon)) for researchers who study public Telegram channels: discourse analysis, propaganda and disinformation research, stylometry, network analysis.

The scripts:

1. **download the full post history** of the public channels you list and save it **without any processing**, exactly as the Telegram API returns it (34 fields per message, full punctuation, formatting entities, reactions, albums),
2. **build a link graph between channels**: who mentions or links whom, and who forwards posts from whom, ready for `networkx`, Gephi or D3,
3. **find new channels**: ones that the tracked channels mention or forward but that aren't on your list yet, as candidates for expanding the corpus.

## Core principle

**Fetching does not process.** No text cleaning, normalisation or punctuation removal happens at download time. That is the job of the analysis scripts, on a copy of the data. The full data schema and the reasoning behind each field are in [`SPEC_POBIERANIA.md`](SPEC_POBIERANIA.md) (in Polish).

---

## Table of contents

- [Repository structure](#repository-structure)
- [Requirements](#requirements)
- [Installation](#installation)
- [Configuration (Telegram API keys)](#configuration-telegram-api-keys)
- [First login](#first-login)
- [Quickstart: test on a small sample](#quickstart-test-on-a-small-sample)
- [Downloading data (`fetch_raw.py`)](#downloading-data-fetch_rawpy)
- [Channel link graph (`link_graph.py`)](#channel-link-graph-link_graphpy)
- [Discovering new channels (`discover_channels.py`)](#discovering-new-channels-discover_channelspy)
- [Graph analysis and Gephi export (`examples/analyze_graph.py`)](#graph-analysis-and-gephi-export-examplesanalyze_graphpy)
- [Login troubleshooting (`login_once.py`)](#login-troubleshooting-login_oncepy)
- [Quality control](#quality-control)
- [Security: what must never go to GitHub](#security-what-must-never-go-to-github)
- [Ethics and terms of use](#ethics-and-terms-of-use)

---

## Repository structure

```
telegram-scraper/
├── fetch_raw.py              # main download script
├── link_graph.py             # builds the link graph (mentions + forwards)
├── discover_channels.py      # finds new (untracked) channels
├── login_once.py             # one-time login -> portable session (StringSession)
├── quickstart.sh             # quick pipeline test on a small sample (bash)
├── quickstart.ps1            # the same for PowerShell (Windows)
├── requirements.txt
├── SPEC_POBIERANIA.md        # full specification of the 34 data columns (Polish)
├── .env.example              # API config template (copy to .env)
├── .gitignore
├── README.md                 # this file
├── README.pl.md              # Polish README
├── channels/
│   ├── channels-pl.txt       # example list of Polish channels
│   └── channels-ru.txt       # example list of Russian channels
└── examples/
    └── analyze_graph.py      # example graph analysis / GraphML export (networkx)
```

`data/` (the output directory) is not part of the repository. It's created on the first run and excluded in `.gitignore`, because it holds large, regenerable data files.

---

## Requirements

- **Python 3.10+**
- A **Telegram account** and API keys from <https://my.telegram.org> (`API_ID`, `API_HASH`)
- Libraries from `requirements.txt`:
  - `telethon >= 1.40`
  - `python-dotenv >= 1.1`
  - `tqdm >= 4.67`
  - `networkx >= 3.0` (optional, only for `examples/analyze_graph.py`)

---

## Installation

**Bash (Linux / macOS / WSL / Git Bash):**
```bash
git clone https://github.com/YOUR-USERNAME/telegram-scraper.git
cd telegram-scraper

python3 -m venv .venv
source .venv/bin/activate

pip install -r requirements.txt
```

**PowerShell (Windows):**
```powershell
git clone https://github.com/YOUR-USERNAME/telegram-scraper.git
cd telegram-scraper

python -m venv .venv
.\.venv\Scripts\Activate.ps1

pip install -r requirements.txt
```

> If PowerShell refuses to activate the venv ("running scripts is disabled on this system"), allow scripts for the current session only: `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass`. The same applies to `.\quickstart.ps1`.

---

## Configuration (Telegram API keys)

1. Sign in at <https://my.telegram.org> → **API development tools** and create an application. You'll get an `api_id` (a number) and an `api_hash` (a string).
2. Copy the template:

   **Bash:**
   ```bash
   cp .env.example .env
   ```
   **PowerShell:**
   ```powershell
   Copy-Item .env.example .env
   ```

3. Fill in `.env`:

   ```
   API_ID = 1234567
   API_HASH = 'your_api_hash'
   ```

> ⚠️ `.env` holds your private keys. It's listed in `.gitignore`, so never force-add it to the repository.

---

## First login

On the first run of `fetch_raw.py`, Telethon asks for your phone number (international format, e.g. `+48123456789`), the login code and, if you have it enabled, your two-step verification (2FA) password. It then saves the session to `telegram_scraper_session.session`, so later runs don't need to log in again.

> ⚠️ The `.session` file gives **full access to your Telegram account**, just like a password. Never share it or commit it (it's in `.gitignore`).

If the code doesn't arrive (common on servers/VPS), see [Login troubleshooting](#login-troubleshooting-login_oncepy).

---

## Quickstart: test on a small sample

Before a full download (which can take hours for large channels), check on a small sample that login and the whole pipeline work. The quickstart script fetches a limited number of messages into a separate `data_demo/` directory, runs the whole pipeline (fetch → link graph → channel discovery) and previews the results.

**Bash:**
```bash
./quickstart.sh                               # defaults: channels/channels-pl.txt, 20 messages per channel
./quickstart.sh channels/channels-ru.txt 10   # different list and limit
```

**PowerShell:**
```powershell
.\quickstart.ps1
.\quickstart.ps1 -ChannelsFile channels\channels-ru.txt -Limit 10
```

Once you've checked the results, delete `data_demo/` and run the full download without `--limit`.

---

## Downloading data (`fetch_raw.py`)

### Channel lists

Channels are given in a text file: one channel per line, and a line starting with `#` is a comment. Accepted formats: `name`, `@name`, `https://t.me/name`.

```
# Polish channels
olej_w_glowie
@ndp_pl
https://t.me/infokju
```

### Usage

**Bash:**
```bash
python fetch_raw.py --channels channels/channels-ru.txt
python fetch_raw.py --channels channels/channels-pl.txt --out-dir data
python fetch_raw.py --channels channels/channels-ru.txt --channels channels/channels-pl.txt
python fetch_raw.py --channels channels/channels-pl.txt --limit 50     # quick test
```

**PowerShell:**
```powershell
python fetch_raw.py --channels channels\channels-ru.txt
python fetch_raw.py --channels channels\channels-pl.txt --out-dir data
python fetch_raw.py --channels channels\channels-ru.txt --channels channels\channels-pl.txt
python fetch_raw.py --channels channels\channels-pl.txt --limit 50     # quick test
```

### Arguments

| Argument | Required | Default | Description |
|---|---|---|---|
| `--channels` / `-c` | yes | — | File with the channel list. Can be given several times; the lists are merged (without duplicates) |
| `--out-dir` / `-o` | no | `data` | Output directory |
| `--session` | no | `telegram_scraper_session` | Telethon session file name |
| `--limit` / `-n` | no | none (full history) | Max. number of **new** messages per channel, for quick tests. A later run without `--limit` continues from where the limit stopped |

### Output

For each channel, four files named after the channel are created in `--out-dir`:

```
data/
  donbassr.jsonl        primary dataset: one JSON object per line, 34 fields
  donbassr.csv          the same data as CSV (UTF-8 with BOM, QUOTE_ALL), for preview / R
  donbassr_meta.json    channel metadata at fetch time (title, description, subscriber count...)
  donbassr_log.json     fetch session log (duration, message count, gaps, errors)
```

After **all** channels in the list are processed, the script also writes:

```
data/
  channel_links.csv     link graph between channels (see below)
  odkryte_kanaly.csv    newly discovered channels (see below)
```

A log of every run is appended to `fetch_raw.log` in the working directory.

The 34 message columns include: `message_id`, `date_utc`, `edit_date_utc`, `fetch_ts_utc`, `text_raw`, `entities_json`, `grouped_id`, `fwd_from_id`, `post_author`, `views`, `forwards`, `reactions_json`, `replies_count`, `media_type`, `webpage_url`, `webpage_site`, `restriction_reason` and more. See [`SPEC_POBIERANIA.md`](SPEC_POBIERANIA.md) for the full description.

### Resuming

You can safely interrupt the script at any time (Ctrl+C, closing the terminal). On the next run with the same `--out-dir`, each channel resumes from the highest `message_id` already saved, so nothing is downloaded twice.

`_meta.json`, `_log.json`, `.csv` and `channel_links.csv` are regenerated on every run, even when resuming added no new messages, so they always reflect the current state of the `*.jsonl` files.

### Rate limits (FloodWait) and errors

Telegram limits request rates. The script catches `FloodWaitError`, waits the required number of seconds and continues automatically; each event is counted in `<channel>_log.json` (`flood_wait_events`). Unavailable channels (private, deleted, wrong name) are skipped with an entry in `fetch_raw.log`, and the rest of the list continues.

For large channels (tens or hundreds of thousands of posts), a full download can take from minutes to hours per channel.

---

## Channel link graph (`link_graph.py`)

Every post can carry two kinds of link to another channel:

- **mention**: channel A mentions or links channel B in a post (`@name`, a `t.me/name` link, a hidden link under text). This is a reference signal: it may be a citation, a polemic or a recommendation.
- **forward**: channel A forwards a post that originated in channel B. This is an unambiguous signal of direct content amplification.

The two types are **deliberately kept separate** (the `link_type` column) because they carry different interpretive weight.

The graph is rebuilt automatically at the end of `fetch_raw.py`, from **every** `*.jsonl` file in `--out-dir`, not only the channels from the current run. You can also rebuild it offline, without connecting to Telegram:

**Bash:**
```bash
python link_graph.py --out-dir data
```
**PowerShell:**
```powershell
python link_graph.py --out-dir data
```

### `channel_links.csv`

An edge list ready for `networkx` / Gephi / D3:

| Column | Description |
|---|---|
| `source` | source channel (the one that links/forwards) |
| `target` | target channel |
| `link_type` | `mention` \| `forward` |
| `weight` | number of occurrences of this (source, target, type) triple across the corpus |
| `target_resolved` | `True` if `target` is a confirmed channel name; `False` if it's a placeholder ID (see below) |
| `first_seen_utc` | date of the earliest post with this edge |
| `last_seen_utc` | date of the latest post with this edge |

**About `target_resolved = False`:** this mostly concerns forwards from channels that aren't in your corpus yet. `target` is then a stable placeholder `id:<channel_id>` (channel IDs don't change in the Telegram API) or, if even the ID is unavailable, `name:<fwd_from_name>`. If you later add that channel to your list, the edge **resolves to its name automatically** the next time the graph is rebuilt.

Private links (`t.me/+invite`, `t.me/joinchat/...`) are skipped, since they contain no channel name.

---

## Discovering new channels (`discover_channels.py`)

`channel_links.csv` also contains edges to channels that aren't on your `--channels` lists: channels that get mentioned or forwarded but that you don't scrape yet. They're natural candidates for expanding the corpus.

The list is rebuilt automatically at the very end of `fetch_raw.py`, or you can rebuild it on already-downloaded data:

**Bash:**
```bash
python discover_channels.py --out-dir data \
    --channels channels/channels-pl.txt --channels channels/channels-ru.txt
```
**PowerShell:**
```powershell
python discover_channels.py --out-dir data `
    --channels channels\channels-pl.txt --channels channels\channels-ru.txt
```

| Argument | Required | Default | Description |
|---|---|---|---|
| `--out-dir` / `-o` | no | `data` | Directory containing `channel_links.csv` |
| `--channels` / `-c` | yes | — | Channel list file(s) already tracked (the same as for `fetch_raw.py`); can be given several times |
| `--output` | no | `<out-dir>/odkryte_kanaly.csv` | Output path |

Any channel that already has a `<channel>.jsonl` in `--out-dir` also counts as tracked, even if it's missing from the list file.

### `odkryte_kanaly.csv`

| Column | Description |
|---|---|
| `channel` | discovered channel name (not on the `--channels` lists) |
| `mention_count` | sum of the weights of all edges (mention + forward) pointing to this channel |
| `mention_count_type` | breakdown of the sum, e.g. `mention:4, forward:1` |
| `mentioned_in_channels` | source channels (sorted by weight, descending), joined with `\|` |
| `n_source_channels` | how many different source channels it comes from |
| `last_updated` | when the row was generated (UTC) |

Unresolved targets (`id:...`, `name:...`) are left out because their real username is unknown. They remain visible in `channel_links.csv`.

The file is meant for **manual review**: the script never adds anything to `channels/*.txt` by itself.

---

## Graph analysis and Gephi export (`examples/analyze_graph.py`)

Loads `channel_links.csv` into a `networkx.DiGraph`, prints basic network statistics (top channels by mentions/forwards) and can export the graph to GraphML for [Gephi](https://gephi.org/).

| Argument | Required | Default | Description |
|---|---|---|---|
| `--links` / `-l` | yes | — | Path to `channel_links.csv` |
| `--type` | no | both | Limit to one edge type: `mention` or `forward` |
| `--export` | no | — | Save the graph as GraphML at this path |
| `--top` | no | `15` | How many items to show in the rankings |

**Bash:**
```bash
pip install networkx   # if not installed yet

python examples/analyze_graph.py --links data/channel_links.csv
python examples/analyze_graph.py --links data/channel_links.csv --type forward --top 30
python examples/analyze_graph.py --links data/channel_links.csv --export data/graph.graphml
```

**PowerShell:**
```powershell
pip install networkx   # if not installed yet

python examples\analyze_graph.py --links data\channel_links.csv
python examples\analyze_graph.py --links data\channel_links.csv --type forward --top 30
python examples\analyze_graph.py --links data\channel_links.csv --export data\graph.graphml
```

You can open the `.graphml` file straight in Gephi (force-directed layout, community detection, colouring by `link_type`).

---

## Login troubleshooting (`login_once.py`)

`API_ID`/`API_HASH` are only application keys. The login code protects the account itself and can't be bypassed through configuration. Common reasons the code doesn't arrive:

1. **The code arrives in the Telegram app, not by SMS.** If you're logged in on another device (phone, desktop, web), check the system chat "Telegram" there.
2. **Wrong number format.** Use the full international format with `+` and the country code, e.g. `+48123456789`.
3. **You're running on a server/VPS.** This is the most common cause: Telegram often withholds codes for logins from data-centre IP addresses, especially for new `API_ID`s or newly registered numbers. It's Telegram's anti-spam protection, not a bug in this project.
4. **FloodWait.** Too many login attempts in a short time temporarily block sending codes. Wait a few dozen minutes.

**Fix for case 3:** log in once on your regular computer, where the code arrives normally, and move the session to the target machine through `.env`:

**Bash:**
```bash
python login_once.py
python login_once.py --force-sms     # force SMS instead of the default method
```
**PowerShell:**
```powershell
python login_once.py
python login_once.py --force-sms
```

`login_once.py` calls `send_code_request()` explicitly and **prints exactly which channel Telegram says it used to send the code** (SMS, Telegram app, voice call, flash call…), so you know where to look. It then asks for the code (and 2FA password, if any) and finally prints a long string (`StringSession`). Paste it into `.env` on the target machine:

```
TG_SESSION_STRING = 'pasted_string'
```

`fetch_raw.py` detects `TG_SESSION_STRING` automatically and uses it instead of phone login. Without it, the script falls back to the `.session` file as usual.

> ⚠️ `TG_SESSION_STRING` gives **full access to your Telegram account**, just like the `.session` file. Treat it like a password.

---

## Quality control

Before treating a download as complete, run checks 1–5 described in `SPEC_POBIERANIA.md` (section 8): punctuation present, multi-line texts preserved, entities present, ID coverage, albums. A non-zero `gaps_count` in `_log.json` is expected, not an error: gaps in `message_id` numbering correspond to deleted posts.

---

## Security: what must never go to GitHub

These files are already in `.gitignore`. Never add them with `git add -f`:

| File | Why |
|---|---|
| `.env` | your `API_ID`, `API_HASH` and possibly `TG_SESSION_STRING` |
| `*.session` | logged-in Telegram session: full access to your account |
| `data/`, `data-*/`, `data_*/`, `*.jsonl` | downloaded posts: large, and third-party content |
| `*.log` | run logs (reveal which channels you scrape and when) |

Before your first push, check what git will include:

```bash
git status
git check-ignore -v .env *.session     # should list both as ignored
```

If you ever committed a secret by mistake, deleting it in a later commit isn't enough, because it stays in the history. Revoke it immediately: end all other sessions in Telegram (**Settings → Devices → Terminate all other sessions**) and, if needed, create a new application at my.telegram.org.

---

## Ethics and terms of use

- The scripts are intended for **public channels** and for research use. Respect [Telegram's Terms of Service](https://telegram.org/tos) and [API Terms](https://core.telegram.org/api/terms), as well as the law and research-ethics rules that apply to you (e.g. GDPR).
- Posts are third-party content. Don't republish downloaded datasets without checking whether you're allowed to.
- Comments from discussion groups come from private individuals: anonymise them and avoid quoting them verbatim (see `SPEC_POBIERANIA.md`, section 3.4).
