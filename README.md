# RelayCast Python AdBot (Telethon)

Multi-account Telegram Userbot + Inline-Button BotFather Controller + Dedicated Logger Bot for running promotional campaigns across target groups and invite links.

## Setup

1. Install dependencies:

    pip install -r requirements.txt

2. Configure environment variables:

    cp .env.example .env

   Fill in `API_ID`, `API_HASH`, `BOT_TOKEN`, `OWNER_ID`, and optionally `LOGGER_BOT_TOKEN` + `LOG_CHAT_ID`.

3. Add one or more userbot accounts:

    python add_account.py

4. Start the Bot Controller, Logger & Campaign Engine:

    python main.py

5. Open your bot on Telegram and send `/start` or `/help`.
