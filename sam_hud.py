"""
Sam's HUD: a tiny local web server that serves ui/sam_hud.html plus live JSON,
and a launcher that pops the page up as a full-screen app window (Edge/Chrome).
"""

import json
import os
import shutil
import subprocess
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

UI_DIR = Path(__file__).parent / "ui"
PROFILE_DIR = Path(__file__).parent / ".sam_ui_profile"


class HudState:
    """Everything the screen shows that isn't a live feed: status + conversation."""

    def __init__(self, model: str, voice: str):
        self.lock = threading.Lock()
        self.status = "IDLE"
        self.chat: list[dict] = []
        self._next_id = 1
        self.model, self.voice = model, voice
        self.last_activity = time.time()

    def set_status(self, s: str):
        with self.lock:
            self.status = s

    def add(self, who: str, text: str) -> int:
        with self.lock:
            mid = self._next_id
            self._next_id += 1
            self.chat.append({"id": mid, "who": who, "text": text})
            self.chat = self.chat[-12:]
            self.last_activity = time.time()
            return mid

    def append(self, mid: int, text: str):
        with self.lock:
            for m in self.chat:
                if m["id"] == mid:
                    m["text"] = (m["text"] + " " + text).strip()
            self.last_activity = time.time()

    def to_dict(self) -> dict:
        with self.lock:
            return {"status": self.status, "chat": list(self.chat), "model": self.model, "voice": self.voice}


class HudWindow:
    """Opens/closes the HUD as its own chromeless browser window."""

    def __init__(self, url: str):
        self.url = url
        self.proc: subprocess.Popen | None = None
        self.browser = self._find_browser()

    @staticmethod
    def _find_browser() -> str | None:
        candidates = [
            Path(os.environ.get("ProgramFiles(x86)", "")) / "Microsoft/Edge/Application/msedge.exe",
            Path(os.environ.get("ProgramFiles", "")) / "Microsoft/Edge/Application/msedge.exe",
            Path(os.environ.get("ProgramFiles", "")) / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
        ]
        for c in candidates:
            if c.exists():
                return str(c)
        return shutil.which("msedge") or shutil.which("chrome")

    @property
    def visible(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def show(self):
        if self.visible:
            return
        if not self.browser:
            print(f"[hud] No Edge/Chrome found - open {self.url} in a browser.")
            return
        self.proc = subprocess.Popen([
            self.browser, f"--app={self.url}", f"--user-data-dir={PROFILE_DIR}",
            "--start-fullscreen", "--no-first-run", "--no-default-browser-check",
            "--disable-features=Translate,msEdgeSidebarV2", "--autoplay-policy=no-user-gesture-required",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def hide(self):
        if self.visible:
            subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.proc = None


class HudServer:
    def __init__(self, state: HudState, context, port: int = 8765):
        self.state, self.context = state, context
        self.url = f"http://127.0.0.1:{port}/sam_hud.html"
        self.window = HudWindow(self.url)
        hud = self

        class Handler(SimpleHTTPRequestHandler):
            def __init__(self, *a, **kw):
                super().__init__(*a, directory=str(UI_DIR), **kw)

            def log_message(self, *a):
                pass

            def _json(self, obj):
                body = json.dumps(obj, default=str).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path.startswith("/api/state"):
                    return self._json({**hud.state.to_dict(), **hud.context.snapshot(), "live": True})
                return super().do_GET()

            def do_POST(self):
                if self.path.startswith("/api/hide"):
                    self._json({"ok": True})
                    threading.Thread(target=hud.window.hide, daemon=True).start()
                    return
                self.send_error(404)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def show(self):
        self.window.show()

    def hide(self):
        self.window.hide()
