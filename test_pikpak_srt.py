import json
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from app import AppState, load_env_file, make_handler
from pikpak_api import PikPakClient, parse_mcp_tool_text, pikpak_web_url
from subtitles import (
    WHISPER_MODELS,
    build_srt_filename,
    folder_has_matching_srt,
    parse_ffmpeg_subtitle_tracks,
    segments_to_srt,
    validate_model_name,
)
from telegram_bot import (
    UserStore,
    build_home_inline_markup,
    build_login_markup,
    build_main_reply_keyboard,
    build_settings_markup,
    build_video_prompt_markup,
    parse_allowed_ids,
)


class FakePikPak(PikPakClient):
    def __init__(self):
        super().__init__(token="fake-token")

    def account_info(self):
        return {"name": "DemoUser", "email": "demo@example.com", "storage": {"used": "1 GB", "total": "10 TB"}}

    def find_my_telegram_folder(self):
        return "MY_TG_ID"

    def list_folder_all(self, parent_id="", max_items=300):
        return [
            {"id": "VID1", "name": "123 drama.mp4", "kind": "file", "size": "250 MB"},
            {"id": "SUB1", "name": "already.srt", "kind": "file", "size": "12 KB"},
        ]


class TestPikPakSrt(unittest.TestCase):
    def test_srt_filename_and_model_validation(self):
        self.assertEqual(build_srt_filename("123.mp4"), "123.srt")
        self.assertEqual(build_srt_filename("123 English Subtitles.mkv"), "123.srt")
        self.assertNotIn(".en.", build_srt_filename("Korean Drama E01.mkv"))
        self.assertEqual(validate_model_name("large-v3-turbo"), "large-v3-turbo")
        self.assertEqual(validate_model_name("unknown-model"), "small")
        self.assertIn("medium", WHISPER_MODELS)

    def test_subtitle_stream_and_sibling_detection(self):
        stderr = "  Stream #0:1(kor): Subtitle: ass\n  Stream #0:2(eng): Subtitle: subrip\n    title           : English\n"
        tracks = parse_ffmpeg_subtitle_tracks(stderr)
        self.assertEqual(len(tracks), 2)
        self.assertFalse(tracks[0].is_english)
        self.assertTrue(tracks[1].is_english)
        self.assertTrue(tracks[0].matches_language("kor"))
        self.assertEqual(folder_has_matching_srt(["ep1.mp4", "ep1.srt"], "ep1.mp4"), "ep1.srt")
        self.assertIsNone(folder_has_matching_srt(["ep1.mp4"], "ep1.mp4"))

        srt = segments_to_srt([(0.5, 2.0, "Hello"), (2.5, 4.0, "World")])
        self.assertIn("00:00:00,500 --> 00:00:02,000", srt)

    def test_pikpak_helpers_and_web_api(self):
        self.assertEqual(pikpak_web_url("ABC"), "https://mypikpak.com/drive/all/ABC")
        self.assertEqual(parse_mcp_tool_text({"result": {"content": [{"text": '{"ok": 1}'}]}}), {"ok": 1})

        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            state = AppState(token_file=Path(tmp) / ".pikpak_token", srt_dir=Path(tmp) / "srt", env_file=env_path)
            state.pikpak = FakePikPak()
            srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                status = json.loads(opener.open(f"http://127.0.0.1:{port}/api/auth/status").read().decode())
                self.assertTrue(status["signed_in"])
                self.assertEqual(status["my_telegram_id"], "MY_TG_ID")

                files = json.loads(opener.open(f"http://127.0.0.1:{port}/api/files?folder_id=MY_TG_ID").read().decode())
                self.assertEqual(len(files["files"]), 2)

                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/telegram/token",
                    data=json.dumps({"token": "123:test_tok", "skip_verify": True}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                tok_res = json.loads(opener.open(req).read().decode())
                self.assertTrue(tok_res["ok"])
                self.assertIn("TELEGRAM_BOT_TOKEN=123:test_tok", env_path.read_text(encoding="utf-8"))

                clr_req = urllib.request.Request(f"http://127.0.0.1:{port}/api/telegram/clear", data=b"{}", method="POST")
                clr_res = json.loads(opener.open(clr_req).read().decode())
                self.assertTrue(clr_res["ok"])
                self.assertNotIn("123:test_tok", env_path.read_text(encoding="utf-8"))

                quoted_env = Path(tmp) / ".env.quoted"
                quoted_env.write_text('TEST_QUOTED_KEY="abc_123"\n', encoding="utf-8")
                load_env_file(quoted_env)
                import os
                self.assertEqual(os.environ.get("TEST_QUOTED_KEY"), "abc_123")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_telegram_user_store_and_keyboards(self):
        self.assertEqual(parse_allowed_ids(""), set())
        self.assertEqual(parse_allowed_ids("111, 222 "), {"111", "222"})
        with tempfile.TemporaryDirectory() as tmp:
            store = UserStore(root=Path(tmp))
            prefs = store.get_prefs("999")
            self.assertEqual(prefs["model"], "small")
            prefs["watch"] = True
            prefs["model"] = "large-v3-turbo"
            store.save_prefs("999", prefs)
            self.assertIn("999", store.list_watching_chats())

            markup = build_video_prompt_markup("VID1", prefs)
            self.assertEqual(markup["inline_keyboard"][0][0]["callback_data"], "go:1:VID1")
            self.assertEqual(markup["inline_keyboard"][0][1]["callback_data"], "go:0:VID1")

            st_text, st_mk = build_settings_markup(prefs)
            self.assertIn("large-v3-turbo", st_text)
            self.assertTrue(len(st_mk["inline_keyboard"]) == 2)

            rk = build_main_reply_keyboard()
            self.assertTrue(rk["is_persistent"])
            self.assertTrue(rk["resize_keyboard"])
            lm = build_login_markup("https://mypikpak.com/drive/qr-login?user_code=123")
            self.assertEqual(lm["inline_keyboard"][0][0]["url"], "https://mypikpak.com/drive/qr-login?user_code=123")
            hm = build_home_inline_markup()
            self.assertEqual(hm["inline_keyboard"][0][0]["callback_data"], "login_start")


if __name__ == "__main__":
    unittest.main()