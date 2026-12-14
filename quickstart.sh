#!/usr/bin/env bash
# Quick test of the whole pipeline on a small sample of data.
# Fetches --limit messages from a few channels, builds the link graph
# and discovers new channels - to make sure everything works before
# you run the full download (which can take hours).
#
# Usage:
#   ./quickstart.sh                       # default channels/channels-pl.txt, limit 20
#   ./quickstart.sh channels/channels-ru.txt 10
#
set -euo pipefail

CHANNELS_FILE="${1:-channels/channels-pl.txt}"
LIMIT="${2:-20}"
OUT_DIR="data_demo"

echo "=== Quickstart: fetch_raw.py -> link_graph.py -> discover_channels.py ==="
echo "Channel list  : $CHANNELS_FILE"
echo "Limit/channel : $LIMIT messages"
echo "Output dir    : $OUT_DIR"
echo

if [ ! -f ".env" ]; then
    echo "ERROR: no .env file. Copy .env.example to .env and fill in API_ID/API_HASH:"
    echo "  cp .env.example .env"
    exit 1
fi

if [ ! -f "$CHANNELS_FILE" ]; then
    echo "ERROR: file $CHANNELS_FILE not found"
    exit 1
fi

# fetch_raw.py runs link_graph.py and discover_channels.py itself at the
# end, so a single invocation is enough for the whole pipeline.
python fetch_raw.py --channels "$CHANNELS_FILE" --out-dir "$OUT_DIR" --limit "$LIMIT"

echo
echo "=== Done. Contents of $OUT_DIR: ==="
ls -la "$OUT_DIR"

echo
echo "=== Preview of channel_links.csv (if it was created - requires >=1 mention/forward): ==="
if [ -f "$OUT_DIR/channel_links.csv" ]; then
    column -s, -t < "$OUT_DIR/channel_links.csv" | head -10
else
    echo "(missing - with such a small limit there may have been no mentions/forwards in the sample)"
fi

echo
echo "=== Preview of discovered_channels.csv: ==="
if [ -f "$OUT_DIR/discovered_channels.csv" ]; then
    column -s, -t < "$OUT_DIR/discovered_channels.csv" | head -10
else
    echo "(file missing)"
fi

echo
echo "If everything looks good, delete $OUT_DIR (it was only a test) and run"
echo "the full download without --limit:"
echo "  rm -rf $OUT_DIR"
echo "  python fetch_raw.py --channels $CHANNELS_FILE --out-dir data"
