"""Standalone PikPak OAuth Device Flow, MCP Drive client, and OSS uploader."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request
from email.utils import formatdate
from pathlib import Path
from typing import Any

PIKPAK_MCP_URL = "https://pikpak.ai/mcp"
PIKPAK_CLIENT_ID = "ald7wCTsXvAC9M3F"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def parse_mcp_tool_text(response_json: dict[str, Any]) -> Any:
    """Parse JSON-RPC `tools/call` text content safely."""
    if response_json.get("error"):
        raise RuntimeError(f"PikPak MCP error: {response_json['error']}")
    content = (response_json.get("result") or {}).get("content") or []
    if not content:
        return response_json.get("result")
    text = content[0].get("text", "")
    if not text:
        return response_json.get("result")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def pikpak_web_url(folder_id: str = "") -> str:
    fid = (folder_id or "").strip()
    return f"https://mypikpak.com/drive/all/{fid}" if fid else "https://mypikpak.com/drive/all"


def request_device_code() -> dict[str, Any]:
    """Start PikPak OAuth 2.0 Device Authorization Flow."""
    req = urllib.request.Request(
        "https://user.mypikpak.com/v1/auth/device/code",
        data=json.dumps(
            {
                "client_id": PIKPAK_CLIENT_ID,
                "scope": "openid files:read files:write files:manage cloud_download",
            }
        ).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": DEFAULT_UA},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def poll_device_token_once(device_code: str) -> dict[str, Any]:
    """Single non-blocking poll of PikPak's OAuth device token endpoint."""
    req = urllib.request.Request(
        "https://user.mypikpak.com/v1/auth/token",
        data=json.dumps(
            {
                "client_id": PIKPAK_CLIENT_ID,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "device_code": device_code,
            }
        ).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": DEFAULT_UA},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data.get("access_token"):
                return {"status": "authorized", "access_token": str(data["access_token"])}
            return {"status": "pending"}
    except urllib.error.HTTPError as err:
        body = err.read().decode("utf-8", errors="replace")
        if "authorization_pending" in body or "slow_down" in body:
            return {"status": "pending"}
        return {"status": "error", "error": body[:200]}


def poll_device_token(device_code: str, expires_in: int = 300, interval: int = 3) -> str | None:
    """Blocking poll until authorized or expired."""
    deadline = time.time() + min(expires_in, 240)
    step = max(2, interval)
    while time.time() < deadline:
        time.sleep(step)
        res = poll_device_token_once(device_code)
        if res["status"] == "authorized":
            return res["access_token"]
        if res["status"] == "error":
            return None
    return None


class PikPakClient:
    """PikPak Drive & MCP client bound to a user token or token file."""

    def __init__(self, token: str = "", token_file: str | Path = "") -> None:
        self._explicit_token = token.strip()
        self.token_file = Path(token_file) if token_file else None
        self.session_id: str | None = None

    @property
    def token(self) -> str:
        if self._explicit_token:
            return self._explicit_token
        if self.token_file and self.token_file.exists():
            return self.token_file.read_text(encoding="utf-8").strip()
        return ""

    def save_token(self, new_token: str) -> None:
        clean = new_token.strip()
        self._explicit_token = clean
        if self.token_file:
            self.token_file.parent.mkdir(parents=True, exist_ok=True)
            self.token_file.write_text(clean, encoding="utf-8")
        self.session_id = None

    def clear_token(self) -> None:
        self._explicit_token = ""
        self.session_id = None
        if self.token_file and self.token_file.exists():
            self.token_file.unlink(missing_ok=True)

    def _rpc(self, method: str, params: dict[str, Any], include_sid: bool = True) -> dict[str, Any]:
        tok = self.token
        if not tok:
            raise RuntimeError("Not signed in to PikPak.")
        headers = {
            "Authorization": f"Bearer {tok}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": DEFAULT_UA,
        }
        if include_sid and self.session_id:
            headers["mcp-session-id"] = self.session_id

        body = json.dumps(
            {"jsonrpc": "2.0", "id": int(time.time() * 1000), "method": method, "params": params}
        ).encode("utf-8")
        req = urllib.request.Request(PIKPAK_MCP_URL, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=20) as resp:
            sid = resp.headers.get("mcp-session-id")
            if sid:
                self.session_id = sid
            return json.loads(resp.read().decode("utf-8"))

    def initialize(self) -> None:
        self.session_id = None
        self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "pikpak-srt", "version": "1.0.0"},
            },
            include_sid=False,
        )

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        if not self.session_id:
            self.initialize()
        for attempt in range(2):
            try:
                res = self._rpc("tools/call", {"name": name, "arguments": arguments or {}})
                return parse_mcp_tool_text(res)
            except urllib.error.HTTPError as err:
                if err.code in (400, 401) and attempt == 0:
                    self.initialize()
                    continue
                detail = err.read().decode("utf-8", errors="replace")[:250]
                raise RuntimeError(f"PikPak HTTP {err.code}: {detail}") from err

    def account_info(self) -> dict[str, Any]:
        res = self.call_tool("account_info", {})
        return res if isinstance(res, dict) else {"raw": str(res)}

    def list_folder(self, parent_id: str = "", limit: int = 100, page_token: str = "") -> dict[str, Any]:
        args: dict[str, Any] = {"limit": limit}
        if parent_id:
            args["parent_id"] = parent_id
        if page_token:
            args["token"] = page_token
        res = self.call_tool("ls", args)
        return res if isinstance(res, dict) else {"files": []}

    def list_folder_all(self, parent_id: str = "", max_items: int = 300) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        token = ""
        while len(items) < max_items:
            res = self.list_folder(parent_id=parent_id, limit=100, page_token=token)
            batch = res.get("files") or []
            items.extend(batch)
            token = res.get("next_page_token") or ""
            if not token or not batch:
                break
        return items[:max_items]

    def find_folder(self, name: str, parent_id: str = "") -> dict[str, Any] | None:
        target = name.strip().lower()
        for it in self.list_folder_all(parent_id=parent_id, max_items=200):
            if it.get("kind") == "folder" and str(it.get("name") or "").strip().lower() == target:
                return it
        return None

    def find_my_telegram_folder(self) -> str:
        found = self.find_folder("My Telegram", parent_id="")
        return str(found["id"]) if found else ""

    def ensure_folder(self, name: str, parent_id: str = "") -> str:
        existing = self.find_folder(name, parent_id=parent_id)
        if existing:
            return str(existing["id"])
        args: dict[str, Any] = {"name": name}
        if parent_id:
            args["parent"] = parent_id
        res = self.call_tool("mkdir", args)
        if isinstance(res, dict):
            fid = str(res.get("id") or (res.get("file") or {}).get("id") or "")
            if fid:
                return fid
        created = self.find_folder(name, parent_id=parent_id)
        if created:
            return str(created["id"])
        raise RuntimeError(f"Could not find or create PikPak folder '{name}'.")

    def get_file_details(self, file_id: str) -> dict[str, Any]:
        dl = self.call_tool("get", {"id": file_id, "url_type": "download"})
        raw = self.call_tool("get", {"id": file_id, "raw": True})
        out: dict[str, Any] = {}
        if isinstance(raw, dict):
            out.update(raw)
        if isinstance(dl, dict):
            out.update(dl)
        return out

    def copy_item(self, item_id: str, target_parent_id: str) -> Any:
        return self.call_tool("cp", {"id": item_id, "target": target_parent_id})

    def add_link(self, url: str, parent_id: str = "") -> Any:
        args: dict[str, Any] = {"url": url}
        if parent_id:
            args["parent"] = parent_id
        return self.call_tool("add_link", args)

    def upload_bytes(
        self,
        filename: str,
        content: bytes,
        parent_id: str = "",
        content_type: str = "application/x-subrip",
    ) -> dict[str, Any]:
        """Upload a file directly into PikPak Drive via Aliyun OSS resumable upload."""
        tok = self.token
        if not tok:
            raise RuntimeError("Not signed in to PikPak.")
        gcid = hashlib.sha1(content).hexdigest().upper()
        init_req = urllib.request.Request(
            "https://api-drive.mypikpak.com/drive/v1/files",
            data=json.dumps(
                {
                    "kind": "drive#file",
                    "name": filename,
                    "size": len(content),
                    "hash": gcid,
                    "upload_type": "UPLOAD_TYPE_RESUMABLE",
                    "parent_id": parent_id,
                }
            ).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {tok}",
                "Content-Type": "application/json",
                "User-Agent": DEFAULT_UA,
            },
            method="POST",
        )
        with urllib.request.urlopen(init_req, timeout=20) as resp:
            init_data = json.loads(resp.read().decode("utf-8"))

        file_info = init_data.get("file") or {}
        params = (init_data.get("resumable") or {}).get("params") or {}
        if params:
            bucket = params["bucket"]
            endpoint = params["endpoint"]
            key = params["key"]
            ak = params["access_key_id"]
            sk = params["access_key_secret"]
            sts = params["security_token"]
            date_str = formatdate(usegmt=True)
            canonical = f"PUT\n\n{content_type}\n{date_str}\nx-oss-security-token:{sts}\n/{bucket}/{key}"
            sig = base64.b64encode(
                hmac.new(sk.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha1).digest()
            ).decode("ascii")
            put_req = urllib.request.Request(
                f"https://{bucket}.{endpoint}/{key}",
                data=content,
                headers={
                    "Date": date_str,
                    "Content-Type": content_type,
                    "x-oss-security-token": sts,
                    "Authorization": f"OSS {ak}:{sig}",
                },
                method="PUT",
            )
            with urllib.request.urlopen(put_req, timeout=30) as put_resp:
                if put_resp.status not in (200, 201, 204):
                    raise RuntimeError(f"PikPak OSS upload failed: HTTP {put_resp.status}")
        return file_info