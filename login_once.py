"""
Jednorazowe logowanie do Telegrama, generujace PRZENOSNA sesje.
=====================================================================
Uzyj tego, jesli na serwerze/VPS kod aktywacyjny nie dochodzi (Telegram
czesto wstrzymuje wysylke kodu dla polaczen z adresow IP centrow
danych - to ochrona antyspamowa po ich stronie, nie blad w tym skrypcie).

W przeciwienstwie do fetch_raw.py (ktore korzysta z "czarnej skrzynki"
client.start()), ten skrypt woła send_code_request() jawnie i wypisuje
DOKLADNIE, jakim kanalem Telegram deklaruje wyslanie kodu (SMS,
aplikacja, polaczenie glosowe, "flash call" itd.) - zeby wiedziec, gdzie
faktycznie szukac, zamiast zgadywac.

Rozwiazanie problemu "nie dochodzi kod": zaloguj sie RAZ na zwyklym
komputerze/telefonie (gdzie kod normalnie dochodzi), a nastepnie
przenies juz zalogowana sesje na docelowa maszyne jako zmienna w .env -
bez ponownego logowania sie tam.

Uzycie:
    python login_once.py
    python login_once.py --force-sms     # wymus SMS zamiast domyslnej metody

Co dalej:
    1. Skopiuj wypisany lancuch (TG_SESSION_STRING).
    2. Wklej go do .env na docelowej maszynie (serwerze) jako:
         TG_SESSION_STRING = 'wklejony_lancuch'
    3. fetch_raw.py automatycznie wykryje TG_SESSION_STRING w .env i
       uzyje jej zamiast logowania sie przez telefon/kod - patrz
       funkcja get_session() w fetch_raw.py.

Uwaga bezpieczenstwa: StringSession daje PELNY dostep do Twojego konta
Telegram, tak samo jak plik *.session. Traktuj go jak haslo - nie
wrzucaj do repozytorium, nie wklejaj w publiczne miejsca. .env jest
juz w .gitignore tego projektu.
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import os

from dotenv import load_dotenv
from telethon import TelegramClient, errors
from telethon.sessions import StringSession
from telethon.tl.types.auth import (
    SentCodeTypeApp, SentCodeTypeCall, SentCodeTypeFlashCall,
    SentCodeTypeFragmentSms, SentCodeTypeMissedCall, SentCodeTypeSms,
    SentCodeTypeSmsPhrase, SentCodeTypeSmsWord,
)

# Czytelne opisy typu dostarczenia kodu - to sedno diagnozy problemu
# "nie dochodzi kod": mowi WPROST, gdzie Telegram go wyslal, zamiast
# uzytkownik zgadywal (SMS? aplikacja? cos innego?).
_CODE_TYPE_DESCRIPTIONS = {
    SentCodeTypeApp: "APLIKACJA TELEGRAM (nie SMS!) — sprawdz czat 'Telegram' "
                      "w aplikacji na innym zalogowanym urzadzeniu (telefon/desktop/web).",
    SentCodeTypeSms: "SMS na podany numer.",
    SentCodeTypeCall: "POLACZENIE GLOSOWE — automat przeczyta kod.",
    SentCodeTypeFlashCall: "'FLASH CALL' — kod to ostatnie cyfry numeru, ktory Cie zadzwoni "
                            "(polaczenie samo sie rozlaczy).",
    SentCodeTypeMissedCall: "NIEODEBRANE POLACZENIE — kod to ostatnie cyfry numeru dzwoniacego.",
    SentCodeTypeFragmentSms: "SMS przez usluge Fragment (numery z Fragment.com).",
    SentCodeTypeSmsPhrase: "SMS z fraza slowna zamiast cyfr.",
    SentCodeTypeSmsWord: "SMS z pojedynczym slowem zamiast cyfr.",
}


def describe_code_type(sent_code) -> str:
    ct = sent_code.type
    desc = _CODE_TYPE_DESCRIPTIONS.get(type(ct))
    if desc:
        return desc
    return f"nieznany typ ({type(ct).__name__}) — sprawdz SMS i aplikacje Telegram."


async def main() -> None:
    parser = argparse.ArgumentParser(description="Jednorazowe logowanie -> przenosna sesja Telegrama")
    parser.add_argument("--force-sms", action="store_true",
                         help="Wymus wyslanie kodu SMS-em zamiast domyslnej metody "
                              "(domyslnie Telegram sam wybiera - czesto aplikacja, nie SMS)")
    args = parser.parse_args()

    load_dotenv()
    api_id_raw = os.getenv("API_ID")
    api_hash = os.getenv("API_HASH")
    if not api_id_raw or not api_hash:
        print("BLAD: brak API_ID lub API_HASH w pliku .env. Uzupelnij je najpierw "
              "(cp .env.example .env i wpisz dane z https://my.telegram.org).")
        return
    api_id = int(api_id_raw)

    phone = input("Numer telefonu (format miedzynarodowy, np. +48123456789): ").strip()

    client = TelegramClient(StringSession(), api_id, api_hash)
    await client.connect()

    try:
        sent_code = await client.send_code_request(phone, force_sms=args.force_sms)
    except errors.FloodWaitError as e:
        print(f"\nBLAD: Telegram odrzucil zadanie kodu — FloodWait, odczekaj {e.seconds}s "
              f"({e.seconds // 60} min) i sprobuj ponownie. To ochrona antyspamowa Telegrama, "
              f"nie blad w tym skrypcie.")
        await client.disconnect()
        return
    except errors.PhoneNumberInvalidError:
        print(f"\nBLAD: numer '{phone}' jest w zlym formacie albo niezarejestrowany w Telegramie. "
              f"Uzyj pelnego formatu miedzynarodowego, np. +48123456789 (bez spacji).")
        await client.disconnect()
        return

    print(f"\nTelegram deklaruje wyslanie kodu przez: {describe_code_type(sent_code)}")
    if sent_code.next_type:
        print(f"(Jesli ten kod nie dojdzie, kolejna proba uzyje: "
              f"{_CODE_TYPE_DESCRIPTIONS.get(type(sent_code.next_type), type(sent_code.next_type).__name__)})")
    print()

    code = input("Wpisz otrzymany kod: ").strip()
    try:
        await client.sign_in(phone, code=code, phone_code_hash=sent_code.phone_code_hash)
    except errors.SessionPasswordNeededError:
        password = getpass.getpass("Masz wlaczone 2FA — podaj haslo: ")
        await client.sign_in(password=password)
    except errors.PhoneCodeInvalidError:
        print("\nBLAD: podany kod jest bledny (albo wygasl — kody dzialaja tylko kilka minut).")
        await client.disconnect()
        return
    except errors.PhoneCodeExpiredError:
        print("\nBLAD: kod wygasl. Uruchom skrypt ponownie i wpisz kod szybciej.")
        await client.disconnect()
        return

    session_string = client.session.save()
    await client.disconnect()

    print("\n" + "=" * 70)
    print("ZALOGOWANO. Skopiuj ponizszy lancuch do .env na docelowej maszynie:")
    print("=" * 70)
    print(f"\nTG_SESSION_STRING = '{session_string}'\n")
    print("=" * 70)
    print("Traktuj go jak haslo - daje pelny dostep do Twojego konta Telegram.")


if __name__ == "__main__":
    asyncio.run(main())

