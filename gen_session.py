
"""
Ek baar local (PC / Termux) par run karo apni personal Telegram ID ka
USER_SESSION_STRING generate karne ke liye.
Is string ko .env ya hosting ke Environment Variables mein paste kar dena.
"""

from telethon.sessions import StringSession
from telethon.sync import TelegramClient


def main() -> None:
    api_id = int(input("Enter API_ID: ").strip())
    api_hash = input("Enter API_HASH: ").strip()

    with TelegramClient(StringSession(), api_id, api_hash) as client:
        session_str = client.session.save()
        print("\n=== USER_SESSION_STRING (ise safe rakho, kisi ko share mat karna) ===\n")
        print(session_str)
        print("\n=====================================================================\n")


if __name__ == "__main__":
    main()