# PikpakT — PikPak Subtitle Translator

Standalone, open-source subtitle detector & translator for **PikPak** accounts—works with both a **Local Web UI** and an **optional Telegram Companion Bot**.

## Features
- **Built-in PikPak Sign-In (OAuth Device Code):** Anyone can sign into their own PikPak account in 1 click (no hardcoded credentials).
- **Auto-Detects Forwarded Videos (`My Telegram`):** Forward videos to the official `@PikPak_Bot` as usual; PikpakT inspects new videos in your PikPak `My Telegram` folder.
- **Smart English Subtitle Check:** Inspects stream headers (`ffmpeg`) and sibling `.srt` files first—skips translation if English (or target-language) subtitles are already present.
- **Save With or Without `.srt`:** Copies the video into your chosen PikPak folder (e.g., `T1.12`) either **with** `<VideoName>.srt` uploaded right beside it or **without** `.srt`.
- **Language & Whisper Model Selector:**
  - **Source Language:** `Auto-Detect`, `Korean`, `Chinese`, `Hindi`, `Japanese`, `Thai`, `English`, `Spanish`, `French`
  - **Target Language:** `English` (default) or any supported language
  - **Whisper ML Models (`faster-whisper`):** `tiny`, `base`, `small`, `medium`, `large-v3-turbo`, `large-v3` (auto-uses NVIDIA CUDA GPU when available, or CPU `int8` otherwise).

## Quick Start

```bash
git clone https://github.com/GH-IRIS/PikpakT.git
cd PikpakT
pip install -r requirements.txt
```

### Option 1: Local Web UI (No Telegram Bot Token Needed)
```bash
python app.py
```
Opens `http://127.0.0.1:8765` in your browser. Click **Sign in to PikPak**, select your language & Whisper model, check subtitles, and click **Save With `.srt`** or **Save Without `.srt`**.

### Option 2: Telegram Companion Bot (Optional — Bring Your Own Bot or Share One)
1. Paste your `@BotFather` token either in the **Web UI** (*Telegram Companion Bot* card) or into `.env` (`TELEGRAM_BOT_TOKEN=...`, gitignored).
2. Start the bot from the Web UI (**Start / Stop Bot**) or run:
   ```bash
   python telegram_bot.py
   ```
3. In Telegram, each user sends `/login` to connect **their own** PikPak account (stored separately per Telegram user), `/watch on` to auto-detect new videos forwarded to `@PikPak_Bot`, and `/settings` to pick their language and Whisper model.

> **Sharing vs. Self-Hosting:** Anyone who clones this repo should use **their own** `TELEGRAM_BOT_TOKEN` (never commit `.env`!). If you host one running bot instance yourself, multiple Telegram users *can* share your bot because every user's PikPak session and preferences are isolated per Telegram chat ID.

## License
MIT