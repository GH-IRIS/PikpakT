# PikpakT — PikPak Subtitle Translator

Standalone, open-source subtitle detector & Whisper AI translator for **PikPak** accounts.
Everything runs **locally on your own PC**—your PikPak account, your Whisper AI processing, and (optionally) your own private Telegram bot.

## Features
- **100% Local & Private:** Whisper speech recognition runs on **your own PC** (NVIDIA GPU via CUDA when available, or CPU `int8`). Nothing is uploaded to any third-party subtitle service or shared server.
- **Built-in PikPak Sign-In (OAuth Device Code):** Sign into your own PikPak account via your browser—no PikPak password is stored in the app.
- **Auto-Detects Forwarded Videos (`My Telegram`):** Forward videos to the official `@PikPak_Bot` as usual; PikpakT scans new videos in your PikPak `My Telegram` folder.
- **Smart Subtitle Check:** Checks for embedded subtitle tracks (`ffmpeg`) and sibling `.srt` files first—skips translation if English (or target-language) subtitles already exist.
- **Save With or Without `.srt`:** Copies videos into your chosen PikPak folder (e.g., `T1.12`) either **with** `<VideoName>.srt` uploaded right beside the video or **without** `.srt`.
- **Language & Whisper ML Model Selector:**
  - **Spoken Language:** `Auto-Detect`, `Korean`, `Chinese`, `Hindi`, `Japanese`, `Thai`, `English`, `Spanish`, `French`
  - **Target Language:** `English` (default), `Hindi`, `Spanish`, `French`, `Korean`, `Chinese`, `Japanese`
  - **Whisper ML Models (`faster-whisper`):** `tiny`, `base`, `small`, `medium`, `large-v3-turbo`, `large-v3`

---

## Installation (2 Minutes)

```bash
git clone https://github.com/GH-IRIS/PikpakT.git
cd PikpakT
pip install -r requirements.txt
```

---

## Option 1: Local Web UI (Easiest — No Telegram Bot Needed)

```bash
python app.py
```
*(Or double-click `run_web.bat` on Windows.)*

1. Your browser opens `http://127.0.0.1:8765` (local PC only).
2. Click **Sign in to PikPak** and approve in PikPak's login page.
3. Pick your **Target PikPak Folder** (`T1.12`), **Spoken Language**, and **Whisper ML Model**.
4. Browse `My Telegram` and click **Check Subs**, **Save With `.srt`**, or **Save Without `.srt`**.

---

## Option 2: Add Your Own Private Telegram Bot (60 Seconds)

Each user creates and runs **their own** Telegram bot locally on their own PC (no shared bot needed, zero risk of leaking your tokens to anyone else):

1. Open [@BotFather](https://t.me/BotFather) in Telegram and send `/newbot`.
2. Choose a name and username—`@BotFather` gives you a **Bot Token** (e.g., `123456789:ABCdef...`).
3. Save your token in either way:
   - **Web UI (Easiest):** Open `python app.py`, scroll to **Telegram Companion Bot (Optional)**, paste your token, and click **Save & Start Bot**. (It verifies the token, saves it only on your PC in `.env`, and starts the bot.)
   - **`.env` File (Manual):** Copy `.env.example` to `.env`, set `TELEGRAM_BOT_TOKEN=your_token_here`, and run:
     ```bash
     python telegram_bot.py
     ```
4. Open your own bot on Telegram and run `/start`:
   - Send `/login` to connect your PikPak account.
   - *(Recommended Privacy Lock)* `/start` prints **Your Telegram ID**. Paste that number into `ALLOWED_TELEGRAM_IDS=` in `.env` so **only your Telegram account** can ever message your bot or use your PC's GPU.
   - Run `/settings` to pick language & Whisper model, and `/watch on` (or `/check`) to get buttons for **Save With `.srt`** / **Save Without `.srt`** whenever you forward a video to `@PikPak_Bot`.

---

## Privacy & Security
- **Nothing personal in this repo:** `.gitignore` blocks `.env`, `.pikpak_token`, `data/`, `tokens/`, `*.db`, and `*.log` from ever being committed to Git.
- **Runs on your machine:** Whisper AI runs locally on your CPU/GPU. Audio is extracted briefly to a temporary file (`audio.wav`) and deleted immediately after generating `.srt`.
- **Audio -> English is 100% offline:** Direct English subtitle generation uses Whisper's built-in `translate` task offline. Non-English target translation or translating non-English embedded text tracks uses `deep-translator` (Google Translate) for subtitle text only.
- **Web UI stays local:** `WEB_HOST` defaults to `127.0.0.1` so other devices on the network cannot open your local dashboard.

## License
MIT