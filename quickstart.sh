#!/usr/bin/env bash
# Szybki test calego pipeline'u na malej probce danych.
# Pobiera po --limit wiadomosci z kilku kanalow, buduje graf powiazan
# i szuka nowych kanalow - zeby sprawdzic, ze wszystko dziala, zanim
# odpalisz pelne pobieranie (ktore moze trwac godziny).
#
# Uzycie:
#   ./quickstart.sh                       # domyslnie channels/channels-pl.txt, limit 20
#   ./quickstart.sh channels/channels-ru.txt 10
#
set -euo pipefail

CHANNELS_FILE="${1:-channels/channels-pl.txt}"
LIMIT="${2:-20}"
OUT_DIR="data_demo"

echo "=== Quickstart: fetch_raw.py -> link_graph.py -> discover_channels.py ==="
echo "Lista kanalow : $CHANNELS_FILE"
echo "Limit/kanal   : $LIMIT wiadomosci"
echo "Katalog wyjsc.: $OUT_DIR"
echo

if [ ! -f ".env" ]; then
    echo "BLAD: brak pliku .env. Skopiuj .env.example do .env i uzupelnij API_ID/API_HASH:"
    echo "  cp .env.example .env"
    exit 1
fi

if [ ! -f "$CHANNELS_FILE" ]; then
    echo "BLAD: nie znaleziono pliku $CHANNELS_FILE"
    exit 1
fi

# fetch_raw.py sam uruchamia link_graph.py i discover_channels.py na koncu,
# wiec jedno wywolanie wystarcza na caly pipeline.
python fetch_raw.py --channels "$CHANNELS_FILE" --out-dir "$OUT_DIR" --limit "$LIMIT"

echo
echo "=== Gotowe. Zawartosc $OUT_DIR: ==="
ls -la "$OUT_DIR"

echo
echo "=== Podglad channel_links.csv (jesli powstal - potrzebne >=1 mention/forward): ==="
if [ -f "$OUT_DIR/channel_links.csv" ]; then
    column -s, -t < "$OUT_DIR/channel_links.csv" | head -10
else
    echo "(brak - przy tak malym limicie moglo nie byc zadnych mentions/forwardow w probce)"
fi

echo
echo "=== Podglad odkryte_kanaly.csv: ==="
if [ -f "$OUT_DIR/odkryte_kanaly.csv" ]; then
    column -s, -t < "$OUT_DIR/odkryte_kanaly.csv" | head -10
else
    echo "(brak pliku)"
fi

echo
echo "Jesli wszystko wyglada dobrze, usun $OUT_DIR (to byl tylko test) i odpal"
echo "pelne pobieranie bez --limit:"
echo "  rm -rf $OUT_DIR"
echo "  python fetch_raw.py --channels $CHANNELS_FILE --out-dir data"
