"""Optional Telegram Companion Bot for PikPak Subtitle Translator (`pikpak-srt`).

Workflow:
  1. User runs `/login` to sign into their own PikPak account (OAuth Device Code).
  2. User forwards videos to the official @PikPak_Bot (which saves them to `My Telegram`).
  3. `/watch on` (or `/check`) auto-detects new videos in `My Telegram`, checks if target
     subtitles already exist, and lets the user choose:
       - Save With .srt / Save Without .srt
       - Spoken Language (Auto, Korean, Chinese, Hindi, Japanese, etc.)
       - Whisper Model (tiny, base, small, medium, large-v3-turbo, large-v3)
"""

from __future__ import annotations

import html
import json
import os
import re
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from app import load_env_file
from pikpak_api import (
    PikPakClient,
    pikpak_web_url,
    poll_device_token,
    request_device_code,
)
from subtitles import (
    SUPPORTED_SOURCE_LANGUAGES,
    SUPPORTED_TARGET_LANGUAGES,
    WHISPER_MODELS,
    build_srt_filename,
    folder_has_matching_srt,
    generate_srt_for_source,
    probe_subtitle_tracks,
    validate_model_name,
)

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data" / "tg_users"


class UserStore:
    """Per-Telegram-user PikPak token and subtitle preferences store."""

    def __init__(self, root: Path = DATA_DIR) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def _prefs_path(self, chat_id: int | str) -> Path:
        return self.root / f"{chat_id}.json"

    def token_path(self, chat_id: int | str) -> Path:
        return self.root / f"{chat_id}.pikpak_token"

    def get_prefs(self, chat_id: int | str) -> dict[str, Any]:
        default = {
            "model": validate_model_name(os.environ.get("DEFAULT_WHISPER_MODEL", "small")),
            "source_lang": "auto",
            "target_lang": "en",
            "target_folder": os.environ.get("PIKPAK_TARGET_FOLDER", "T1.12"),
            "watch": False,
            "seen_ids": [],
        }
        p = self._prefs_path(chat_id)
        if p.exists():
            try:
                loaded = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    default.update(loaded)
            except Exception:
                pass
        return default

    def save_prefs(self, chat_id: int | str, prefs: dict[str, Any]) -> None:
        self._prefs_path(chat_id).write_text(json.dumps(prefs, indent=2), encoding="utf-8")

    def list_watching_chats(self) -> list[str]:
        out: list[str] = []
        for p in self.root.glob("*.json"):
            cid = p.stem
            if self.get_prefs(cid).get("watch"):
                out.append(cid)
        return out


def _scrub_token(text: str) -> str:
    return re.sub(r"bot\d+:[A-Za-z0-9_-]+", "bot<REDACTED>", text)


def parse_allowed_ids(raw: str | None = None) -> set[str]:
    val = (raw if raw is not None else os.environ.get("ALLOWED_TELEGRAM_IDS", "")).strip()
    if not val:
        return set()
    return {part.strip() for part in val.split(",") if part.strip()}


class BotAPI:
    def __init__(self, token: str) -> None:
        self.base_url = f"https://api.telegram.org/bot{token}"
        self.file_base_url = f"https://api.telegram.org/file/bot{token}"

    def download_file(self, file_id: str) -> bytes:
        meta = self.call("getFile", {"file_id": file_id}, timeout=20)
        if not meta.get("ok") or not (meta.get("result") or {}).get("file_path"):
            raise RuntimeError(meta.get("description") or "Could not get Telegram file path.")
        fpath = meta["result"]["file_path"]
        with urllib.request.urlopen(f"{self.file_base_url}/{fpath}", timeout=60) as resp:
            return resp.read()

    def call(self, method: str, payload: dict[str, Any] | None = None, timeout: int = 25) -> dict[str, Any]:
        req = urllib.request.Request(
            f"{self.base_url}/{method}",
            data=json.dumps(payload or {}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            safe_err = _scrub_token(str(exc))
            print(f"[Telegram] {method} error: {safe_err}")
            return {"ok": False, "description": safe_err}

    def send_message(self, chat_id: int | str, text: str, reply_markup: dict[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return self.call("sendMessage", payload)

    def edit_message(self, chat_id: int | str, message_id: int, text: str, reply_markup: dict[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return self.call("editMessageText", payload)

    def send_document(
        self,
        chat_id: int | str,
        filename: str,
        content: bytes,
        caption: str = "",
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        boundary = f"----PikPakSrt{uuid.uuid4().hex}"
        parts: list[bytes] = []
        for k, v in [("chat_id", str(chat_id)), ("caption", caption), ("parse_mode", "HTML")]:
            if v:
                parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8"))
        if reply_markup:
            parts.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="reply_markup"\r\n\r\n{json.dumps(reply_markup)}\r\n'.encode("utf-8")
            )
        safe_fn = filename.replace('"', "")
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{safe_fn}"\r\n'
            f"Content-Type: application/x-subrip\r\n\r\n".encode("utf-8")
            + content
            + f"\r\n--{boundary}--\r\n".encode("utf-8")
        )
        req = urllib.request.Request(
            f"{self.base_url}/sendDocument",
            data=b"".join(parts),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            safe_err = _scrub_token(str(exc))
            print(f"[Telegram] sendDocument error: {safe_err}")
            return {"ok": False, "description": safe_err}


def build_main_reply_keyboard() -> dict[str, Any]:
    """Persistent button menu near Telegram's typing bar."""
    return {
        "keyboard": [
            [{"text": "📥 My Telegram"}, {"text": "⚙️ Settings"}],
            [{"text": "👁️ Auto-Watch"}, {"text": "📁 Target Folder"}],
            [{"text": "🔑 Sign In"}, {"text": "❓ Menu & Help"}],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def build_login_markup(verify_url: str) -> dict[str, Any]:
    """Inline URL button for PikPak login (no ugly plain text links)."""
    return {
        "inline_keyboard": [
            [{"text": "🔑 Open PikPak Login Page", "url": verify_url}],
            [{"text": "🔄 Generate New Login Link", "callback_data": "login_start"}],
        ]
    }


def build_home_inline_markup() -> dict[str, Any]:
    """Inline buttons similar to the official PikPak bot."""
    return {
        "inline_keyboard": [
            [
                {"text": "🔑 Sign In to PikPak", "callback_data": "login_start"},
                {"text": "📥 My Telegram", "callback_data": "check_now"},
            ],
            [
                {"text": "⚙️ Language & Model", "callback_data": "open_settings"},
                {"text": "👁️ Toggle Auto-Watch", "callback_data": "toggle_watch_msg"},
            ],
        ]
    }


def build_video_prompt_markup(file_id: str, prefs: dict[str, Any]) -> dict[str, Any]:
    lang_label = SUPPORTED_SOURCE_LANGUAGES.get(prefs["source_lang"], prefs["source_lang"])
    return {
        "inline_keyboard": [
            [
                {"text": "📝 Save With .srt", "callback_data": f"go:1:{file_id}"},
                {"text": "💾 Save Without .srt", "callback_data": f"go:0:{file_id}"},
            ],
            [
                {"text": f"🌐 Lang: {lang_label[:14]}", "callback_data": f"menu_lang:{file_id}"},
                {"text": f"🧠 Model: {prefs['model']}", "callback_data": f"menu_mod:{file_id}"},
            ],
        ]
    }


def build_settings_markup(prefs: dict[str, Any], file_id: str = "") -> tuple[str, dict[str, Any]]:
    src = SUPPORTED_SOURCE_LANGUAGES.get(prefs["source_lang"], prefs["source_lang"])
    tgt = SUPPORTED_TARGET_LANGUAGES.get(prefs["target_lang"], prefs["target_lang"])
    text = (
        f"⚙️ <b>Subtitle &amp; Save Settings</b>\n\n"
        f"📁 <b>Target Folder:</b> <code>{html.escape(prefs['target_folder'])}</code> (change via /folder &lt;name&gt;)\n"
        f"🌐 <b>Spoken Language:</b> {html.escape(src)}\n"
        f"🎯 <b>Output Subtitles:</b> {html.escape(tgt)}\n"
        f"🧠 <b>Whisper Model:</b> <code>{html.escape(prefs['model'])}</code>\n"
        f"👁️ <b>Auto-Watch My Telegram:</b> {'ON' if prefs.get('watch') else 'OFF'}"
    )
    markup = {
        "inline_keyboard": [
            [
                {"text": "🌐 Change Language", "callback_data": f"menu_lang:{file_id}"},
                {"text": "🧠 Change Whisper Model", "callback_data": f"menu_mod:{file_id}"},
            ],
            [
                {"text": "🎯 Target: English" if prefs["target_lang"] != "en" else "🎯 Target: Hindi", "callback_data": f"set_tgt:{'hi' if prefs['target_lang']=='en' else 'en'}:{file_id}"},
                {"text": "👁️ Toggle Watch", "callback_data": "toggle_watch"},
            ],
        ]
    }
    return text, markup


def main() -> None:
    load_env_file(BASE_DIR / ".env")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("TELEGRAM_BOT_TOKEN is required in .env to run telegram_bot.py")

    api = BotAPI(token)
    store = UserStore()
    allowed_ids = parse_allowed_ids()

    menu_registered = False

    def _register_bot_menu() -> None:
        nonlocal menu_registered
        if menu_registered:
            return
        r1 = api.call(
            "setMyCommands",
            {
                "commands": [
                    {"command": "start", "description": "Show menu & quick action buttons"},
                    {"command": "login", "description": "Sign in to your PikPak account"},
                    {"command": "check", "description": "Check latest videos in PikPak My Telegram"},
                    {"command": "watch", "description": "Toggle auto-watch on My Telegram (on/off)"},
                    {"command": "settings", "description": "Choose Whisper model & language"},
                    {"command": "folder", "description": "Set PikPak target folder (default T1.12)"},
                    {"command": "logout", "description": "Sign out of PikPak"},
                    {"command": "help", "description": "How to use PikPak Subtitle Translator"},
                ]
            },
        )
        r2 = api.call("setChatMenuButton", {"menu_button": {"type": "commands"}})
        if r1.get("ok") and r2.get("ok"):
            menu_registered = True

    _register_bot_menu()

    def _process_video(chat_id: int | str, file_id: str, include_srt: bool) -> None:
        prefs = store.get_prefs(chat_id)
        pp = PikPakClient(token_file=store.token_path(chat_id))
        try:
            det = pp.get_file_details(file_id)
            name = str(det.get("name") or "video.mp4")
            parent_id = str(det.get("parent_id") or "")
            dl_url = str(det.get("download_url") or det.get("web_content_link") or "").strip()
            t_folder_id = pp.ensure_folder(prefs["target_folder"])

            if not include_srt:
                pp.copy_item(file_id, t_folder_id)
                api.send_message(
                    chat_id,
                    f"✅ Saved <b>{html.escape(name)}</b> to <b>{html.escape(prefs['target_folder'])}</b> (without <code>.srt</code>).",
                    reply_markup={"inline_keyboard": [[{"text": "🌐 Open Folder", "url": pikpak_web_url(t_folder_id)}]]},
                )
                return

            if not dl_url:
                api.send_message(chat_id, "⚠️ Missing PikPak stream URL.")
                return

            siblings = [str(i.get("name") or "") for i in pp.list_folder_all(parent_id)] if parent_id else []
            existing = folder_has_matching_srt(siblings, name)
            tracks = probe_subtitle_tracks(dl_url)
            if existing or any(tr.matches_language(prefs["target_lang"]) for tr in tracks):
                pp.copy_item(file_id, t_folder_id)
                api.send_message(
                    chat_id,
                    f"✅ <b>{html.escape(name)}</b> already has subtitles in target language.\n"
                    f"Copied video to <b>{html.escape(prefs['target_folder'])}</b> without re-translating.",
                )
                return

            pp.copy_item(file_id, t_folder_id)
            srt_name = build_srt_filename(name)
            api.send_message(
                chat_id,
                f"⏳ Generating <code>{html.escape(srt_name)}</code> using <code>{html.escape(prefs['model'])}</code> "
                f"({html.escape(prefs['source_lang'])} → {html.escape(prefs['target_lang'])})...",
            )
            srt_text, method = generate_srt_for_source(
                dl_url,
                model_name=prefs["model"],
                source_lang=prefs["source_lang"],
                target_lang=prefs["target_lang"],
                tracks=tracks,
            )
            if not srt_text.strip():
                api.send_message(chat_id, "⚠️ No speech or subtitles found to translate.")
                return

            srt_bytes = srt_text.encode("utf-8")
            pp.upload_bytes(srt_name, srt_bytes, parent_id=t_folder_id)
            api.send_document(
                chat_id,
                srt_name,
                srt_bytes,
                caption=f"✅ Saved to PikPak <b>{html.escape(prefs['target_folder'])}</b> with <code>{html.escape(srt_name)}</code> <i>({html.escape(method)})</i>",
                reply_markup={"inline_keyboard": [[{"text": "🌐 Open PikPak Folder", "url": pikpak_web_url(t_folder_id)}]]},
            )
        except Exception as exc:
            api.send_message(chat_id, f"⚠️ Failed: {html.escape(str(exc))}")

    def _watcher_loop() -> None:
        while True:
            for cid in store.list_watching_chats():
                pp = PikPakClient(token_file=store.token_path(cid))
                if not pp.token:
                    continue
                try:
                    tg_id = pp.find_my_telegram_folder()
                    if not tg_id:
                        continue
                    items = pp.list_folder_all(tg_id, max_items=30)
                    prefs = store.get_prefs(cid)
                    seen = set(prefs.get("seen_ids") or [])
                    new_vids = [
                        it for it in items
                        if it.get("kind") != "folder"
                        and re.search(r"\.(?:mp4|mkv|webm|avi|mov|m4v)$", str(it.get("name") or ""), re.I)
                        and str(it.get("id")) not in seen
                    ]
                    if new_vids:
                        for v in new_vids[:5]:
                            vid = str(v["id"])
                            seen.add(vid)
                            api.send_message(
                                cid,
                                f"🆕 <b>New video in My Telegram:</b>\n🎬 {html.escape(str(v.get('name')))} ({html.escape(str(v.get('size', '-')))})\n\nChoose an option:",
                                reply_markup=build_video_prompt_markup(vid, prefs),
                            )
                        prefs["seen_ids"] = list(seen)[-200:]
                        store.save_prefs(cid, prefs)
                except Exception:
                    pass
            time.sleep(20)

    def _send_login_prompt(cid: int | str) -> None:
        dev = request_device_code()
        verify_url = str(dev.get("verification_uri_complete") or dev.get("verification_url") or "")
        api.send_message(
            cid,
            f"🔑 <b>Sign in to PikPak</b>\n\nTap the button below to approve access in your browser.\n"
            f"Code: <code>{html.escape(str(dev.get('user_code', '')))}</code>",
            reply_markup=build_login_markup(verify_url),
        )

        def _finish_login(target_cid=cid, d=dev):
            tok = poll_device_token(d["device_code"], int(d.get("expires_in", 180)), int(d.get("interval", 3)))
            if tok:
                PikPakClient(token_file=store.token_path(target_cid)).save_token(tok)
                api.send_message(
                    target_cid,
                    "✅ <b>Signed in to PikPak!</b>\nUse the buttons below or tap 📥 My Telegram to start.",
                    reply_markup=build_main_reply_keyboard(),
                )
            else:
                api.send_message(target_cid, "⚠️ Login timed out. Tap <b>🔑 Sign In</b> to try again.")

        threading.Thread(target=_finish_login, daemon=True).start()

    def _send_check_videos(cid: int | str) -> None:
        prefs = store.get_prefs(cid)
        pp = PikPakClient(token_file=store.token_path(cid))
        if not pp.token:
            api.send_message(cid, "Please sign in first:", reply_markup=build_home_inline_markup())
            return
        tg_id = pp.find_my_telegram_folder()
        if not tg_id:
            api.send_message(cid, "No <b>My Telegram</b> folder found in PikPak yet.")
            return
        vids = [
            it for it in pp.list_folder_all(tg_id, max_items=30)
            if it.get("kind") != "folder" and re.search(r"\.(?:mp4|mkv|webm|avi|mov|m4v)$", str(it.get("name") or ""), re.I)
        ]
        if not vids:
            api.send_message(cid, "No videos found in <b>My Telegram</b>.")
            return
        for v in vids[:5]:
            api.send_message(
                cid,
                f"🎬 <b>{html.escape(str(v.get('name')))}</b> ({html.escape(str(v.get('size', '-')))})",
                reply_markup=build_video_prompt_markup(str(v["id"]), prefs),
            )

    def _handle_direct_media(cid: int | str, media: dict[str, Any], prefs: dict[str, Any]) -> None:
        pp = PikPakClient(token_file=store.token_path(cid))
        if not pp.token:
            api.send_message(cid, "Please sign in to PikPak first, then resend or check My Telegram:", reply_markup=build_home_inline_markup())
            return
        fname = str(media.get("file_name") or f"video_{media.get('file_unique_id', 'tg')}.mp4")
        fsize = int(media.get("file_size") or 0)
        mime = str(media.get("mime_type") or "video/mp4")
        size_mb = f"{fsize / (1024 * 1024):.1f} MB" if fsize else "unknown size"
        forward_markup = {
            "inline_keyboard": [
                [
                    {"text": "📥 Check My Telegram", "callback_data": "check_now"},
                    {"text": "👁️ Toggle Auto-Watch", "callback_data": "toggle_watch_msg"},
                ],
                [{"text": "🤖 Open @PikPak_Bot", "url": "https://t.me/PikPak_Bot"}],
            ]
        }
        if fsize > 19 * 1024 * 1024 or not media.get("file_id"):
            api.send_message(
                cid,
                f"🎬 Received <b>{html.escape(fname)}</b> ({size_mb}).\n\n"
                "Telegram restricts custom bots from downloading files over <b>20 MB</b> directly.\n"
                "1. Forward this video to @PikPak_Bot (saves up to 4 GB into <b>My Telegram</b>).\n"
                "2. Tap <b>📥 Check My Telegram</b> below (or enable <b>👁️ Auto-Watch</b>) to save with or without <code>.srt</code>!",
                reply_markup=forward_markup,
            )
            return

        api.send_message(cid, f"⏳ Saving <b>{html.escape(fname)}</b> ({size_mb}) to your PikPak <b>My Telegram</b>...")
        try:
            raw_bytes = api.download_file(str(media["file_id"]))
            tg_id = pp.find_my_telegram_folder() or pp.ensure_folder("My Telegram")
            up = pp.upload_bytes(fname, raw_bytes, parent_id=tg_id, content_type=mime)
            fid = str(up.get("id") or "")
            if not fid:
                raise RuntimeError("PikPak did not return a file ID.")
            api.send_message(
                cid,
                f"✅ Saved to PikPak <b>My Telegram</b>:\n🎬 <b>{html.escape(fname)}</b> ({size_mb})\n\nChoose an option:",
                reply_markup=build_video_prompt_markup(fid, prefs),
            )
        except Exception as exc:
            api.send_message(
                cid,
                f"⚠️ Direct upload did not complete ({html.escape(str(exc))}).\n\n"
                "Forward the video to @PikPak_Bot so it saves in PikPak <b>My Telegram</b>, then tap <b>📥 Check My Telegram</b>:",
                reply_markup=forward_markup,
            )

    threading.Thread(target=_watcher_loop, daemon=True).start()
    print("PikPak Subtitle Translator Telegram Bot running...")

    last_update_id = 0
    while True:
        try:
            resp = api.call("getUpdates", {"offset": last_update_id + 1, "timeout": 20}, timeout=30)
            if not resp.get("ok"):
                time.sleep(3)
                continue
            _register_bot_menu()
            for upd in resp.get("result", []):
                last_update_id = max(last_update_id, int(upd["update_id"]))
                cb = upd.get("callback_query")
                if cb:
                    api.call("answerCallbackQuery", {"callback_query_id": cb["id"]})
                    cmsg = cb.get("message") or {}
                    cid = (cmsg.get("chat") or {}).get("id")
                    mid = cmsg.get("message_id")
                    data = cb.get("data", "")
                    if not cid:
                        continue
                    if allowed_ids and str(cid) not in allowed_ids:
                        api.send_message(cid, "🔒 This bot is set to private mode. Run your own copy from GH-IRIS/PikpakT.")
                        continue
                    prefs = store.get_prefs(cid)

                    if data == "login_start":
                        _send_login_prompt(cid)
                        continue
                    if data == "check_now":
                        _send_check_videos(cid)
                        continue
                    if data == "open_settings":
                        t, m = build_settings_markup(prefs)
                        api.send_message(cid, t, reply_markup=m)
                        continue
                    if data == "toggle_watch_msg":
                        prefs["watch"] = not prefs.get("watch", False)
                        store.save_prefs(cid, prefs)
                        api.send_message(cid, f"👁️ Auto-watch on <b>My Telegram</b> is now <b>{'ON' if prefs['watch'] else 'OFF'}</b>.")
                        continue
                    if data.startswith("go:"):
                        _, with_srt, fid = data.split(":", 2)
                        threading.Thread(target=_process_video, args=(cid, fid, with_srt == "1"), daemon=True).start()
                    elif data.startswith("menu_lang:"):
                        fid = data.split(":", 1)[1]
                        rows = []
                        row = []
                        for code, label in SUPPORTED_SOURCE_LANGUAGES.items():
                            mark = "✅ " if prefs["source_lang"] == code else ""
                            row.append({"text": f"{mark}{label.split('(')[0].strip()}", "callback_data": f"set_lang:{code}:{fid}"})
                            if len(row) == 2:
                                rows.append(row)
                                row = []
                        if row:
                            rows.append(row)
                        api.send_message(cid, "🌐 <b>Select Spoken Language:</b>", reply_markup={"inline_keyboard": rows})
                    elif data.startswith("set_lang:"):
                        _, code, fid = data.split(":", 2)
                        prefs["source_lang"] = code
                        store.save_prefs(cid, prefs)
                        if fid:
                            api.send_message(cid, f"✅ Spoken language set to <b>{SUPPORTED_SOURCE_LANGUAGES.get(code, code)}</b>.", reply_markup=build_video_prompt_markup(fid, prefs))
                        else:
                            t, m = build_settings_markup(prefs)
                            api.edit_message(cid, mid, t, reply_markup=m)
                    elif data.startswith("menu_mod:"):
                        fid = data.split(":", 1)[1]
                        rows = [
                            [{"text": f"{'✅ ' if prefs['model']==m else ''}{m} — {desc.split(',')[0]}", "callback_data": f"set_mod:{m}:{fid}"}]
                            for m, desc in WHISPER_MODELS.items()
                        ]
                        api.send_message(cid, "🧠 <b>Choose Whisper Model:</b>", reply_markup={"inline_keyboard": rows})
                    elif data.startswith("set_mod:"):
                        _, mod, fid = data.split(":", 2)
                        prefs["model"] = validate_model_name(mod)
                        store.save_prefs(cid, prefs)
                        if fid:
                            api.send_message(cid, f"✅ Model set to <code>{prefs['model']}</code>.", reply_markup=build_video_prompt_markup(fid, prefs))
                        else:
                            t, m = build_settings_markup(prefs)
                            api.edit_message(cid, mid, t, reply_markup=m)
                    elif data.startswith("set_tgt:"):
                        _, code, fid = data.split(":", 2)
                        prefs["target_lang"] = code
                        store.save_prefs(cid, prefs)
                        t, m = build_settings_markup(prefs, fid)
                        api.edit_message(cid, mid, t, reply_markup=m)
                    elif data == "toggle_watch":
                        prefs["watch"] = not prefs.get("watch", False)
                        store.save_prefs(cid, prefs)
                        t, m = build_settings_markup(prefs)
                        api.edit_message(cid, mid, t, reply_markup=m)
                    continue

                msg = upd.get("message") or {}
                cid = (msg.get("chat") or {}).get("id")
                text = (msg.get("text") or "").strip()
                caption = (msg.get("caption") or "").strip()
                media = msg.get("video") or msg.get("document") or msg.get("animation")
                if not cid or (not text and not caption and not media):
                    continue
                if allowed_ids and str(cid) not in allowed_ids:
                    api.send_message(cid, "🔒 This bot is set to private mode. Clone GH-IRIS/PikpakT and paste your own @BotFather token to run your own bot.")
                    continue
                prefs = store.get_prefs(cid)
                pp = PikPakClient(token_file=store.token_path(cid))

                if media and not text.startswith("/"):
                    threading.Thread(target=_handle_direct_media, args=(cid, media, prefs), daemon=True).start()
                    continue

                if text.startswith("/start") or text.startswith("/help") or text == "❓ Menu & Help":
                    api.send_message(
                        cid,
                        "<b>PikPak Subtitle Translator Bot</b>\n\n"
                        "1. Tap <b>🔑 Sign In to PikPak</b> to connect your own PikPak account.\n"
                        "2. Forward videos to @PikPak_Bot so they save into <b>My Telegram</b>.\n"
                        "3. Tap <b>📥 My Telegram</b> (or enable Auto-Watch) to pick <b>Save With .srt</b> / <b>Save Without .srt</b>, language, and Whisper model.\n\n"
                        f"🔒 <b>Your Telegram ID:</b> <code>{cid}</code>\n"
                        "<i>Tip: Put this ID in ALLOWED_TELEGRAM_IDS inside .env to lock your bot to yourself.</i>",
                        reply_markup=build_main_reply_keyboard(),
                    )
                    api.send_message(cid, "Quick Actions:", reply_markup=build_home_inline_markup())
                elif text.startswith("/login") or text == "🔑 Sign In":
                    _send_login_prompt(cid)
                elif text.startswith("/logout"):
                    pp.clear_token()
                    api.send_message(cid, "Signed out of PikPak.")
                elif text.startswith("/folder") or text == "📁 Target Folder":
                    arg = text[7:].strip() if text.startswith("/folder") else ""
                    if not arg:
                        api.send_message(cid, f"Current target folder: <code>{html.escape(prefs['target_folder'])}</code>\nChange via: <code>/folder T1.12</code>")
                    else:
                        prefs["target_folder"] = arg
                        store.save_prefs(cid, prefs)
                        api.send_message(cid, f"✅ Target folder set to <b>{html.escape(arg)}</b>.")
                elif text.startswith("/watch") or text == "👁️ Auto-Watch":
                    arg = text[6:].strip().lower() if text.startswith("/watch") else ""
                    prefs["watch"] = arg in ("on", "1", "true") if arg else not prefs.get("watch", False)
                    store.save_prefs(cid, prefs)
                    api.send_message(cid, f"👁️ Auto-watch on <b>My Telegram</b> is now <b>{'ON' if prefs['watch'] else 'OFF'}</b>.")
                elif text.startswith("/settings") or text == "⚙️ Settings":
                    t, m = build_settings_markup(prefs)
                    api.send_message(cid, t, reply_markup=m)
                elif text.startswith("/check") or text == "📥 My Telegram":
                    _send_check_videos(cid)
                elif re.search(r"(?:magnet:\?|https?://)\S+", text):
                    if not pp.token:
                        api.send_message(cid, "Please sign in to PikPak first:", reply_markup=build_home_inline_markup())
                    else:
                        link_m = re.search(r"(?:magnet:\?|https?://)\S+", text)
                        url = link_m.group(0) if link_m else ""
                        try:
                            tg_id = pp.find_my_telegram_folder() or ""
                            pp.add_link(url, parent_id=tg_id)
                            api.send_message(
                                cid,
                                "✅ Link sent to PikPak cloud download! Once ready, tap <b>📥 My Telegram</b>:",
                                reply_markup={"inline_keyboard": [[{"text": "📥 Check My Telegram", "callback_data": "check_now"}]]},
                            )
                        except Exception as exc:
                            api.send_message(cid, f"⚠️ Could not add link: {html.escape(str(exc))}")
                elif text:
                    api.send_message(
                        cid,
                        "Use the menu buttons below or forward a video to @PikPak_Bot, then tap <b>📥 My Telegram</b>.",
                        reply_markup=build_home_inline_markup(),
                    )
        except Exception as exc:
            print(f"[Bot] Loop error: {exc}")
            time.sleep(3)


if __name__ == "__main__":
    main()