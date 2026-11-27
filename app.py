"""Standalone Local Web UI for PikPak Subtitle Check & Translation (`pikpak-srt`)."""

from __future__ import annotations

import argparse
import html
import json
import os
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from pikpak_api import (
    PikPakClient,
    pikpak_web_url,
    poll_device_token_once,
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


def load_env_file(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        clean_val = v.strip().strip('"').strip("'")
        os.environ.setdefault(k.strip(), clean_val)


def save_env_key(env_path: Path, key: str, value: str) -> None:
    """Create or update a single KEY=VALUE line in `.env` cleanly."""
    clean = value.strip()
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    updated = False
    new_lines: list[str] = []
    for raw in lines:
        if raw.strip().startswith(f"{key}="):
            if clean:
                new_lines.append(f"{key}={clean}")
            updated = True
        else:
            new_lines.append(raw)
    if not updated and clean:
        new_lines.append(f"{key}={clean}")
    env_path.write_text("\n".join(new_lines) + ("\n" if new_lines else ""), encoding="utf-8")
    if clean:
        os.environ[key] = clean
    else:
        os.environ.pop(key, None)


def has_cuda_gpu() -> bool:
    try:
        import ctranslate2

        return ctranslate2.get_cuda_device_count() > 0
    except Exception:
        return False


class AppState:
    """Thread-safe application state for PikPak client and background subtitle jobs."""

    def __init__(self, token_file: Path, srt_dir: Path, env_file: Path | None = None) -> None:
        self.pikpak = PikPakClient(token_file=token_file)
        self.srt_dir = srt_dir
        self.srt_dir.mkdir(parents=True, exist_ok=True)
        self.env_file = env_file or (BASE_DIR / ".env")
        self.tg_proc: subprocess.Popen | None = None
        self.tg_bot_username: str = ""
        self.jobs: dict[str, dict[str, Any]] = {}
        self.lock = threading.Lock()


HTML_PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>PikPak Subtitle Translator</title>
  <style>
    :root {
      --bg: #0b1020; --card: #131b31; --muted: #93a4c7; --text: #eef3ff;
      --accent: #4f8cff; --ok: #28c76f; --warn: #ff9f43; --err: #ff5c75; --border: #253256;
    }
    * { box-sizing: border-box; }
    body { margin: 0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background: var(--bg); color: var(--text); }
    .wrap { max-width: 1100px; margin: 0 auto; padding: 24px 16px 60px; }
    h1 { margin: 0 0 6px; font-size: 24px; }
    .sub { color: var(--muted); font-size: 14px; margin-bottom: 20px; }
    .card { background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 16px; margin-bottom: 16px; }
    .row { display: flex; gap: 12px; flex-wrap: wrap; align-items: center; }
    .grow { flex: 1 1 200px; }
    label { display: block; font-size: 12px; color: var(--muted); margin-bottom: 4px; }
    select, input { width: 100%; background: #0d1426; color: var(--text); border: 1px solid var(--border); border-radius: 8px; padding: 9px 10px; font-size: 14px; }
    button { background: var(--accent); color: #fff; border: 0; border-radius: 8px; padding: 9px 14px; font-size: 13px; font-weight: 600; cursor: pointer; }
    button.sec { background: #1e2a4a; color: var(--text); border: 1px solid var(--border); }
    button.ok { background: #1c8f4d; }
    button.warn { background: #b5651d; }
    button:disabled { opacity: 0.5; cursor: not-allowed; }
    .pill { display: inline-block; padding: 3px 9px; border-radius: 999px; font-size: 12px; background: #1e2a4a; color: var(--muted); }
    .pill.ok { background: rgba(40,199,111,0.16); color: var(--ok); }
    .pill.err { background: rgba(255,92,117,0.16); color: var(--err); }
    table { width: 100%; border-collapse: collapse; margin-top: 10px; }
    th, td { text-align: left; padding: 10px 8px; border-bottom: 1px solid var(--border); font-size: 14px; vertical-align: middle; }
    th { color: var(--muted); font-weight: 600; font-size: 12px; text-transform: uppercase; }
    a { color: #7bb0ff; text-decoration: none; }
    .actions { display: flex; gap: 6px; flex-wrap: wrap; }
    .small { font-size: 12px; color: var(--muted); }
    .hidden { display: none; }
  </style>
</head>
<body>
<div class="wrap">
  <div class="row" style="justify-content:space-between; margin-bottom: 10px;">
    <div>
      <h1>PikPak Subtitle Translator</h1>
      <div class="sub">Sign in to PikPak, auto-detect videos forwarded via @PikPak_Bot, check for English subs, and save to a folder with or without <code>.srt</code>.</div>
    </div>
    <div id="gpuBadge" class="pill">Checking hardware...</div>
  </div>

  <div id="authCard" class="card">
    <div class="row" style="justify-content:space-between;">
      <div>
        <strong>PikPak Account:</strong> <span id="authStatus" class="pill">Checking...</span>
        <div id="authDetail" class="small" style="margin-top:4px;"></div>
      </div>
      <div class="actions">
        <button id="loginBtn" onclick="startLogin()">Sign in to PikPak</button>
        <button id="logoutBtn" class="sec hidden" onclick="logout()">Sign out</button>
      </div>
    </div>
    <div id="loginBox" class="hidden" style="margin-top:12px; padding-top:12px; border-top:1px solid var(--border);">
      <div id="loginLinkWrap"></div>
      <div class="small" style="margin-top:6px;">Waiting for browser authorization...</div>
    </div>
  </div>

  <div id="mainArea" class="hidden">
    <div class="card">
      <div class="row">
        <div class="grow">
          <label>Target PikPak Folder</label>
          <input id="targetFolder" value="T1.12" placeholder="e.g. T1.12" />
        </div>
        <div class="grow">
          <label>Source Spoken Language</label>
          <select id="sourceLang"></select>
        </div>
        <div class="grow">
          <label>Target Subtitle Language</label>
          <select id="targetLang"></select>
        </div>
        <div class="grow">
          <label>Whisper ML Model</label>
          <select id="whisperModel"></select>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="row" style="justify-content:space-between;">
        <div class="actions">
          <button onclick="openMyTelegram()">My Telegram (@PikPak_Bot)</button>
          <button class="sec" onclick="loadFolder('')">All Drive Root</button>
          <button class="sec" onclick="openTargetFolder()">Open Target Folder</button>
        </div>
        <div id="folderLabel" class="small"></div>
      </div>
      <table>
        <thead>
          <tr><th>Name</th><th>Size</th><th>Actions</th></tr>
        </thead>
        <tbody id="filesBody"></tbody>
      </table>
    </div>

    <div class="card">
      <strong>Subtitle &amp; Save Jobs</strong>
      <div id="jobsList" class="small" style="margin-top:8px;">No jobs started yet.</div>
    </div>
  </div>

  <div class="card">
    <div class="row" style="justify-content:space-between;">
      <div>
        <strong>Telegram Companion Bot (Optional):</strong>
        <span id="tgStatus" class="pill">Not configured</span>
        <div class="small" style="margin-top:4px;">Run your own private @BotFather bot locally on your PC — your tokens and Whisper AI stay 100% on your machine.</div>
      </div>
      <div class="actions">
        <button id="tgToggleBtn" class="sec" onclick="toggleTgBot()">Start / Stop Bot</button>
        <button id="tgClearBtn" class="sec hidden" onclick="clearTgToken()">Remove Token</button>
      </div>
    </div>
    <div class="small" style="margin-top:8px; line-height:1.5;">
      <strong>3-step setup to add your own private bot:</strong>
      1) Message <a href="https://t.me/BotFather" target="_blank">@BotFather</a> on Telegram and send <code>/newbot</code> &rarr;
      2) Paste your bot token below (saved locally in gitignored <code>.env</code>) &rarr;
      3) Click <strong>Save &amp; Start Bot</strong>, then message your bot <code>/start</code> and <code>/login</code>.
    </div>
    <div class="row" style="margin-top:10px;">
      <div class="grow">
        <input id="tgTokenInput" type="password" placeholder="Paste your TELEGRAM_BOT_TOKEN from @BotFather (e.g. 123456:ABC...)" />
      </div>
      <div class="actions">
        <button class="ok" onclick="saveTgToken(true)">Save &amp; Start Bot</button>
        <button class="sec" onclick="saveTgToken(false)">Save Token Only</button>
      </div>
    </div>
    <div id="tgMsg" class="small" style="margin-top:6px;"></div>
  </div>
</div>

<script>
let currentFolderId = '';
let myTelegramId = '';
let authPollTimer = null;

async function api(path, opts) {
  const r = await fetch(path, opts);
  return await r.json();
}

async function init() {
  const st = await api('/api/auth/status');
  document.getElementById('gpuBadge').textContent = st.cuda ? 'CUDA GPU Ready (fast)' : 'CPU Mode (int8)';
  document.getElementById('gpuBadge').className = 'pill ' + (st.cuda ? 'ok' : '');

  const sSel = document.getElementById('sourceLang');
  const tSel = document.getElementById('targetLang');
  const mSel = document.getElementById('whisperModel');
  sSel.innerHTML = Object.entries(st.source_languages).map(([k,v]) => `<option value="${k}">${v}</option>`).join('');
  tSel.innerHTML = Object.entries(st.target_languages).map(([k,v]) => `<option value="${k}">${v}</option>`).join('');
  mSel.innerHTML = Object.entries(st.models).map(([k,v]) => `<option value="${k}" ${k===st.default_model?'selected':''}>${k} — ${v}</option>`).join('');
  document.getElementById('targetFolder').value = st.default_target_folder || 'T1.12';

  if (st.signed_in) {
    document.getElementById('authStatus').textContent = 'Connected';
    document.getElementById('authStatus').className = 'pill ok';
    document.getElementById('authDetail').textContent = `${st.account.name || 'User'} (${st.account.email || ''}) • Used ${st.account.storage?.used || '?'} / ${st.account.storage?.total || '?'}`;
    document.getElementById('loginBtn').classList.add('hidden');
    document.getElementById('logoutBtn').classList.remove('hidden');
    document.getElementById('mainArea').classList.remove('hidden');
    myTelegramId = st.my_telegram_id || '';
    if (myTelegramId) openMyTelegram();
    else loadFolder('');
  } else {
    document.getElementById('authStatus').textContent = 'Signed Out';
    document.getElementById('authStatus').className = 'pill err';
    document.getElementById('loginBtn').classList.remove('hidden');
    document.getElementById('logoutBtn').classList.add('hidden');
    document.getElementById('mainArea').classList.add('hidden');
  }
  updateTgUi(st);
  refreshJobs();
  setInterval(refreshJobs, 3000);
}

function updateTgUi(st) {
  const el = document.getElementById('tgStatus');
  const clr = document.getElementById('tgClearBtn');
  if (st.telegram_configured) clr.classList.remove('hidden');
  else clr.classList.add('hidden');
  if (st.telegram_running) {
    el.innerHTML = st.telegram_bot_username ? `Running (<a href="https://t.me/${st.telegram_bot_username}" target="_blank">@${st.telegram_bot_username}</a>)` : 'Running';
    el.className = 'pill ok';
  } else if (st.telegram_configured) {
    el.textContent = st.telegram_bot_username ? `Ready (@${st.telegram_bot_username})` : 'Token saved (.env)';
    el.className = 'pill';
  } else {
    el.textContent = 'Not configured';
    el.className = 'pill';
  }
}

async function saveTgToken(autoStart) {
  const tok = document.getElementById('tgTokenInput').value.trim();
  if (!tok) return;
  document.getElementById('tgMsg').textContent = 'Verifying token with Telegram...';
  const r = await api('/api/telegram/token', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({token: tok, auto_start: !!autoStart})
  });
  document.getElementById('tgTokenInput').value = '';
  document.getElementById('tgMsg').textContent = r.ok ? (r.message || `Saved token for @${r.username || 'bot'}`) : ('Error: ' + (r.error || 'invalid token'));
  const st = await api('/api/auth/status');
  updateTgUi(st);
}

async function clearTgToken() {
  const r = await api('/api/telegram/clear', {method: 'POST'});
  document.getElementById('tgMsg').textContent = r.message || '';
  const st = await api('/api/auth/status');
  updateTgUi(st);
}

async function toggleTgBot() {
  const r = await api('/api/telegram/toggle', {method: 'POST'});
  document.getElementById('tgMsg').textContent = r.message || r.error || '';
  const st = await api('/api/auth/status');
  updateTgUi(st);
}

async function startLogin() {
  const res = await api('/api/auth/device/start', {method:'POST'});
  document.getElementById('loginBox').classList.remove('hidden');
  document.getElementById('loginLinkWrap').innerHTML =
    `<a href="${res.verification_uri_complete}" target="_blank"><button class="ok">Open PikPak Login Page (${res.user_code})</button></a>`;
  window.open(res.verification_uri_complete, '_blank');
  if (authPollTimer) clearInterval(authPollTimer);
  authPollTimer = setInterval(async () => {
    const p = await api('/api/auth/device/poll', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({device_code: res.device_code})
    });
    if (p.status === 'authorized') {
      clearInterval(authPollTimer);
      document.getElementById('loginBox').classList.add('hidden');
      init();
    }
  }, 3000);
}

async function logout() {
  await api('/api/auth/logout', {method:'POST'});
  init();
}

function openMyTelegram() {
  loadFolder(myTelegramId || '');
}

async function openTargetFolder() {
  const name = document.getElementById('targetFolder').value.trim() || 'T1.12';
  const r = await api('/api/ensure_folder', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({name})
  });
  if (r.folder_id) loadFolder(r.folder_id);
}

async function loadFolder(fid) {
  currentFolderId = fid;
  document.getElementById('filesBody').innerHTML = '<tr><td colspan="3" class="small">Loading...</td></tr>';
  const res = await api('/api/files?folder_id=' + encodeURIComponent(fid));
  document.getElementById('folderLabel').innerHTML = `<a href="${res.web_url}" target="_blank">Open current folder in PikPak Web</a>`;
  const rows = (res.files || []).map(f => {
    const safeName = f.name.replace(/</g,'&lt;');
    if (f.kind === 'folder') {
      return `<tr><td>📁 <a href="#" onclick="loadFolder('${f.id}');return false;">${safeName}</a></td><td>-</td><td><button class="sec" onclick="loadFolder('${f.id}')">Open</button></td></tr>`;
    }
    const isVid = /\.(mp4|mkv|webm|avi|mov|m4v|ts)$/i.test(f.name);
    const acts = isVid ? `
      <button class="sec" onclick="checkSubs('${f.id}', this)">Check Subs</button>
      <button class="ok" onclick="processFile('${f.id}', true)">Save With .srt</button>
      <button class="sec" onclick="processFile('${f.id}', false)">Save Without .srt</button>
    ` : `<span class="small">Subtitle / File</span>`;
    return `<tr><td>🎬 ${safeName}</td><td>${f.size || '-'}</td><td><div class="actions">${acts}</div><div class="small" id="sub_${f.id}"></div></td></tr>`;
  }).join('');
  document.getElementById('filesBody').innerHTML = rows || '<tr><td colspan="3" class="small">Folder is empty.</td></tr>';
}

async function checkSubs(fileId, btn) {
  btn.disabled = true;
  const out = document.getElementById('sub_' + fileId);
  out.textContent = 'Inspecting streams...';
  const res = await api('/api/check_subs', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({file_id: fileId, folder_id: currentFolderId})
  });
  btn.disabled = false;
  if (res.has_english) {
    out.innerHTML = `<span style="color:var(--ok)">English subtitles already present (${res.detail}). No translation needed.</span>`;
  } else if (res.error) {
    out.textContent = 'Error: ' + res.error;
  } else {
    out.innerHTML = `<span style="color:var(--warn)">No English subs found (${res.detail}). Ready for .srt translation.</span>`;
  }
}

async function processFile(fileId, includeSrt) {
  const payload = {
    file_id: fileId,
    folder_id: currentFolderId,
    target_folder: document.getElementById('targetFolder').value.trim() || 'T1.12',
    include_srt: includeSrt,
    source_lang: document.getElementById('sourceLang').value,
    target_lang: document.getElementById('targetLang').value,
    model_name: document.getElementById('whisperModel').value,
  };
  await api('/api/process', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify(payload)
  });
  refreshJobs();
}

async function refreshJobs() {
  const res = await api('/api/jobs');
  const jobs = res.jobs || [];
  if (!jobs.length) return;
  document.getElementById('jobsList').innerHTML = jobs.map(j => {
    const dl = j.srt_filename ? ` • <a href="/api/jobs/${j.id}/srt">Download ${j.srt_filename}</a>` : '';
    const web = j.target_web_url ? ` • <a href="${j.target_web_url}" target="_blank">Open ${j.target_folder}</a>` : '';
    return `<div style="padding:6px 0; border-bottom:1px solid var(--border);">
      <strong>${j.file_name}</strong> — <span class="pill ${j.status==='done'?'ok':(j.status==='error'?'err':'')}">${j.status}</span> ${j.message}${dl}${web}
    </div>`;
  }).join('');
}

init();
</script>
</body>
</html>
"""


def run_job(state: AppState, job_id: str, params: dict[str, Any]) -> None:
    def _set(status: str, message: str, **extra: Any) -> None:
        with state.lock:
            state.jobs[job_id]["status"] = status
            state.jobs[job_id]["message"] = message
            state.jobs[job_id].update(extra)

    try:
        file_id = params["file_id"]
        folder_id = params.get("folder_id", "")
        target_folder = params.get("target_folder") or "T1.12"
        include_srt = bool(params.get("include_srt", True))
        source_lang = params.get("source_lang", "auto")
        target_lang = params.get("target_lang", "en")
        model_name = validate_model_name(params.get("model_name", "small"))

        details = state.pikpak.get_file_details(file_id)
        name = str(details.get("name") or "video.mp4")
        dl_url = str(details.get("download_url") or details.get("web_content_link") or "").strip()
        _set("running", "Preparing PikPak folder...", file_name=name)

        t_folder_id = state.pikpak.ensure_folder(target_folder)
        target_web = pikpak_web_url(t_folder_id)

        if not include_srt:
            state.pikpak.copy_item(file_id, t_folder_id)
            _set("done", f"Saved video to {target_folder} (without .srt).", target_web_url=target_web)
            return

        if not dl_url:
            raise RuntimeError("Missing PikPak stream URL for this file.")

        _set("running", "Checking existing subtitles...")
        siblings = [str(i.get("name") or "") for i in state.pikpak.list_folder_all(folder_id)] if folder_id else []
        existing_srt = folder_has_matching_srt(siblings, name)
        tracks = probe_subtitle_tracks(dl_url)
        if existing_srt or any(tr.matches_language(target_lang) for tr in tracks):
            state.pikpak.copy_item(file_id, t_folder_id)
            _set(
                "done",
                f"Target subtitles already exist; copied video to {target_folder} without re-translating.",
                target_web_url=target_web,
            )
            return

        state.pikpak.copy_item(file_id, t_folder_id)
        srt_name = build_srt_filename(name)
        _set("running", f"Generating {srt_name} via {model_name}...")
        srt_text, method = generate_srt_for_source(
            dl_url,
            model_name=model_name,
            source_lang=source_lang,
            target_lang=target_lang,
            tracks=tracks,
        )
        if not srt_text.strip():
            raise RuntimeError("No speech or subtitle cues were detected.")

        srt_bytes = srt_text.encode("utf-8")
        (state.srt_dir / f"{job_id}_{srt_name}").write_bytes(srt_bytes)
        state.pikpak.upload_bytes(srt_name, srt_bytes, parent_id=t_folder_id)
        _set(
            "done",
            f"Saved to {target_folder} with {srt_name} ({method}).",
            srt_filename=srt_name,
            srt_local_path=str(state.srt_dir / f"{job_id}_{srt_name}"),
            target_web_url=target_web,
        )
    except Exception as exc:
        _set("error", str(exc))


def make_handler(state: AppState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            data = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/":
                body = HTML_PAGE.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == "/api/auth/status":
                tg_tok = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
                tg_running = bool(state.tg_proc and state.tg_proc.poll() is None)
                base_info = {
                    "cuda": has_cuda_gpu(),
                    "models": WHISPER_MODELS,
                    "source_languages": SUPPORTED_SOURCE_LANGUAGES,
                    "target_languages": SUPPORTED_TARGET_LANGUAGES,
                    "default_model": validate_model_name(os.environ.get("DEFAULT_WHISPER_MODEL", "small")),
                    "default_target_folder": os.environ.get("PIKPAK_TARGET_FOLDER", "T1.12"),
                    "telegram_configured": bool(tg_tok),
                    "telegram_running": tg_running,
                    "telegram_bot_username": state.tg_bot_username,
                }
                if not state.pikpak.token:
                    self._send_json(200, {**base_info, "signed_in": False})
                    return
                try:
                    acc = state.pikpak.account_info()
                    tg_id = state.pikpak.find_my_telegram_folder()
                    self._send_json(200, {**base_info, "signed_in": True, "account": acc, "my_telegram_id": tg_id})
                except Exception as exc:
                    self._send_json(200, {**base_info, "signed_in": False, "error": str(exc)})
                return

            if parsed.path == "/api/files":
                qs = urllib.parse.parse_qs(parsed.query)
                fid = (qs.get("folder_id") or [""])[0]
                try:
                    files = state.pikpak.list_folder_all(parent_id=fid, max_items=200)
                    self._send_json(200, {"files": files, "web_url": pikpak_web_url(fid)})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc), "files": []})
                return

            if parsed.path == "/api/jobs":
                with state.lock:
                    jobs = list(reversed(list(state.jobs.values())))
                self._send_json(200, {"jobs": jobs[:20]})
                return

            m_srt = parsed.path.startswith("/api/jobs/") and parsed.path.endswith("/srt")
            if m_srt:
                jid = parsed.path.split("/")[3]
                with state.lock:
                    job = state.jobs.get(jid)
                if not job or not job.get("srt_local_path"):
                    self.send_error(404)
                    return
                p = Path(job["srt_local_path"])
                data = p.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/x-subrip; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{job["srt_filename"]}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            self.send_error(404)

        def do_POST(self) -> None:
            try:
                body = self._read_json()
            except Exception:
                body = {}

            if self.path == "/api/auth/device/start":
                self._send_json(200, request_device_code())
                return

            if self.path == "/api/auth/device/poll":
                res = poll_device_token_once(body.get("device_code", ""))
                if res.get("status") == "authorized":
                    state.pikpak.save_token(res["access_token"])
                    self._send_json(200, {"status": "authorized"})
                else:
                    self._send_json(200, res)
                return

            if self.path == "/api/auth/logout":
                state.pikpak.clear_token()
                self._send_json(200, {"ok": True})
                return

            if self.path == "/api/ensure_folder":
                try:
                    fid = state.pikpak.ensure_folder(body.get("name") or "T1.12")
                    self._send_json(200, {"folder_id": fid})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if self.path == "/api/check_subs":
                file_id = body.get("file_id", "")
                folder_id = body.get("folder_id", "")
                try:
                    det = state.pikpak.get_file_details(file_id)
                    name = str(det.get("name") or "")
                    dl_url = str(det.get("download_url") or det.get("web_content_link") or "").strip()
                    siblings = [str(i.get("name") or "") for i in state.pikpak.list_folder_all(folder_id)] if folder_id else []
                    existing = folder_has_matching_srt(siblings, name)
                    tracks = probe_subtitle_tracks(dl_url) if dl_url else []
                    has_en = bool(existing) or any(tr.is_english for tr in tracks)
                    detail = existing or (
                        ", ".join(f"{t.lang or 'und'} ({t.codec.split()[0]})" for t in tracks)
                        if tracks
                        else "no embedded subtitle tracks"
                    )
                    self._send_json(200, {"has_english": has_en, "detail": detail})
                except Exception as exc:
                    self._send_json(200, {"has_english": False, "error": str(exc)})
                return

            if self.path == "/api/telegram/token":
                tok = (body.get("token") or "").strip()
                if not tok:
                    self._send_json(400, {"ok": False, "error": "Token is required."})
                    return
                username = ""
                if not body.get("skip_verify"):
                    try:
                        with urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/getMe", timeout=10) as r:
                            me = json.loads(r.read().decode("utf-8"))
                        if not me.get("ok"):
                            self._send_json(400, {"ok": False, "error": "Telegram rejected this token."})
                            return
                        username = str((me.get("result") or {}).get("username") or "")
                    except Exception as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                save_env_key(state.env_file, "TELEGRAM_BOT_TOKEN", tok)
                state.tg_bot_username = username
                msg = f"Saved token for @{username or 'bot'}."
                if body.get("auto_start"):
                    if state.tg_proc and state.tg_proc.poll() is None:
                        state.tg_proc.terminate()
                        state.tg_proc = None
                    state.tg_proc = subprocess.Popen(
                        [sys.executable, "-u", str(BASE_DIR / "telegram_bot.py")],
                        cwd=str(BASE_DIR),
                    )
                    msg = f"Saved & started @{username or 'bot'} (PID {state.tg_proc.pid})."
                self._send_json(200, {"ok": True, "username": username, "message": msg})
                return

            if self.path == "/api/telegram/clear":
                if state.tg_proc and state.tg_proc.poll() is None:
                    state.tg_proc.terminate()
                    state.tg_proc = None
                save_env_key(state.env_file, "TELEGRAM_BOT_TOKEN", "")
                state.tg_bot_username = ""
                self._send_json(200, {"ok": True, "message": "Removed local Telegram bot token."})
                return

            if self.path == "/api/telegram/toggle":
                if state.tg_proc and state.tg_proc.poll() is None:
                    state.tg_proc.terminate()
                    state.tg_proc = None
                    self._send_json(200, {"ok": True, "running": False, "message": "Telegram bot stopped."})
                    return
                if not os.environ.get("TELEGRAM_BOT_TOKEN", "").strip():
                    self._send_json(400, {"ok": False, "error": "Save a TELEGRAM_BOT_TOKEN first."})
                    return
                state.tg_proc = subprocess.Popen(
                    [sys.executable, "-u", str(BASE_DIR / "telegram_bot.py")],
                    cwd=str(BASE_DIR),
                )
                self._send_json(200, {"ok": True, "running": True, "message": f"Telegram bot started (PID {state.tg_proc.pid})."})
                return

            if self.path == "/api/process":
                job_id = uuid.uuid4().hex[:10]
                target_folder = (body.get("target_folder") or "T1.12").strip()
                with state.lock:
                    state.jobs[job_id] = {
                        "id": job_id,
                        "file_name": body.get("file_id", "video"),
                        "target_folder": target_folder,
                        "status": "queued",
                        "message": "Queued...",
                    }
                threading.Thread(target=run_job, args=(state, job_id, body), daemon=True).start()
                self._send_json(200, {"job_id": job_id})
                return

            self.send_error(404)

    return Handler


def main() -> None:
    load_env_file(BASE_DIR / ".env")
    parser = argparse.ArgumentParser(description="PikPak Subtitle Translator Web UI")
    parser.add_argument("--host", default=os.environ.get("WEB_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("WEB_PORT", "8765")))
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    state = AppState(token_file=BASE_DIR / ".pikpak_token", srt_dir=BASE_DIR / "data" / "srt")
    server = ThreadingHTTPServer((args.host, args.port), make_handler(state))
    url = f"http://{args.host}:{args.port}"
    print(f"PikPak Subtitle Translator Web UI running at {url}")
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()