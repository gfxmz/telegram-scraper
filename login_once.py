"""
One-time Telegram login, producing a PORTABLE session.
=====================================================================
Use this if the activation code never arrives on a server/VPS (Telegram
often suspends code delivery for connections from data-center IP
addresses - that is their anti-spam protection, not a bug in this
script).

Unlike fetch_raw.py (which relies on the "black box" client.start()),
this script calls send_code_request() explicitly and prints EXACTLY
which delivery channel Telegram claims to have used (SMS, app, voice
call, "flash call", etc.) - so you know where to actually look instead
of guessing.

Solution to the "code does not arrive" problem: log in ONCE on an
ordinary computer/phone (where the code normally arrives), then move
the already-logged-in session to the target machine as a variable in
.env - without logging in there again.

Usage:
    python login_once.py
    python login_once.py --force-sms     # force SMS instead of the default method

What next:
    1. Copy the printed string (TG_SESSION_STRING).
    2. Paste it into .env on the target machine (server) as:
         TG_SESSION_STRING = 'pasted_string'
    3. fetch_raw.py automatically detects TG_SESSION_STRING in .env and
       uses it instead of logging in via phone/code - see the
       get_session() function in fetch_raw.py.

Security note: StringSession grants FULL access to your Telegram
account, just like a *.session file. Treat it like a password - do not
commit it to a repository, do not paste it in public places. .env is
already in this project's .gitignore.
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

# Human-readable descriptions of the code delivery types - this is the
# heart of diagnosing the "code does not arrive" problem: it says
# EXPLICITLY where Telegram sent the code, instead of the user having
# to guess (SMS? app? something else?).
_CODE_TYPE_DESCRIPTIONS = {
    SentCodeTypeApp: "TELEGRAM APP (not SMS!) - check the 'Telegram' chat "
                      "in the app on another logged-in device (phone/desktop/web).",
    SentCodeTypeSms: "SMS to the given number.",
    SentCodeTypeCall: "VOICE CALL - an automated voice will read the code.",
    SentCodeTypeFlashCall: "'FLASH CALL' - the code is the last digits of the number that "
                            "called you (the call hangs up by itself).",
    SentCodeTypeMissedCall: "MISSED CALL - the code is the last digits of the caller's number.",
    SentCodeTypeFragmentSms: "SMS via the Fragment service (numbers from Fragment.com).",
    SentCodeTypeSmsPhrase: "SMS with a verbal phrase instead of digits.",
    SentCodeTypeSmsWord: "SMS with a single word instead of digits.",
}


def describe_code_type(sent_code) -> str:
    ct = sent_code.type
    desc = _CODE_TYPE_DESCRIPTIONS.get(type(ct))
    if desc:
        return desc
    return f"unknown type ({type(ct).__name__}) - check SMS and the Telegram app."


async def main() -> None:
    parser = argparse.ArgumentParser(description="One-time login -> portable Telegram session")
    parser.add_argument("--force-sms", action="store_true",
                         help="Force the code to be sent via SMS instead of the default method "
                              "(by default Telegram chooses itself - often the app, not SMS)")
    args = parser.parse_args()

    load_dotenv()
    api_id_raw = os.getenv("API_ID")
    api_hash = os.getenv("API_HASH")
    if not api_id_raw or not api_hash:
        print("ERROR: API_ID or API_HASH missing from the .env file. Fill them in first "
              "(cp .env.example .env and enter the values from https://my.telegram.org).")
        return
    api_id = int(api_id_raw)

    phone = input("Phone number (international format, e.g. +48123456789): ").strip()

    client = TelegramClient(StringSession(), api_id, api_hash)
    await client.connect()

    try:
        sent_code = await client.send_code_request(phone, force_sms=args.force_sms)
    except errors.FloodWaitError as e:
        print(f"\nERROR: Telegram rejected the code request - FloodWait, wait {e.seconds}s "
              f"({e.seconds // 60} min) and try again. This is Telegram's anti-spam protection, "
              f"not a bug in this script.")
        await client.disconnect()
        return
    except errors.PhoneNumberInvalidError:
        print(f"\nERROR: the number '{phone}' is malformed or not registered on Telegram. "
              f"Use the full international format, e.g. +48123456789 (no spaces).")
        await client.disconnect()
        return

    print(f"\nTelegram claims to have sent the code via: {describe_code_type(sent_code)}")
    if sent_code.next_type:
        print(f"(If this code does not arrive, the next attempt will use: "
              f"{_CODE_TYPE_DESCRIPTIONS.get(type(sent_code.next_type), type(sent_code.next_type).__name__)})")
    print()

    code = input("Enter the received code: ").strip()
    try:
        await client.sign_in(phone, code=code, phone_code_hash=sent_code.phone_code_hash)
    except errors.SessionPasswordNeededError:
        password = getpass.getpass("You have 2FA enabled - enter your password: ")
        await client.sign_in(password=password)
    except errors.PhoneCodeInvalidError:
        print("\nERROR: the entered code is wrong (or it expired - codes are valid only for a few minutes).")
        await client.disconnect()
        return
    except errors.PhoneCodeExpiredError:
        print("\nERROR: the code expired. Run the script again and enter the code faster.")
        await client.disconnect()
        return

    session_string = client.session.save()
    await client.disconnect()

    print("\n" + "=" * 70)
    print("LOGGED IN. Copy the string below into .env on the target machine:")
    print("=" * 70)
    print(f"\nTG_SESSION_STRING = '{session_string}'\n")
    print("=" * 70)
    print("Treat it like a password - it grants full access to your Telegram account.")


if __name__ == "__main__":
    asyncio.run(main())
