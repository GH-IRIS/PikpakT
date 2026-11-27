# PikpakT — PikPak Subtitle Translator

Standalone, open-source subtitle detector & translator for **PikPak** accounts—works with both a **Local Web UI** and an **optional Telegram Companion Bot**.

## Features
- **Built-in PikPak Sign-In (OAuth Device Code):** Anyone signs into their own PikPak account in 1 click (no hardcoded credentials).
- **Auto-Detects Forwarded Videos (`My Telegram`):** Forward videos to the official `@PikPak_Bot` as usual; PikpakT checks new videos in your PikPak `My Telegram` folder.
- **Smart English Subtitle Check:** Inspects embedded subtitle tracks (`ffmpeg`) and sibling `.srt` files first—skips translation if target subtitles are already present.
- **Save With or Without `.srt`:** Copies the video into your chosen PikPak folder (e.g., `T1.12`) either **with** `<VideoName>.srt` uploaded right beside it or **without** `.srt`.
- **Language & Whisper Model Selector:**
  - **Spoken Language:** `Auto-Detect`, `Korean`, `Chinese`, `Hindi`, `Japanese`, `Thai`, `English`, `Spanish`, `French`
  - **Target Language:** `English` (default), `Hindi`, `Spanish`, `French`, `Korean`, `Chinese`, `Japanese`
  - **Whisper ML Models (`faster-whisper`):** `tiny`, `base`, `small`, `medium`, `large-v3-turbo`, `large-v3` (auto-uses NVIDIA CUDA GPU when available, or CPU `int8` otherwise).

---

## Quick Start (3 Minutes)

```bash
git clone https://github.com/GH-IRIS/PikpakT.git
cd PikpakT
pip install -r requirements.txt
```

### Option 1: Local Web UI (Easiest — No Telegram Bot Needed)
```bash
python app.py
```
1. Opens `http://127.0.0.1:8765` in your browser.
2. Click **Sign in to PikPak** and approve in your browser.
3. Choose your **Target Folder** (default `T1.12`), **Spoken Language**, and **Whisper ML Model**.
4. Click **Check Subs**, **Save With `.srt`**, or **Save Without `.srt`**.

---

### Option 2: Add Your Own Telegram Bot (60-Second Setup)
Anyone can create and connect **their own** Telegram bot without editing code:

1. Open [@BotFather](https://t.me/BotFather) on Telegram and send `/newbot`.
2. Give your bot a name & username—`@BotFather` will reply with your **Bot Token** (looks like `123456789:ABCdef...`).
3. **Save your token** using either method:
   - **Easiest (Web UI):** Start `python app.py`, scroll to **Telegram Companion Bot (Optional)**, paste your token, and click **Save & Start Bot**. (It validates the token, saves it locally in gitignored `.env`, and starts the bot.)
   - **Manual (`.env`):** Copy `.env.example` to `.env`, set `TELEGRAM_BOT_TOKEN=your_token_here`, and run:
     ```bash
     python telegram_bot.py
     ```
4. Open your new bot on Telegram and run:
   - `/login` — connect your own PikPak account
   - `/settings` — choose spoken language & Whisper model
   - `/watch on` — automatically prompt whenever you forward a video to `@PikPak_Bot`
   - `/check` — check the latest videos in `My Telegram`

---

### Option 3: Sharing One Running Bot With Multiple People
Multiple people can use **the same running Telegram bot**:
- Each Telegram user runs `/login` in chat with the bot.
- PikpakT isolates every user's PikPak session (`data/tg_users/<chat_id>.pikpak_token`) and preferences (`data/tg_users/<chat_id>.json`) by Telegram `chat_id`—User A can never browse or modify User B's PikPak drive.
- **Want to restrict who can use your hosted bot?** Set `ALLOWED_TELEGRAM_IDS=123456789,987654321` in `.env`. Leave it blank to let anyone use it.

---

## Privacy & Security

| What | Where It Goes / Who Can See It |
| --- | --- |
| **GitHub Repo** | Contains **zero** API keys, bot tokens, PikPak tokens, or user data. `.gitignore` blocks `.env`, `.pikpak_token`, `data/`, `tokens/`, and `*.db`. |
| **PikPak Sign-In** | Uses PikPak's official OAuth 2.0 Device Flow (browser login directly on `mypikpak.com`). Your PikPak password is never entered into PikpakT. Tokens are stored locally on the machine running the app. |
| **Audio & Whisper AI** | Whisper speech recognition runs **locally** on CPU/GPU. Audio is extracted into a temporary folder (`audio.wav`) and deleted immediately after generating `.srt`. |
| **Subtitle Text Translation** | Audio -> English uses Whisper directly **100% offline**. Translating non-English `.srt` tracks or non-English target languages sends subtitle text lines to Google Translate (`deep-translator`). |
| **Self-Hosted vs. Shared Bot** | **100% Private:** Run `app.py` or your own `@BotFather` bot on your own PC—nothing touches anyone else's server. **Shared Bot:** When someone uses *another person's* hosted bot, that bot host stores their PikPak OAuth token on the host machine's disk (`data/tg_users/`) and processes their temporary audio, so users should only share bots hosted by people they trust (or run their own in 60 seconds). |
| **Web UI Binding** | `WEB_HOST` defaults to `127.0.0.1` (only accessible from your own computer). Keep it on `127.0.0.1` unless you intentionally want LAN access. |

## License
MIT