"""
Remove duplicate CHANNELS: the same channel (channel_id) fetched under
two usernames.
======================================================================
Happens when a channel changed its name or has several active names
(e.g. breakingmash -> mash).  New duplicates are already caught by
fetch_raw.py; this script cleans up those fetched earlier.

    python dedupe_channels.py                 # report only, changes nothing
    python dedupe_channels.py --apply         # apply (not during a fetch!)

The files under the channel's current username are kept.  Posts that
existed only in the duplicate (e.g. deleted from the channel between
fetches) are appended to them.  The duplicate's files move to
<out-dir>/_duplicates/ (no script reads them there; delete manually),
and the old name goes to channel_aliases.json, so mentions of
@old_name count in the graph as mentions of the right channel.
"""
from __future__ import annotations

import argparse
import json
import shutil
from collections import defaultdict
from pathlib import Path

from common import load_json, load_state, save_state, scan_jsonl, generate_csv
from link_graph import add_alias, normalize_channel

TRASH_DIR = "_duplicates"


def find_duplicates(out_dir: Path) -> list[tuple[str, list[str]]]:
    """[(name to keep, [duplicates])]"""
    groups: dict[int, list[str]] = defaultdict(list)
    meta: dict[str, dict] = {}
    for p in sorted(out_dir.glob("*_meta.json")):
        name = p.name[:-len("_meta.json")]
        m = load_json(p)
        if m.get("channel_id") and (out_dir / f"{name}.jsonl").exists():
            groups[m["channel_id"]].append(name)
            meta[name] = m
    out = []
    for names in groups.values():
        if len(names) > 1:
            keep = max(names, key=lambda n: (normalize_channel(meta[n].get("username") or "") == n,
                                             (out_dir / f"{n}.jsonl").stat().st_size))
            out.append((keep, [n for n in names if n != keep]))
    return out


def merge_rows(keep: Path, other: Path) -> int:
    """Append to `keep` the rows with message_ids missing there."""
    have = set(scan_jsonl(keep)["ids"])
    extra = {}
    with other.open(encoding="utf-8") as f:
        for line in f:
            if line.strip():
                mid = json.loads(line)["message_id"]
                if mid not in have:
                    extra[mid] = line.rstrip("\n")
    if not extra:
        return 0
    with keep.open(encoding="utf-8") as f:
        rows = [(json.loads(ln)["message_id"], ln.rstrip("\n")) for ln in f if ln.strip()]
    rows = sorted(rows + list(extra.items()), key=lambda r: r[0])
    tmp = keep.with_name(keep.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        f.writelines(ln + "\n" for _, ln in rows)
    tmp.replace(keep)
    return len(extra)


def merge_duplicate(out_dir: Path, keep: str, dup: str, state: dict) -> int:
    keep_path = out_dir / f"{keep}.jsonl"
    n_extra = merge_rows(keep_path, out_dir / f"{dup}.jsonl")
    stats = scan_jsonl(keep_path)
    if n_extra:
        generate_csv(keep_path, out_dir / f"{keep}.csv")
    for kind, values in (
        ("log", {"n_messages_total": stats["n"], "id_range": stats["id_range"], "gaps_count": stats["gaps"]}),
        ("meta", {"fetch_range_from": stats["date_min"], "fetch_range_to": stats["date_max"]}),
    ):
        p = out_dir / f"{keep}_{kind}.json"
        if p.exists():
            p.write_text(json.dumps({**load_json(p), **values}, ensure_ascii=False, indent=2),
                         encoding="utf-8")

    add_alias(out_dir, dup, keep)
    nodes = state["nodes"]
    if keep in nodes and dup in nodes:
        k, d = nodes[keep], nodes[dup]
        k["depth"] = min(k["depth"], d["depth"])
        k["discovered_from"] = list(dict.fromkeys(
            (k.get("discovered_from") or []) + (d.get("discovered_from") or [])))
        for f in ("discovery_weight", "discovery_mention", "discovery_forward"):
            k[f] = (k.get(f) or 0) + (d.get(f) or 0)
        k["n_messages"] = stats["n"]
        d.update(status="duplicate", duplicate_of=keep)
    save_state(out_dir, state)

    trash = out_dir / TRASH_DIR
    trash.mkdir(exist_ok=True)
    for suffix in (".jsonl", ".csv", "_meta.json", "_log.json"):
        p = out_dir / f"{dup}{suffix}"
        if p.exists():
            shutil.move(str(p), str(trash / p.name))
    return n_extra


def main() -> None:
    p = argparse.ArgumentParser(description="Merge channels fetched twice under different names")
    p.add_argument("--out-dir", "-o", default="data-crawl", type=Path)
    p.add_argument("--apply", action="store_true", help="Apply changes (without it: report only)")
    a = p.parse_args()
    dups = find_duplicates(a.out_dir)
    if not dups:
        print("No duplicate channels.")
        return
    state = load_state(a.out_dir)
    for keep, others in dups:
        for dup in others:
            if a.apply:
                n = merge_duplicate(a.out_dir, keep, dup, state)
                print(f"{dup} -> {keep}: appended {n} missing posts, "
                      f"files moved to {a.out_dir / TRASH_DIR}")
            else:
                print(f"{dup} is the same channel as {keep} (run with --apply to remove)")


if __name__ == "__main__":
    main()
