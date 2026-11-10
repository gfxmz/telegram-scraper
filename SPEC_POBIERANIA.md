# Specyfikacja pobierania danych z kanału Telegram

**Wersja:** 1.0 · **Projekt:** analiza dyskursu kanału rosyjskojęzycznego
**Cel dokumentu:** definicja schematu danych zapewniającego wykonalność wszystkich analiz z protokołu badawczego

---

## 1. Zasada nadrzędna

**Pobieranie nie przetwarza.** Zadaniem tego etapu jest wierne utrwalenie tego, co zwraca API, w postaci możliwie surowej. Każde czyszczenie, normalizacja, usuwanie stopek i wycinanie znaków odbywa się później, w skryptach analitycznych, na kopii — i jest logowane.

Poprzedni zbiór został utracony analitycznie właśnie dlatego, że pobieranie „posprzątało" tekst, usuwając interpunkcję. Ta decyzja była nieodwracalna i niewidoczna aż do audytu. Zasada brzmi: **jeżeli nie jesteś pewien, czy pole się przyda — zapisz je.** Kolumna niewykorzystana kosztuje bajty. Kolumna brakująca kosztuje ponowne pobranie.

## 2. Format plików

| Plik | Format | Rola |
|---|---|---|
| `messages.jsonl` | JSON Lines, UTF-8 | **Zbiór podstawowy.** Jeden obiekt na linię, pola zagnieżdżone zachowane |
| `messages.csv` | CSV, UTF-8 z BOM, RFC 4180 | Plik pochodny, generowany ze zbioru podstawowego, do szybkiego przeglądu i pracy w R |
| `channel_meta.json` | JSON | Metadane kanału w momencie pobrania |
| `fetch_log.json` | JSON | Parametry sesji pobierania |

Uzasadnienie JSONL: pola `entities`, `reactions` i `media` są strukturami zagnieżdżonymi. W CSV trzeba je serializować do łańcucha, co jest stratne i podatne na błędy parsowania. JSONL zachowuje strukturę, jest strumieniowalny i czytelny linia po linii.

Przy generowaniu CSV: kodowanie UTF-8, separator przecinek, cytowanie `QUOTE_ALL`, znak ucieczki podwójny cudzysłów, znaki nowej linii **zachowane wewnątrz pól** (nie zastępowane spacją — układ akapitów jest cechą stylistyczną).

---

## 3. Schemat kolumn

### 3.1. Identyfikacja i czas

| Kolumna | Typ | Źródło (Telethon) | Po co |
|---|---|---|---|
| `message_id` | int | `msg.id` | Klucz główny, wykrywanie luk po usuniętych postach |
| `channel_username` | str | stała | Identyfikacja przy łączeniu korpusów |
| `channel_id` | int | `msg.peer_id.channel_id` | Jednoznaczna identyfikacja, odporna na zmianę nazwy |
| `date_utc` | str ISO 8601 | `msg.date` | Oś czasu; **zapisuj z offsetem**, konwersję na czas moskiewski rób w analizie |
| `edit_date_utc` | str \| null | `msg.edit_date` | **Ważne:** post edytowany po publikacji to ślad korekty redakcyjnej lub reakcji na krytykę |
| `fetch_ts_utc` | str ISO 8601 | czas pobrania | **Krytyczne** — wyświetlenia to migawka; bez tego nie policzysz wieku posta w momencie pomiaru |

Kolumna `fetch_ts_utc` jest tą, o której zapomina się najczęściej i której brak psuje cały model zasięgu z części 1.5 protokołu. Wyświetlenia narastają w czasie, więc wartość ma sens wyłącznie w parze z momentem odczytu.

### 3.2. Treść — najważniejsza część

| Kolumna | Typ | Źródło | Po co |
|---|---|---|---|
| `text_raw` | str | `msg.message` | **Surowy tekst z pełną interpunkcją.** Nie stosuj `.text`, nie przycinaj, nie normalizuj, nie usuwaj emoji |
| `entities_json` | str (JSON) | `msg.entities` | Pogrubienia, kursywy, linki, cytaty blokowe, spoilery, wzmianki |
| `caption_flag` | bool | czy tekst jest podpisem medium | Podpis rządzi się inną konwencją stylistyczną niż post tekstowy |

**`text_raw` jest jedynym polem, którego uszkodzenie jest nieodwracalne.** Zapisz je dokładnie tak, jak zwraca API — z cudzysłowami, pauzami, emoji, znakami nowej linii i podwójnymi spacjami. Wszystko, co uznasz za szum, usuniesz później na kopii.

**`entities_json`** to pole, którego poprzedni zbiór w ogóle nie miał, a które otwiera trzy nowe analizy. Po pierwsze, encja `MessageEntityBlockquote` oznacza cytat blokowy — czyli częściowo odzyskujesz oznaczenie mowy przytaczanej, nawet jeśli redakcja nie używa cudzysłowów. Po drugie, `MessageEntityTextUrl` i `MessageEntityUrl` dają **sieć odesłań kanału**, z której rekonstruujesz jego otoczenie informacyjne. Po trzecie, rozkład pogrubień i kursyw jest cechą stylometryczną odporną na temat — częściowa rekompensata za ryzyko utraty interpunkcji.

Format serializacji encji: lista obiektów `{"type": "...", "offset": int, "length": int, "url": "..." }`. Offsety są liczone w UTF-16, co ma znaczenie przy tekstach z emoji — zapisz je bez przeliczania i pamiętaj o tym przy późniejszym mapowaniu na tekst pythonowy.

### 3.3. Struktura i pochodzenie

| Kolumna | Typ | Źródło | Po co |
|---|---|---|---|
| `grouped_id` | int \| null | `msg.grouped_id` | **Albumy.** Kilka wiadomości tworzy jeden post; tekst niesie tylko jedna z nich |
| `reply_to_msg_id` | int \| null | `msg.reply_to.reply_to_msg_id` | Wątki wewnętrzne, nawiązania do wcześniejszych postów |
| `fwd_from_id` | int \| null | `msg.fwd_from.from_id` | Kanał źródłowy reposta |
| `fwd_from_name` | str \| null | `msg.fwd_from.from_name` | Nazwa źródła, gdy ID niedostępne |
| `fwd_original_date_utc` | str \| null | `msg.fwd_from.date` | **Opóźnienie retransmisji** — ile czasu minęło od oryginału |
| `fwd_channel_post_id` | int \| null | `msg.fwd_from.channel_post` | Identyfikacja konkretnego posta źródłowego |
| `post_author` | str \| null | `msg.post_author` | Podpis autora, jeśli kanał go używa — **bezcenne dla stylometrii** |
| `via_bot_id` | int \| null | `msg.via_bot_id` | Publikacja przez bota, ślad automatyzacji |

Pole `grouped_id` jest pułapką, o której łatwo zapomnieć. Album ze zdjęciami to formalnie kilka wiadomości o kolejnych identyfikatorach, z których tylko jedna ma tekst. Bez tego pola policzysz kilka „pustych postów" tam, gdzie był jeden post z galerią — co zaburza liczebność korpusu, rozkład długości i rytm publikacji.

Pole `post_author` warto sprawdzić od razu w pilotażu. Jeżeli kanał podpisuje posty, dostajesz **zewnętrzną etykietę autorstwa**, wobec której możesz zwalidować stylometrię — a to zamienia analizę eksploracyjną w analizę z prawdą podstawową. Rzadka i bardzo cenna sytuacja.

### 3.4. Wskaźniki odbioru

| Kolumna | Typ | Źródło | Po co |
|---|---|---|---|
| `views` | int \| null | `msg.views` | Zasięg (po korekcie na wiek) |
| `forwards` | int \| null | `msg.forwards` | Amplifikacja |
| `reactions_json` | str (JSON) | `msg.reactions.results` | **Zachowaj strukturę**, nie sklejaj w łańcuch |
| `reactions_total` | int | suma | Wygoda |
| `replies_count` | int \| null | `msg.replies.replies` | Liczba komentarzy w grupie dyskusyjnej |
| `replies_channel_id` | int \| null | `msg.replies.channel_id` | Identyfikator grupy dyskusyjnej |

Format `reactions_json`: `[{"emoticon": "👍", "count": 9}, {"custom_emoji_id": 123456, "count": 3}]`. Rozróżnienie na emoji standardowe i niestandardowe ma znaczenie — reakcje niestandardowe są dostępne wyłącznie dla subskrybentów Premium, więc ich udział to **przybliżony wskaźnik składu ekonomicznego publiczności**.

`replies_count` to nowa zmienna, której nie było w poprzednim zbiorze. Komentarze mierzą coś jeszcze innego niż reakcje i przekazania: gotowość do wypowiedzi. Post o wysokiej liczbie komentarzy i niskiej walencji reakcji to post kontrowersyjny — kategoria, której trzema wcześniejszymi wskaźnikami nie wychwycisz.

Jeżeli kanał ma podpiętą grupę dyskusyjną, **rozważ pobranie samych komentarzy jako drugiego korpusu**. To otwiera analizę recepcji na poziomie tekstu, nie tylko zliczeń. Uwaga etyczna: komentarze pochodzą od osób prywatnych, więc obowiązuje inny reżim — anonimizacja i brak cytowania dosłownego.

### 3.5. Media

| Kolumna | Typ | Źródło | Po co |
|---|---|---|---|
| `media_type` | str \| null | typ obiektu `msg.media` | `photo`, `video`, `document`, `webpage`, `poll`, `null` |
| `media_count` | int | liczba w albumie | Format posta |
| `webpage_url` | str \| null | `msg.media.webpage.url` | Odesłania zewnętrzne |
| `webpage_site` | str \| null | `msg.media.webpage.site_name` | **Repertuar cytowanych źródeł** |
| `webpage_title` | str \| null | `msg.media.webpage.title` | Kontekst odesłania |
| `has_video` | bool | pochodne | Format wpływa na zasięg — konieczna kontrola w modelach |

Kolumna `webpage_site` daje **listę mediów, na które kanał się powołuje**, wraz z częstościami. To ilościowa mapa jego zaplecza informacyjnego — samodzielny wynik, prosty do uzyskania.

### 3.6. Techniczne i moderacyjne

| Kolumna | Typ | Źródło | Po co |
|---|---|---|---|
| `pinned` | bool | `msg.pinned` | Przypięcie to sygnał priorytetu redakcyjnego |
| `noforwards` | bool | `msg.noforwards` | Blokada przekazywania — świadome ograniczenie zasięgu |
| `restriction_reason` | str \| null | `msg.restriction_reason` | Ograniczenia platformowe, ślad moderacji |
| `ttl_period` | int \| null | `msg.ttl_period` | Post z czasem wygaśnięcia |
| `silent` | bool | `msg.silent` | Publikacja bez powiadomienia |

Te pola bywają puste w większości korpusu, ale ich niepuste wystąpienia są zwykle interesujące. `restriction_reason` i `noforwards` to bezpośrednie ślady konfliktu z platformą albo świadomej strategii ograniczania widoczności.

---

## 4. Nagłówek CSV — gotowy do wklejenia

```
message_id,channel_username,channel_id,date_utc,edit_date_utc,fetch_ts_utc,text_raw,entities_json,caption_flag,grouped_id,reply_to_msg_id,fwd_from_id,fwd_from_name,fwd_original_date_utc,fwd_channel_post_id,post_author,via_bot_id,views,forwards,reactions_json,reactions_total,replies_count,replies_channel_id,media_type,media_count,webpage_url,webpage_site,webpage_title,has_video,pinned,noforwards,restriction_reason,ttl_period,silent
```

Trzydzieści cztery kolumny. Poprzedni zbiór miał osiem.

---

## 5. Metadane kanału — plik osobny

`channel_meta.json`, zapisywany raz na sesję pobierania:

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

`participants_count` jest istotny: baza subskrybentów zmienia się w czasie, więc surowe wyświetlenia nie są porównywalne między okresami nawet po korekcie na wiek posta. Jeżeli masz dostęp do archiwalnych liczb subskrybentów — na przykład z TGStat albo z własnych wcześniejszych pobrań — zbuduj z nich osobny szereg i użyj jako zmiennej kontrolnej w modelach zasięgu.

`linked_chat_id` mówi, czy istnieje grupa dyskusyjna z komentarzami.

---

## 6. Log sesji pobierania

`fetch_log.json` — wymagany element pakietu replikacyjnego:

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

## 7. Skrypt pobierania

Poniższy kod jest szkieletem do uzupełnienia o dane uwierzytelniające. Kluczowe fragmenty są opatrzone komentarzem wyjaśniającym, dlaczego są zapisane właśnie tak.

```python
import json, asyncio, csv
from datetime import datetime, timezone
from telethon import TelegramClient
from telethon.tl.types import (
    MessageMediaPhoto, MessageMediaDocument, MessageMediaWebPage, MessageMediaPoll,
    DocumentAttributeVideo,
)

API_ID   = 0                 # z my.telegram.org
API_HASH = ""
CHANNEL  = "nazwa_kanalu"
OUT_JSONL = "data/raw/messages.jsonl"

def iso(dt):
    return dt.astimezone(timezone.utc).isoformat() if dt else None

def ser_entities(ents):
    """Zachowaj offsety w UTF-16 tak, jak zwraca API. Nie przeliczaj."""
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
        # KLUCZOWE: msg.message to surowy tekst z pelna interpunkcja.
        # Nie uzywaj msg.text (dokleja skladnie markdown), nie stosuj strip(),
        # nie usuwaj znakow nowej linii ani podwojnych spacji.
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
    async with TelegramClient("sesja", API_ID, API_HASH) as client:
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
        print("Pobrano:", n)

asyncio.run(main())
```

Generowanie CSV ze zbioru podstawowego:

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

Uwaga: `iter_messages(..., reverse=True)` pobiera od najstarszych. Przy dużym kanale Telegram zastosuje ograniczenia przepustowości — Telethon obsługuje je automatycznie, ale zapisuj liczbę takich zdarzeń do logu i licz się z czasem rzędu godzin dla 90 tysięcy wiadomości.

---

## 8. Kontrola jakości bezpośrednio po pobraniu

Uruchom natychmiast, zanim uznasz pobieranie za zakończone. Cztery testy zajmują minutę i wychwytują wszystkie problemy, które pojawiły się poprzednio.

```python
import json, collections
rows = [json.loads(l) for l in open("data/raw/messages.jsonl", encoding="utf-8")]
txt = "\n".join(r["text_raw"] for r in rows[:5000])

# TEST 1 — interpunkcja obecna. Poprzednio: same zera.
print({c: txt.count(c) for c in ['"','«','»','—','–',':',';','(',')','!','?','…']})

# TEST 2 — znaki nowej linii zachowane
print("wieloliniowe:", sum("\n" in r["text_raw"] for r in rows))

# TEST 3 — encje formatowania obecne
print("z encjami:", sum(bool(r["entities_json"]) for r in rows))

# TEST 4 — pokrycie identyfikatorow
ids = [r["message_id"] for r in rows]
print("pokrycie:", round(len(ids)/(max(ids)-min(ids)+1), 4))

# TEST 5 — albumy
g = [r["grouped_id"] for r in rows if r["grouped_id"]]
print("wiadomosci w albumach:", len(g), "| unikalnych albumow:", len(set(g)))
```

Warunki przejścia:

| Test | Warunek | Jeśli niespełniony |
|---|---|---|
| 1 | Cudzysłowy i dwukropki obecne, liczby rzędu setek | **Pobieranie nadal czyści tekst — zatrzymaj się i znajdź przyczynę** |
| 2 | Część wiadomości wieloliniowa | Znaki nowej linii są usuwane |
| 3 | Znaczący udział wiadomości z encjami | Encje nie są zapisywane |
| 4 | Pokrycie zapisane jako liczba | Sam wynik jest daną, nie błędem — luki to posty usunięte |
| 5 | Wynik zapisany | Jeśli albumy występują, uwzględnij je w liczeniu postów |

Test pierwszy jest tym, którego brak kosztował poprzedni zbiór. Zrób go, zanim wyłączysz komputer.

---

## 9. Drugie pobranie wyświetleń

Rozwiązanie warte rozważenia, jeśli masz czas. Powtórz pobranie samych metadanych (bez treści) po dwóch–czterech tygodniach i zapisz jako `views_snapshot_2.csv` z kolumnami `message_id`, `views`, `forwards`, `reactions_total`, `fetch_ts_utc`.

Dwie migawki pozwalają oszacować **tempo akumulacji wyświetleń** dla każdego posta osobno, zamiast zakładać wspólną krzywą. To znacząco poprawia model korekty na wiek z części 1.5 protokołu i zamienia problem metodologiczny w zmienną analityczną: post, który zbiera wyświetlenia szybko, a potem się zatrzymuje, zachowuje się inaczej niż post o powolnym, długim narastaniu. Ta różnica sama w sobie jest wynikiem.

---

## 10. Lista kontrolna

- [ ] `text_raw` pobrany z `msg.message`, bez żadnego przetwarzania
- [ ] `entities_json` zapisany
- [ ] `fetch_ts_utc` w każdym wierszu
- [ ] `grouped_id` zapisany
- [ ] `reactions_json` w postaci strukturalnej, nie sklejonego łańcucha
- [ ] `replies_count` zapisany
- [ ] `post_author` sprawdzony — jeśli niepusty, masz prawdę podstawową dla stylometrii
- [ ] `channel_meta.json` z liczbą subskrybentów
- [ ] `fetch_log.json` z wersjami bibliotek
- [ ] Testy 1–5 wykonane i wyniki zapisane
- [ ] Kopia zapasowa `messages.jsonl` poza katalogiem roboczym
- [ ] `data/raw/` ustawione tylko do odczytu

Ostatni punkt wykonaj poleceniem `chmod -R a-w data/raw/`. Chroni przed przypadkowym nadpisaniem zbioru surowego przez skrypt czyszczący — a to jest błąd, który zdarza się każdemu raz.
