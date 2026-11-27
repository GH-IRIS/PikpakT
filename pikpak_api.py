"""Standalone PikPak OAuth Device Flow, MCP + Drive REST client, and OSS uploader."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import formatdate
from pathlib import Path
from typing import Any

PIKPAK_MCP_URL = "https://pikpak.ai/mcp"
PIKPAK_DRIVE_API = "https://api-drive.mypikpak.com/drive/v1"
PIKPAK_CLIENT_ID = "YUMx5nI8ZU8Ap8pm"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def _format_bytes(size_val: Any) -> str:
    try:
        num = int(size_val)
    except (TypeError, ValueError):
        return str(size_val or "-")
    if num <= 0:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024 or unit == "TB":
            return f"{num:.2f} {unit}" if unit != "B" else f"{num} B"
        num /= 1024
    return f"{num:.2f} TB"


def _jwt_claims(token: str) -> dict[str, Any]:
    parts = (token or "").split(".")
    if len(parts) != 3:
        return {}
    try:
        pad = parts[1] + "=" * (-len(parts[1]) % 4)
        return json.loads(base64.urlsafe_b64decode(pad).decode("utf-8", errors="replace"))
    except Exception:
        return {}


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
    """Start PikPak OAuth 2.0 Device Authorization Flow (browser / QR login)."""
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
        data = json.loads(resp.read().decode("utf-8"))
    if not data.get("verification_uri_complete") and data.get("verification_url"):
        data["verification_uri_complete"] = data["verification_url"]
    return data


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
    """PikPak Drive & MCP client with automatic REST fallback."""

    def __init__(self, token: str = "", token_file: str | Path = "") -> None:
        self._explicit_token = token.strip()
        self.token_file = Path(token_file) if token_file else None
        self.session_id: str | None = None
        self._prefer_rest: bool = False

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
        self._prefer_rest = False

    def clear_token(self) -> None:
        self._explicit_token = ""
        self.session_id = None
        self._prefer_rest = False
        if self.token_file and self.token_file.exists():
            self.token_file.unlink(missing_ok=True)

    def _rest_json(self, path: str, method: str = "GET", payload: dict[str, Any] | None = None) -> dict[str, Any]:
        tok = self.token
        if not tok:
            raise RuntimeError("Not signed in to PikPak.")
        url = path if path.startswith("http") else f"{PIKPAK_DRIVE_API}{path}"
        headers = {
            "Authorization": f"Bearer {tok}",
            "User-Agent": DEFAULT_UA,
        }
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            detail = err.read().decode("utf-8", errors="replace")[:250]
            raise RuntimeError(f"PikPak API HTTP {err.code}: {detail}") from err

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

    def _call_mcp(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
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

    def _run_with_fallback(self, mcp_fn, rest_fn):
        if not self._prefer_rest:
            try:
                return mcp_fn()
            except Exception:
                self._prefer_rest = True
        return rest_fn()

    def account_info(self) -> dict[str, Any]:
        def _mcp():
            res = self._call_mcp("account_info", {})
            return res if isinstance(res, dict) else {"raw": str(res)}

        def _rest():
            about = self._rest_json("/about")
            quota = about.get("quota") or {}
            claims = _jwt_claims(self.token)
            return {
                "user_id": claims.get("sub", ""),
                "name": claims.get("sub") or "PikPak User",
                "email": "",
                "storage": {
                    "used": _format_bytes(quota.get("usage", 0)),
                    "total": _format_bytes(quota.get("limit", 0)),
                },
            }

        return self._run_with_fallback(_mcp, _rest)

    def list_folder(self, parent_id: str = "", limit: int = 100, page_token: str = "") -> dict[str, Any]:
        def _mcp():
            args: dict[str, Any] = {"limit": limit}
            if parent_id:
                args["parent_id"] = parent_id
            if page_token:
                args["token"] = page_token
            res = self._call_mcp("ls", args)
            return res if isinstance(res, dict) else {"files": []}

        def _rest():
            qs = {
                "parent_id": parent_id,
                "limit": str(limit),
                "filters": json.dumps({"trashed": {"eq": False}}),
            }
            if page_token:
                qs["page_token"] = page_token
            raw = self._rest_json(f"/files?{urllib.parse.urlencode(qs)}")
            norm_files = []
            for it in raw.get("files") or []:
                is_dir = it.get("kind") == "drive#folder"
                norm_files.append(
                    {
                        **it,
                        "kind": "folder" if is_dir else "file",
                        "size": "-" if is_dir else _format_bytes(it.get("size", 0)),
                    }
                )
            return {"files": norm_files, "next_page_token": raw.get("next_page_token", "")}

        return self._run_with_fallback(_mcp, _rest)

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

        def _mcp():
            args: dict[str, Any] = {"name": name}
            if parent_id:
                args["parent"] = parent_id
            res = self._call_mcp("mkdir", args)
            if isinstance(res, dict):
                fid = str(res.get("id") or (res.get("file") or {}).get("id") or "")
                if fid:
                    return fid
            return ""

        def _rest():
            res = self._rest_json(
                "/files",
                method="POST",
                payload={"kind": "drive#folder", "name": name, "parent_id": parent_id},
            )
            return str((res.get("file") or res).get("id") or "")

        fid = self._run_with_fallback(_mcp, _rest)
        if fid:
            return fid
        created = self.find_folder(name, parent_id=parent_id)
        if created:
            return str(created["id"])
        raise RuntimeError(f"Could not find or create PikPak folder '{name}'.")

    def get_file_details(self, file_id: str) -> dict[str, Any]:
        def _mcp():
            dl = self._call_mcp("get", {"id": file_id, "url_type": "download"})
            raw = self._call_mcp("get", {"id": file_id, "raw": True})
            out: dict[str, Any] = {}
            if isinstance(raw, dict):
                out.update(raw)
            if isinstance(dl, dict):
                out.update(dl)
            return out

        def _rest():
            info = self._rest_json(f"/files/{urllib.parse.quote(file_id)}")
            links = info.get("links") or {}
            stream_url = ""
            if isinstance(links.get("application/octet-stream"), dict):
                stream_url = str(links["application/octet-stream"].get("url") or "")
            if not stream_url:
                stream_url = str(info.get("web_content_link") or "")
            if not stream_url and info.get("medias"):
                stream_url = str(((info["medias"][0] or {}).get("link") or {}).get("url") or "")
            if stream_url:
                info["download_url"] = stream_url
            return info

        return self._run_with_fallback(_mcp, _rest)

    def copy_item(self, item_id: str, target_parent_id: str) -> Any:
        return self._run_with_fallback(
            lambda: self._call_mcp("cp", {"id": item_id, "target": target_parent_id}),
            lambda: self._rest_json(
                "/files:batchCopy",
                method="POST",
                payload={"ids": [item_id], "to": {"parent_id": target_parent_id}},
            ),
        )

    def add_link(self, url: str, parent_id: str = "") -> Any:
        def _mcp():
            args: dict[str, Any] = {"url": url}
            if parent_id:
                args["parent"] = parent_id
            return self._call_mcp("add_link", args)

        def _rest():
            return self._rest_json(
                "/files",
                method="POST",
                payload={
                    "kind": "drive#file",
                    "upload_type": "UPLOAD_TYPE_URL",
                    "url": {"url": url},
                    "parent_id": parent_id,
                },
            )

        return self._run_with_fallback(_mcp, _rest)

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
            f"{PIKPAK_DRIVE_API}/files",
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