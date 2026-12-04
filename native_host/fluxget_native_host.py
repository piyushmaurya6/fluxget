"""Windows Chrome/Edge Native Messaging host for FluxGet."""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

if sys.platform == "win32":
    import msvcrt

    msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
    msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 17890
MAX_MESSAGE_BYTES = 16 * 1024 * 1024


def _get_config_path() -> Path:
    override = os.environ.get("FLUXGET_DATA_DIR")
    if override:
        return Path(override) / "config.json"
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        return Path(local_app) / "FluxGet" / "config.json"
    return Path.home() / ".fluxget" / "config.json"


def _load_connection_info() -> Tuple[str, int, str]:
    cfg_path = _get_config_path()
    host = DEFAULT_HOST
    port = DEFAULT_PORT
    token = ""
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            raw_host = str(raw.get("host") or DEFAULT_HOST).strip()
            host = "127.0.0.1" if raw_host in ("0.0.0.0", "::") else raw_host
            port = int(raw.get("port") or DEFAULT_PORT)
            token = str(raw.get("api_token") or "")
        except Exception:
            pass
    return host, port, token


def _http_request(
    method: str,
    url: str,
    token: str = "",
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 10.0,
) -> Tuple[int, Dict[str, Any]]:
    headers: Dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["X-FluxGet-Token"] = token
    data: Optional[bytes] = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(body) if body else {}
            return int(resp.status), parsed if isinstance(parsed, dict) else {"data": parsed}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body) if body else {}
        except Exception:
            parsed = {"detail": body or str(exc)}
        return int(exc.code), parsed if isinstance(parsed, dict) else {"detail": str(parsed)}


def _is_daemon_alive(base_url: str) -> bool:
    try:
        status, _ = _http_request("GET", f"{base_url}/api/health", timeout=1.5)
        return status == 200
    except Exception:
        return False


def _ensure_daemon_running() -> Tuple[str, int, str]:
    host, port, token = _load_connection_info()
    base_url = f"http://{host}:{port}"
    if _is_daemon_alive(base_url):
        return base_url, port, token

    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        app_exe = exe_dir / "FluxGet.exe"
        if not app_exe.is_file():
            raise RuntimeError(f"FluxGet executable not found: {app_exe}")
        cmd = [str(app_exe), "--minimized", "--host", host, "--port", str(port)]
        cwd = str(exe_dir)
    else:
        run_script = Path(__file__).resolve().parent.parent / "run_fluxget.py"
        if not run_script.is_file():
            raise RuntimeError(f"FluxGet launcher not found: {run_script}")
        cmd = [sys.executable, str(run_script), "--daemon", "--host", host, "--port", str(port)]
        cwd = str(run_script.parent)

    popen_kwargs: Dict[str, Any] = {
        "cwd": cwd,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        )
    else:
        popen_kwargs["start_new_session"] = True

    subprocess.Popen(cmd, **popen_kwargs)

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if _is_daemon_alive(base_url):
            host, port, token = _load_connection_info()
            return f"http://{host}:{port}", port, token
        time.sleep(0.2)

    raise RuntimeError("Timed out waiting for FluxGet daemon to start")


def _read_exact(stream: Any, count: int) -> Optional[bytes]:
    chunks = []
    remaining = count
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_native_message() -> Optional[Dict[str, Any]]:
    raw_len = _read_exact(sys.stdin.buffer, 4)
    if not raw_len:
        return None
    msg_len = struct.unpack("<I", raw_len)[0]
    if msg_len == 0 or msg_len > MAX_MESSAGE_BYTES:
        raise ValueError(f"Invalid native message length: {msg_len}")
    raw_body = _read_exact(sys.stdin.buffer, msg_len)
    if raw_body is None:
        return None
    data = json.loads(raw_body.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Native message payload must be a JSON object")
    return data


def write_native_message(payload: Dict[str, Any]) -> None:
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    sys.stdout.buffer.write(struct.pack("<I", len(encoded)) + encoded)
    sys.stdout.buffer.flush()


def _extract_payload(msg: Dict[str, Any]) -> Dict[str, Any]:
    for key in ("payload", "data"):
        nested = msg.get(key)
        if isinstance(nested, dict):
            return dict(nested)
    return {k: v for k, v in msg.items() if k not in ("action", "type", "request_id", "reqId")}


def dispatch_action(msg: Dict[str, Any]) -> Dict[str, Any]:
    action = str(msg.get("action") or msg.get("type") or "").strip()
    req_id = msg.get("reqId") if msg.get("reqId") is not None else msg.get("request_id")
    has_req_id_camel = "reqId" in msg
    payload = _extract_payload(msg)

    base_url, port, token = _ensure_daemon_running()

    def _finish(resp: Dict[str, Any]) -> Dict[str, Any]:
        if req_id is not None:
            if has_req_id_camel or "reqId" in msg:
                resp["reqId"] = req_id
            if "request_id" in msg:
                resp["request_id"] = req_id
        return resp

    if action in ("ping", "health"):
        status, data = _http_request("GET", f"{base_url}/api/health", token=token)
        if status >= 400:
            return _finish({"ok": False, "action": action, "status": status, "error": data.get("detail", "Health check failed")})
        return _finish({"ok": True, "action": action, "port": port, **data})

    if action == "get_status":
        status, data = _http_request("GET", f"{base_url}/api/stats", token=token)
        if status >= 400:
            return _finish({"ok": False, "action": action, "status": status, "error": data.get("detail", "Status request failed")})
        return _finish({"ok": True, "action": action, "port": port, "stats": data, "refresh_mode": data.get("refresh_mode")})

    if action == "get_settings":
        status, data = _http_request("GET", f"{base_url}/api/settings", token=token)
        if status >= 400:
            return _finish({"ok": False, "action": action, "status": status, "error": data.get("detail", "Settings request failed")})
        return _finish({"ok": True, "action": action, "port": port, **data})

    if action in ("intercept_download", "add_download"):
        req_payload = dict(payload)
        if action == "intercept_download":
            req_payload.setdefault("source", "browser_intercept")
            req_payload.setdefault("confirm_dialog", True)
        status, data = _http_request("POST", f"{base_url}/api/downloads", token=token, payload=req_payload)
        if status >= 400:
            return _finish({"ok": False, "accepted": False, "action": action, "status": status, "error": data.get("detail", "Download creation failed")})
        return _finish({"ok": True, "accepted": True, "action": action, **data})

    if action == "list_downloads":
        status, data = _http_request("GET", f"{base_url}/api/downloads", token=token)
        if status >= 400:
            return _finish({"ok": False, "action": action, "status": status, "error": data.get("detail", "Failed to list downloads")})
        return _finish({"ok": True, "action": action, **data})

    if action == "pause_download":
        dl_id = str(payload.get("download_id") or payload.get("id") or "").strip()
        status, data = _http_request("POST", f"{base_url}/api/downloads/{dl_id}/pause", token=token, payload={})
        if status >= 400:
            return _finish({"ok": False, "action": action, "status": status, "error": data.get("detail", "Pause failed")})
        return _finish({"ok": True, "action": action, **data})

    if action == "resume_download":
        dl_id = str(payload.get("download_id") or payload.get("id") or "").strip()
        status, data = _http_request("POST", f"{base_url}/api/downloads/{dl_id}/resume", token=token, payload={})
        if status >= 400:
            return _finish({"ok": False, "action": action, "status": status, "error": data.get("detail", "Resume failed")})
        return _finish({"ok": True, "action": action, **data})

    if action == "pause_all":
        status, data = _http_request("POST", f"{base_url}/api/downloads/pause-all", token=token, payload={})
        if status >= 400:
            return _finish({"ok": False, "action": action, "status": status, "error": data.get("detail", "Pause all failed")})
        return _finish({"ok": True, "action": action, **data})

    if action == "open_file":
        dl_id = str(payload.get("download_id") or payload.get("id") or "").strip()
        status, data = _http_request("POST", f"{base_url}/api/native/open-file", token=token, payload={"download_id": dl_id})
        if status >= 400:
            return _finish({"ok": False, "action": action, "status": status, "error": data.get("detail", "Open file failed")})
        return _finish({"ok": True, "action": action, **data})

    if action == "show_in_folder":
        dl_id = str(payload.get("download_id") or payload.get("id") or "").strip()
        status, data = _http_request("POST", f"{base_url}/api/native/show-in-folder", token=token, payload={"download_id": dl_id})
        if status >= 400:
            return _finish({"ok": False, "action": action, "status": status, "error": data.get("detail", "Show in folder failed")})
        return _finish({"ok": True, "action": action, **data})

    if action == "show_window":
        status, data = _http_request("POST", f"{base_url}/api/window/show", token=token, payload={})
        if status >= 400:
            return _finish({"ok": False, "action": action, "status": status, "error": data.get("detail", "Show window failed")})
        return _finish({"ok": True, "action": action, **data})

    if action in ("batch_links", "batch_downloads"):
        batch_payload = payload
        if "items" not in batch_payload and "links" not in batch_payload and "downloads" not in batch_payload:
            batch_payload = {"items": msg.get("items") or msg.get("links") or []}
        status, data = _http_request("POST", f"{base_url}/api/downloads/batch", token=token, payload=batch_payload)
        if status >= 400:
            return _finish({"ok": False, "action": action, "status": status, "error": data.get("detail", "Batch download failed")})
        return _finish({"ok": True, "action": action, **data})

    if action == "inspect_media":
        status, data = _http_request("POST", f"{base_url}/api/media/inspect", token=token, payload=payload, timeout=20.0)
        if status >= 400:
            return _finish({"ok": False, "action": action, "status": status, "error": data.get("detail", "Media inspection failed")})
        return _finish({"ok": True, "action": action, **data})

    if action == "get_refresh_mode":
        status, data = _http_request("GET", f"{base_url}/api/refresh-mode", token=token)
        if status >= 400:
            return _finish({"ok": False, "action": action, "status": status, "error": data.get("detail", "Failed to get refresh mode")})
        return _finish({"ok": True, "action": action, **data})

    if action in ("refresh_url_captured", "refresh_url"):
        download_id = str(payload.get("download_id") or "").strip()
        if not download_id:
            st_mode, mode_data = _http_request("GET", f"{base_url}/api/refresh-mode", token=token)
            if st_mode < 400 and isinstance(mode_data.get("refresh_mode"), dict):
                download_id = str(mode_data["refresh_mode"].get("download_id") or "").strip()
        if not download_id:
            return _finish({"ok": False, "action": action, "error": "No download_id provided or armed in refresh mode"})

        refresh_body = {
            "new_url": payload.get("new_url") or payload.get("url") or "",
            "cookies": payload.get("cookies") or payload.get("cookie") or "",
            "headers": payload.get("headers"),
            "user_agent": payload.get("user_agent") or "",
            "referer": payload.get("referer") or "",
        }
        status, data = _http_request(
            "POST",
            f"{base_url}/api/downloads/{download_id}/refresh-url",
            token=token,
            payload=refresh_body,
        )
        if status >= 400:
            return _finish({"ok": False, "action": action, "status": status, "error": data.get("detail", "Refresh URL failed")})
        return _finish({"ok": True, "action": action, **data})

    return _finish({"ok": False, "action": action, "error": f"Unknown action: {action}"})


def main() -> int:
    while True:
        try:
            msg = read_native_message()
            if msg is None:
                break
        except Exception as exc:
            write_native_message({"ok": False, "error": f"Failed to read message: {exc}"})
            break

        try:
            reply = dispatch_action(msg)
        except Exception as exc:
            reply = {"ok": False, "error": str(exc)}
            if "reqId" in msg:
                reply["reqId"] = msg["reqId"]
            if "request_id" in msg:
                reply["request_id"] = msg["request_id"]
        write_native_message(reply)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
