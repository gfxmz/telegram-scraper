[English version](README.md)

# Telegram raw scraper + graf powiązań między kanałami

Pobiera pełną historię postów z podanych kanałów Telegram i zapisuje ją
**bez żadnego przetwarzania** — dokładnie tak, jak zwraca API. Dodatkowo,
po każdym pobraniu, buduje **graf powiązań między kanałami** (kto kogo
wspomina/linkuje, kto od kogo przekazuje posty) — gotowy pod dalszą
analizę sieciową i wizualizację przepływu treści.

Format wyjściowy wiadomości zgodny ze specyfikacją `SPEC_POBIERANIA.md`
(34 kolumny na wiadomość, zachowana interpunkcja, encje formatowania,
reakcje, albumy).

## Zasada nadrzędna

Pobieranie nie przetwarza. Żadne czyszczenie tekstu, normalizacja ani
usuwanie interpunkcji nie odbywa się na tym etapie — to zadanie
skryptów analitycznych, na kopii danych.

## Struktura repozytorium

```
telegram-scraper/
├── fetch_raw.py              # główny skrypt pobierający
├── link_graph.py             # moduł budujący graf powiązań (mentions + forwardy)
├── discover_channels.py      # moduł wykrywający nowe (niesledzone) kanały
├── login_once.py              # jednorazowe logowanie -> przenosna sesja (StringSession)
├── quickstart.sh              # szybki test calego pipeline'u na malej probce (bash)
├── quickstart.ps1             # to samo dla PowerShell (Windows)
├── requirements.txt
├── SPEC_POBIERANIA.md        # pełna specyfikacja 34 kolumn danych wiadomości
├── .env.example               # wzorzec konfiguracji API (skopiuj do .env)
├── .gitignore
├── README.md                  # README po angielsku
├── README.pl.md               # ten plik
├── channels/
│   ├── channels-pl.txt        # przykładowa lista kanałów PL
│   └── channels-ru.txt        # przykładowa lista kanałów RU
└── examples/
    └── analyze_graph.py       # przykładowa analiza/eksport grafu (networkx, GraphML)
```

`data/` (katalog wyjściowy pobierania) nie jest częścią repozytorium —
jest tworzony przy pierwszym uruchomieniu i wykluczony w `.gitignore`,
bo zawiera duże, regenerowalne pliki danych.

## Wymagania

- Python 3.10+
- Konto Telegram i dane z https://my.telegram.org (API_ID, API_HASH)

## Instalacja

```bash
git clone <adres-tego-repozytorium>
cd telegram-scraper
pip install -r requirements.txt
```

## Konfiguracja

```bash
cp .env.example .env
```

Uzupełnij plik `.env`:

```
API_ID = twoj_api_id
API_HASH = 'twoj_api_hash'
```

Przy pierwszym uruchomieniu Telethon poprosi o numer telefonu i kod
logowania, a następnie zapisze sesję w pliku `<nazwa_sesji>.session`
(domyślnie `telegram_scraper_session.session`) — kolejne uruchomienia
już nie wymagają logowania.

## Quickstart — szybki test na małej próbce

Zanim odpalisz pełne pobieranie (które dla dużych kanałów może trwać
godziny), sprawdź na małej próbce, że logowanie i cały pipeline
działają:

```bash
./quickstart.sh                              # domyślnie channels/channels-pl.txt, 20 wiad./kanał
./quickstart.sh channels/channels-ru.txt 10   # inna lista, inny limit
```

Windows (PowerShell):

```powershell
.\quickstart.ps1
.\quickstart.ps1 -ChannelsFile channels\channels-ru.txt -Limit 10
```

Skrypt pobiera ograniczoną liczbę wiadomości (`--limit`) do osobnego
katalogu `data_demo/`, uruchamia cały pipeline (fetch → graf powiązań
→ wykrywanie nowych kanałów — dzieje się to automatycznie, patrz
niżej) i pokazuje podgląd wyników. Przy pierwszym uruchomieniu
Telethon zapyta o numer telefonu i kod logowania (interaktywnie w
terminalu). Po weryfikacji usuń `data_demo/` i uruchom pełne
pobieranie bez `--limit`.

## Rozwiązywanie problemów

### Nie dostaję kodu aktywacyjnego z Telegrama

`API_ID`/`API_HASH` w `.env` to tylko klucze aplikacji — kod
aktywacyjny jest zabezpieczeniem samego konta i nie da się go pominąć
przez konfigurację. Najczęstsze przyczyny i rozwiązania:

1. **Kod przychodzi w aplikacji Telegram, nie SMS-em** — jeśli masz
   już aktywną sesję na innym urządzeniu (telefon/desktop/web),
   sprawdź tam czat systemowy "Telegram", zanim zaczniesz szukać SMS-a.
2. **Zły format numeru** — musi być pełny format międzynarodowy z `+`
   i kierunkowym, np. `+48123456789`.
3. **Uruchamiasz skrypt na serwerze/VPS** — to najczęstsza przyczyna.
   Telegram często **celowo wstrzymuje wysyłkę kodu**, gdy żądanie
   logowania przychodzi z adresu IP centrum danych (typowe dla
   automatyzacji/botów), zwłaszcza dla nowych `API_ID` albo świeżo
   rejestrowanych numerów. To ich ochrona antyspamowa, nie błąd w tym
   projekcie.
4. **FloodWait** — zbyt wiele prób logowania w krótkim czasie
   tymczasowo blokuje wysyłkę kodu. Odczekaj kilkanaście minut.

**Rozwiązanie punktu 3** (serwer/VPS): zaloguj się raz na swoim
zwykłym komputerze/telefonie, gdzie kod normalnie dochodzi, a
wygenerowaną sesję przenieś na docelową maszynę przez `.env` — bez
ponownego logowania się tam:

```bash
# na komputerze, gdzie logowanie dziala normalnie:
python login_once.py
```

W przeciwieństwie do zwykłego uruchomienia `fetch_raw.py` (które
korzysta z "czarnej skrzynki" `client.start()`), `login_once.py` woła
`send_code_request()` jawnie i **wypisuje dokładnie, jakim kanałem
Telegram deklaruje wysłanie kodu** (SMS / aplikacja Telegram /
połączenie głosowe / "flash call" / ...) — więc od razu wiesz, gdzie
szukać, zamiast zgadywać:

```
Telegram deklaruje wyslanie kodu przez: APLIKACJA TELEGRAM (nie SMS!) — sprawdz czat
'Telegram' w aplikacji na innym zalogowanym urzadzeniu (telefon/desktop/web).
```

Jeśli chcesz wymusić SMS zamiast domyślnej metody:

```bash
python login_once.py --force-sms
```

Skrypt zapyta o numer telefonu, kod (i hasło 2FA, jeśli masz), a na
końcu wypisze długi łańcuch znaków (`StringSession`). Wklej go do
`.env` na docelowej maszynie:

```
TG_SESSION_STRING = 'wklejony_lancuch'
```

`fetch_raw.py` automatycznie wykryje `TG_SESSION_STRING` w `.env` i
użyje go zamiast logowania przez telefon. Jeśli zmiennej nie ma,
zachowanie jest bez zmian — logowanie plikiem `.session` jak dotychczas.

**Uwaga bezpieczeństwa:** `TG_SESSION_STRING` daje pełny dostęp do
Twojego konta Telegram, tak samo jak plik `.session` — traktuj go jak
hasło. `.env` jest już w `.gitignore` tego projektu.

## Użycie — pobieranie danych

Kanały do pobrania podaje się plikiem tekstowym (jeden kanał na
wiersz, `#` na początku wiersza = komentarz). Dopuszczalne formaty
wiersza: `nazwa`, `@nazwa`, `https://t.me/nazwa`.

```bash
python fetch_raw.py --channels channels/channels-ru.txt
python fetch_raw.py --channels channels/channels-pl.txt --out-dir data
python fetch_raw.py --channels channels/channels-ru.txt --channels channels/channels-pl.txt
```

| Parametr | Wymagany | Domyślnie | Opis |
|---|---|---|---|
| `--channels` / `-c` | tak | — | Plik z listą kanałów. Można podać kilkukrotnie, listy zostaną połączone (bez duplikatów) |
| `--out-dir` / `-o` | nie | `data` | Katalog na pliki wynikowe |
| `--session` | nie | `telegram_scraper_session` | Nazwa pliku sesji Telethon |
| `--limit` / `-n` | nie | brak (pełna historia) | Maks. liczba **nowych** wiadomości na kanał — do szybkich testów. Kolejne uruchomienie bez `--limit` dokończy pobieranie od miejsca, w którym limit został osiągnięty (normalny mechanizm wznawiania) |

### Wynik pobierania

Dla każdego kanału w katalogu `--out-dir` powstają cztery pliki
nazwane nazwą kanału:

```
data/
  donbassr.jsonl        zbiór podstawowy — jeden obiekt JSON na wiersz, 34 pola
  donbassr.csv          ten sam zbiór jako CSV (UTF-8 z BOM, QUOTE_ALL) — podgląd, R
  donbassr_meta.json    metadane kanału w momencie pobrania (tytuł, opis, liczba subskrybentów...)
  donbassr_log.json     log sesji pobierania (czas trwania, liczba wiadomości, luki, błędy)
```

Pełny opis 34 kolumn (`message_id`, `text_raw`, `entities_json`,
`reactions_json`, `grouped_id`, `post_author`, ...) i uzasadnienie
każdej z nich znajduje się w `SPEC_POBIERANIA.md`.

Po przetworzeniu **wszystkich** kanałów z listy skrypt automatycznie
przelicza także graf powiązań (patrz niżej) — nie trzeba tego wołać
osobno.

### Wznawianie

Skrypt jest bezpieczny do przerwania w dowolnym momencie (Ctrl+C,
zamknięcie terminala). Przy kolejnym uruchomieniu z tym samym
`--out-dir` każdy kanał jest wznawiany od najwyższego już zapisanego
`message_id` — nie pobiera ponownie tego, co już ma. Dla dużych
kanałów (dziesiątki-setki tysięcy postów) pełne pobranie może trwać
godziny.

`_meta.json`, `_log.json`, `.csv` oraz `channel_links.csv` są
generowane na nowo po każdym uruchomieniu (nawet gdy wznowienie nie
dodało nowych wiadomości), więc zawsze odzwierciedlają aktualny stan
`*.jsonl`.

### FloodWait i błędy

Telegram ogranicza tempo zapytań. Skrypt łapie `FloodWaitError`, czeka
wskazaną liczbę sekund i wznawia pobieranie automatycznie — zdarzenie
jest liczone w `<channel>_log.json` (`flood_wait_events`). Kanały
niedostępne (prywatne, usunięte, nieprawidłowa nazwa) są pomijane z
wpisem w logu (`fetch_raw.log`), reszta listy jest kontynuowana.

---

## Graf powiązań między kanałami (`link_graph.py`)

### Po co

Każdy post może zawierać dwa rodzaje śladów powiązania z innym kanałem:

- **mention** — kanał A wspomina/linkuje kanał B w treści posta
  (`@nazwa`, link `t.me/nazwa`, ukryty link pod tekstem). Sygnał
  odniesienia — może być cytowaniem, polemiką, rekomendacją.
- **forward** — kanał A przekazuje (forward) post pochodzący z
  kanału B. Sygnał jednoznaczny — bezpośrednia amplifikacja treści.

Te dwa typy są **celowo rozdzielone** (kolumna `link_type`), bo mają
różną wagę interpretacyjną — łączenie ich w jedną liczbę zatarłoby tę
różnicę.

### Kiedy się liczy

Automatycznie, na końcu `fetch_raw.py`, po przetworzeniu wszystkich
kanałów z listy. Graf jest przeliczany na podstawie **całego**
katalogu `--out-dir` (wszystkich `*.jsonl`, nie tylko kanałów z
bieżącego uruchomienia) — więc wagi krawędzi są zawsze spójne z
aktualnym stanem danych, tak samo jak `_meta.json`/`_log.json`/`.csv`.

Można go też przeliczyć osobno, bez łączenia się z Telegramem, na
danych już pobranych:

```bash
python link_graph.py --out-dir data
```

### Wynik: `data/channel_links.csv`

Lista krawędzi (edge list) gotowa pod `networkx` / Gephi / D3:

| Kolumna | Opis |
|---|---|
| `source` | kanał źródłowy (ten, który linkuje/przekazuje) |
| `target` | kanał docelowy |
| `link_type` | `mention` \| `forward` |
| `weight` | liczba wystąpień tej pary (source, target, type) w całym korpusie |
| `target_resolved` | `True` jeśli `target` to potwierdzona nazwa kanału; `False` jeśli to zastępczy identyfikator (patrz niżej) |
| `first_seen_utc` | data najwcześniejszego posta z tą krawędzią |
| `last_seen_utc` | data najpóźniejszego posta z tą krawędzią |

**O `target_resolved = False`:** dotyczy głównie forwardów z kanału,
którego jeszcze nie ma w Twoim korpusie. Wtedy `target` to trwały
zastępczy identyfikator `id:<channel_id>` (channel_id jest stabilny w
czasie w API Telegrama) albo, gdy nawet ID jest niedostępne,
`name:<fwd_from_name>`. Jeśli później dopiszesz ten kanał do listy
pobierania, krawędź **automatycznie dorozwiąże się** do nazwy przy
kolejnym przeliczeniu grafu — nic nie trzeba przeliczać wstecz ręcznie.

Linki prywatne (`t.me/+zaproszenie`, `t.me/joinchat/...`) są
pomijane — nie ma tam nazwy kanału do odzyskania.

### Przykładowa analiza / wizualizacja

`examples/analyze_graph.py` wczytuje `channel_links.csv` do
`networkx.DiGraph`, wypisuje podstawowe statystyki sieci i (opcjonalnie)
eksportuje graf do formatu GraphML pod Gephi:

```bash
pip install networkx   # jeśli jeszcze nie zainstalowany

# statystyki w konsoli (top kanały wg liczby wzmianek/przekazań)
python examples/analyze_graph.py --links data/channel_links.csv

# tylko forwardy, tylko mentions
python examples/analyze_graph.py --links data/channel_links.csv --type forward

# eksport do Gephi
python examples/analyze_graph.py --links data/channel_links.csv --export data/graph.graphml
```

Plik `.graphml` można od razu otworzyć w [Gephi](https://gephi.org/)
do wizualizacji przepływu treści (layout siłowy, wykrywanie
społeczności/klastrów, kolorowanie po `link_type`).

---

## Odkrywanie nowych kanałów (`discover_channels.py`)

### Po co

`channel_links.csv` zawiera też krawędzie do kanałów, których jeszcze
nie ma na Twoich listach `--channels` — czyli kanały wspominane albo
będące źródłem forwardów, ale samodzielnie nieprzeszukiwane. To
naturalni kandydaci do rozszerzenia korpusu.

### Kiedy się liczy

Automatycznie, na samym końcu `fetch_raw.py`, zaraz po zbudowaniu
grafu powiązań. Można też przeliczyć osobno, na już pobranych danych:

```bash
python discover_channels.py --out-dir data \
    --channels channels/channels-pl.txt --channels channels/channels-ru.txt
```

Parametr `--channels` musi wskazywać te same pliki, co przy pobieraniu
— dzięki temu skrypt wie, co jest już śledzone i nie zgłasza tego jako
"nowe". Dodatkowo, każdy kanał, dla którego istnieje już `<channel>.jsonl`
w `--out-dir`, też jest traktowany jako śledzony (nawet jeśli akurat
wypadł z pliku z listą).

### Wynik: `data/odkryte_kanaly.csv`

| Kolumna | Opis |
|---|---|
| `channel` | znaleziona nazwa kanału (nie na liście `--channels`) |
| `mention_count` | suma wag wszystkich krawędzi (mention + forward) prowadzących do tego kanału |
| `mention_count_type` | rozbicie sumy, np. `mention:4, forward:1` |
| `mentioned_in_channels` | lista kanałów źródłowych (posortowana malejąco wg wagi), połączona `\|` |
| `n_source_channels` | z ilu różnych kanałów źródłowych pochodzi |
| `last_updated` | czas wygenerowania wiersza (UTC) |

**Uwaga:** cele nierozwiązane (`target_resolved=False` w
`channel_links.csv`, czyli `id:<channel_id>` i `name:<nazwa>` z
niezidentyfikowanych forwardów) są tu pomijane — nie da się ich dopisać
do listy kanałów, bo nie znamy prawdziwej nazwy użytkownika. Nadal są
widoczne w samym `channel_links.csv`, jeśli chcesz je sprawdzić ręcznie.

Plik służy do **ręcznego przeglądu** przed dopisaniem czegokolwiek do
`channels/*.txt` — skrypt niczego nie dodaje do list automatycznie.

---

## Kontrola jakości

Przed uznaniem pobrania za kompletne wykonaj testy 1-5 opisane w
`SPEC_POBIERANIA.md` (par. 8): obecność interpunkcji, wielolinijowość,
obecność encji, pokrycie identyfikatorów, albumy. `gaps_count` w
`_log.json` to spodziewana wartość, nie błąd — luki w numeracji
`message_id` odpowiadają usuniętym postom.
