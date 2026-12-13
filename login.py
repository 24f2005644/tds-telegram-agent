"""One-time Telegram login. Run this on your own computer:

    py -3.12 -m pip install telethon
    py -3.12 login.py

Enter your api_id and api_hash (from https://my.telegram.org -> API development tools), then your phone
number and the code Telegram sends you (and your 2FA password if you have one).
It prints a session string: paste it into the GitHub secret TG_SESSION. Treat it like a password.
"""
from telethon.sync import TelegramClient
from telethon.sessions import StringSession

api_id = int(input("api_id: ").strip())
api_hash = input("api_hash: ").strip()
with TelegramClient(StringSession(), api_id, api_hash) as client:
    me = client.get_me()
    print(f"\nLogged in as {me.first_name}. Your session string (copy everything on the next line):\n")
    print(client.session.save())
    print("\nAdd it as the GitHub secret TG_SESSION. Do not share it.")
