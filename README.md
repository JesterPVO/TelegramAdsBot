# RelayCast Python AdBot (Telethon)

Multi-account Telegram Userbot + BotFather Control Bot for running promotional campaigns across your target `myids`.

## Setup

1. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```

2. Configure environment variables:
   ```bash
   cp .env.example .env
   ```
   Fill in `API_ID`, `API_HASH` (from https://my.telegram.org/apps), `BOT_TOKEN` (from `@BotFather`), and `OWNER_ID` (your Telegram numeric user ID).

3. Add one or more userbot accounts:
   ```bash
   python add_account.py
   ```
   Repeat this step for every Telegram promo account you want in your rotation pool.

4. Start the Bot Controller & Campaign Engine:
   ```bash
   python main.py
   ```

5. Control everything from your Telegram bot:
   - `/syncids` — Import joined groups & channels from your userbot into `myids`
   - `/addid -1001234567890 Promo Group` — Add any target ID manually
   - `/newcampaign Launch Promo | 60 | {Hey|Hello} check out our offer!` — Create a recurring campaign
   - `/run 1` — Start campaign #1 using your rotating userbot accounts
   - `/broadcast {Hi|Hey} quick update!` — Send an immediate multi-account promo blast
