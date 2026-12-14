"""
Quality control of raw JSONL files (read-only access to the sources).

    python data_check.py RESULT.csv FILE_OR_DIR [...]

One result row = one channel. The channel's language: the share of text
posts (>= 20 letters, from --since) recognized by script and frequent
words. By default --since is unset, which means no limit = whole
history; posts before --since are excluded from the windowed statistics.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import date
from pathlib import Path

WORD = re.compile(r"[^\W\d_]+")
CYR = re.compile(r"[Ѐ-ӿ]")
UKR = re.compile(r"[іїєґІЇЄҐ]")
# Language stopword dictionaries and Cyrillic-script heuristics - this
# is data, not UI text; they stay unchanged.
STOP = {
    "pl": set("się nie że jest na do to przez dla od oraz są jak był było ale czy już tylko ze po który która które tego być może".split()),
    "en": set("the of and to in is for that with on was are this by from has have it as be not will".split()),
    "de": set("der die das und ist nicht von mit den ein eine auf für sich dem des im zu wird auch".split()),
    "it": set("il di che la è per un una non con del della sono gli le nel alla".split()),
    "fr": set("le la les des et est une dans pour que qui pas sur du au avec ce".split()),
    "es": set("el la los de que y en un una por con para del las se no es".split()),
    "hu": set("a az és hogy nem is egy meg ez volt csak már mint".split()),
}


def lang(text: str) -> str | None:
    text = re.sub(r"https?://\S+|@\w+", " ", text)
    letters = sum(map(str.isalpha, text))
    if letters < 20:
        return None
    if len(CYR.findall(text)) > letters * 0.5:
        return "uk" if len(UKR.findall(text)) > letters * 0.02 else "ru"
    words = [w.lower() for w in WORD.findall(text)]
    scores = {k: sum(w in s for w in words) for k, s in STOP.items()}
    best = max(scores, key=scores.get)
    if scores[best]:
        return best
    return "pl" if re.search(r"[ąęłśźż]", text.lower()) else "?"


def check(path: Path, since: str | None) -> dict:
    n = bad = in_window = text = media = fwd = edited = noviews = nodate = unordered = 0
    ids, langs, months, chans, cols = set(), Counter(), Counter(), Counter(), Counter()
    days: set[str] = set()
    first = last = None
    prev = -1
    with path.open(encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except ValueError:
                bad += 1
                continue
            n += 1
            mid = r["message_id"]
            unordered += mid < prev
            prev = mid
            ids.add(mid)
            chans[r.get("channel_id")] += 1
            cols[len(r)] += 1
            d = r.get("date_utc")
            if not d:
                nodate += 1
                continue
            first = min(first or d, d)
            last = max(last or d, d)
            if since and d < since:
                continue
            in_window += 1
            months[d[:7]] += 1
            days.add(d[:10])
            t = r.get("text_raw") or ""
            if t.strip():
                text += 1
                langs[lang(t)] += 1
            media += bool(r.get("media_type"))
            fwd += r.get("fwd_from_id") is not None or bool(r.get("fwd_from_name"))
            edited += bool(r.get("edit_date_utc"))
            noviews += r.get("views") is None
    ds = sorted(map(date.fromisoformat, days))
    gaps = [((b - a).days, a) for a, b in zip(ds, ds[1:])]
    gap = max(gaps, default=(0, None))
    langs.pop(None, None)
    tot = sum(langs.values())
    log_p = path.with_name(path.stem + "_log.json")
    log = json.loads(log_p.read_text(encoding="utf-8")) if log_p.exists() else {}
    log_n = log.get("n_messages_total", log.get("n_snapshot"))
    share = lambda x, y: round(x / y, 3) if y else ""
    return {
        "channel": path.stem, "file": path.as_posix(), "mb": round(path.stat().st_size / 1e6, 1),
        "language": langs.most_common(1)[0][0] if tot else "", "language_share": share(langs.most_common(1)[0][1], tot) if tot else "",
        "share_pl": share(langs["pl"], tot), "share_ru": share(langs["ru"], tot), "share_uk": share(langs["uk"], tot),
        "posts": n, "posts_in_window": in_window, "text_posts_in_window": text,
        "media_share": share(media, in_window), "forward_share": share(fwd, in_window),
        "edited_share": share(edited, in_window), "no_views_share": share(noviews, in_window),
        "first_post": (first or "")[:10], "last_post": (last or "")[:10],
        "longest_gap_days": gap[0], "gap_from": gap[1] or "",
        "bad_lines": bad, "duplicate_ids": n - len(ids), "no_date": nodate, "out_of_order": unordered,
        "channel_ids": len(chans), "field_counts": "/".join(map(str, sorted(cols))),
        "matches_log": "" if log_n is None else int(log_n == n), "log_errors": len(log.get("errors") or []),
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Quality control of raw JSONL scrape files: writes one summary row per channel to a CSV.",
    )
    parser.add_argument("output", type=Path,
                        help="Path of the output CSV file with the per-channel summary")
    parser.add_argument("inputs", type=Path, nargs="+",
                        help="Input *.jsonl files or directories containing them")
    parser.add_argument("--since", metavar="YYYY-MM-DD", default=None,
                        help="Include only posts dated on or after this date in the windowed "
                             "statistics (default: no limit = whole history)")
    args = parser.parse_args()

    files = []
    for p in args.inputs:
        files += sorted(p.glob("*.jsonl")) if p.is_dir() else [p]
    files.sort(key=lambda p: -p.stat().st_size)
    since = date.fromisoformat(args.since).isoformat() if args.since else None
    with ProcessPoolExecutor() as ex:
        rows = sorted(ex.map(check, files, [since] * len(files)), key=lambda r: r["file"])
    with args.output.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, rows[0].keys())
        w.writeheader()
        w.writerows(rows)
    print(f"{len(rows)} files -> {args.output}")


if __name__ == "__main__":
    main()
