"""A0 助手面板的本地只读服务。

只绑 127.0.0.1，不开局域网；只读 bus/assistant.json + assistant-config.json，
不接收外部输入，不调用模型。面板关闭就是进程退出。
"""
from __future__ import annotations

import argparse
import json
import os
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse


HERE = Path(__file__).resolve().parent
BUS = HERE / "bus"
UI_DIR = HERE / "assistant_ui"
STATE = BUS / "assistant.json"
CONFIG = BUS / "assistant-config.json"
PID_FILE = BUS / "assistant-panel.pid"

DEFAULT_CONFIG: dict = {
    "enabled": False,
    "panel": False,
    "overlay": {"shop": False, "routes": False, "placement": False, "unknown": False},
    "features": {},
    "port": 8765,
}

MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
}


def _read_json(path: Path, fallback):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return fallback


def _cfg() -> dict:
    raw = _read_json(CONFIG, {})
    out = json.loads(json.dumps(DEFAULT_CONFIG, ensure_ascii=False))
    if isinstance(raw, dict):
        out.update({k: v for k, v in raw.items() if k not in ("overlay", "features")})
        for key in ("overlay", "features"):
            if isinstance(raw.get(key), dict):
                out[key].update(raw[key])
    out["enabled"] = bool(out.get("enabled"))
    out["panel"] = bool(out.get("panel"))
    try:
        out["port"] = int(out.get("port") or 8765)
    except Exception:
        out["port"] = 8765
    return out


def build_payload(port: int) -> dict:
    cfg = _cfg()
    state = _read_json(STATE, None)
    if not isinstance(state, dict):
        state = {
            "version": "A0",
            "at": None,
            "status": "no-data",
            "match": {
                "phase": "unknown",
                "phaseLabel": "未知",
                "round": None,
                "roundConfidence": "unknown",
                "live": False,
                "snapshotAt": None,
                "snapshotAgeSec": None,
                "setup": None,
                "covenants": [],
            },
            "economy": {"available": False, "note": "A1 接入"},
            "field": {"available": False, "note": "A2 接入"},
            "enemies": {"available": False, "note": "A3 接入", "lastBattle": None},
            "lineup": {"available": False, "note": "A1 接入"},
            "history": [],
            "events": [],
            "notes": ["助手模式还没有生成 assistant.json。"],
        }

    # 配置以当前文件为准，避免面板状态和总开关打架。
    state["config"] = cfg
    state["enabled"] = bool(cfg.get("enabled"))
    state["panel"] = bool(cfg.get("panel"))
    if not cfg.get("enabled"):
        state["status"] = "off"
    state.setdefault("version", "A0")
    state["server"] = {
        "ok": True,
        "at": int(time.time() * 1000),
        "port": port,
        "pid": os.getpid(),
        "ui": "A0",
    }
    return state


class Handler(BaseHTTPRequestHandler):
    server_version = "pat-assistant-a0"
    sys_version = ""

    def log_message(self, fmt: str, *args) -> None:
        return

    def _send(self, body: bytes, content_type: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("content-type", content_type)
        self.send_header("cache-control", "no-store")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, value, status: int = 200) -> None:
        self._send(
            json.dumps(value, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
            status,
        )

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/health":
            state = _read_json(STATE, {})
            self._json({
                "ok": True,
                "at": int(time.time() * 1000),
                "port": self.server.server_port,
                "pid": os.getpid(),
                "hasState": isinstance(state, dict) and bool(state.get("at")),
            })
            return
        if path == "/api/state":
            self._json(build_payload(self.server.server_port))
            return
        if path == "/api/config":
            self._json(_cfg())
            return
        if path in ("", "/"):
            path = "/index.html"
        if path == "/favicon.ico":
            self._send(b"", "image/x-icon", 204)
            return
        # 只允许访问 assistant_ui 目录里的文件，防止 ../ 穿越。
        try:
            target = (UI_DIR / path.lstrip("/")).resolve()
            target.relative_to(UI_DIR.resolve())
        except Exception:
            self._json({"ok": False, "error": "not-found"}, 404)
            return
        if not target.is_file():
            self._json({"ok": False, "error": "not-found"}, 404)
            return
        try:
            body = target.read_bytes()
        except Exception:
            self._json({"ok": False, "error": "read-failed"}, 500)
            return
        self._send(body, MIME.get(target.suffix.lower(), "application/octet-stream"))


def main() -> int:
    ap = argparse.ArgumentParser(description="A0 助手面板本地服务")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--open", action="store_true", help="启动后打开浏览器")
    args = ap.parse_args()

    if not (UI_DIR / "index.html").exists():
        print(f"[panel] 缺少前端文件: {UI_DIR / 'index.html'}", flush=True)
        return 1

    port = max(1024, min(65535, int(args.port)))
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError as error:
        print(f"[panel] 端口 {port} 启动失败: {error}", flush=True)
        return 1
    server.daemon_threads = True
    url = f"http://127.0.0.1:{port}/"
    print(f"[panel] {url} (pid={os.getpid()})", flush=True)
    try:
        PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    except Exception:
        pass
    if args.open:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        try:
            PID_FILE.unlink(missing_ok=True)
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
