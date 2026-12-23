#!/usr/bin/env python3
"""Printer Hub - a local web app for Elegoo Centauri Carbon 2 and Bambu Lab printers.

Run:   python server.py              (opens http://localhost:8080)
Opts:  --port 9000  --host 0.0.0.0 (reach it from other devices)  --no-browser
"""
import argparse
import ipaddress
import json
import os
import re
import sys
import tempfile
import threading
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import app_window
from drivers import CC2Driver, Manager, PrinterError, kill_ffmpeg
from mesh import MeshCapture, MeshStore

# Bundled files live in the PyInstaller temp dir; data lives next to the .exe.
if getattr(sys, "frozen", False):
    BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    DATA_DIR = Path(sys.executable).resolve().parent / "PrinterHubData"
else:
    BUNDLE_DIR = Path(__file__).resolve().parent
    DATA_DIR = BUNDLE_DIR / "data"
INDEX_FILE = BUNDLE_DIR / "index.html"
try:
    VERSION = (BUNDLE_DIR / "VERSION").read_text(encoding="utf-8").strip()
except OSError:
    VERSION = "dev"
DATA_FILE = DATA_DIR / "printers.json"
SETTINGS_FILE = DATA_DIR / "settings.json"
MAX_UPLOAD = 2 * 1024 ** 3
TRACKER = None  # set in window mode: quits when the last page closes
ALLOWED_HOSTS = None  # set in main(); None = any Host header (only when --host opens it to the network)
SAFE_NAME = re.compile(r"^[^/\\:*?\"<>|\x00-\x1f]{1,200}$")

_lock = threading.Lock()
STORE = MeshStore(DATA_DIR / "meshes")
MANAGER = Manager(mesh_factory=lambda: MeshCapture(STORE))


def load_printers():
    try:
        return json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def save_printers(printers):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = DATA_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(printers, indent=2), encoding="utf-8")
    os.replace(tmp, DATA_FILE)
    try:
        os.chmod(DATA_FILE, 0o600)  # access codes live here
    except OSError:
        pass
    MANAGER.sync(printers)


def load_settings():
    try:
        return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_settings(settings):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    os.replace(tmp, SETTINGS_FILE)


def validate(payload):
    t = str(payload.get("type", "")).strip().lower()
    if t not in ("elegoo", "bambu"):
        raise ValueError("Type must be 'elegoo' or 'bambu'")
    name = str(payload.get("name", "")).strip()
    if not name or len(name) > 60:
        raise ValueError("Name must be 1-60 characters")
    ip = str(payload.get("ip", "")).strip()
    try:
        ipaddress.IPv4Address(ip)
    except ValueError:
        raise ValueError("Enter a valid IP address, like 192.168.1.50") from None
    code = str(payload.get("access_code", "")).strip()
    if not code or len(code) > 64:
        raise ValueError("Enter the printer's access code")
    serial = str(payload.get("serial", "")).strip()[:40]
    if serial and not re.fullmatch(r"[A-Za-z0-9_-]+", serial):
        raise ValueError("The serial number can only contain letters, numbers, - and _")
    if t == "bambu" and not serial:
        raise ValueError("Bambu printers need the serial number for live status")
    out = {"type": t, "name": name, "ip": ip, "access_code": code, "serial": serial}
    if t == "bambu":
        out["camera"] = payload.get("camera") if payload.get("camera") in ("jpeg", "rtsp") else "auto"
    return out


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    # ------------------------------------------------------------ helpers
    def _send(self, status, body=b"", ctype="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status, obj):
        self._send(status, json.dumps(obj).encode("utf-8"))

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 100_000:
            raise ValueError("Request too large")
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            raise ValueError("Invalid JSON") from None

    def _route(self):
        url = urlparse(self.path)
        return [unquote(p) for p in url.path.strip("/").split("/") if p], parse_qs(url.query)

    def _driver(self, pid):
        d = MANAGER.get(pid)
        if not d:
            raise LookupError("Printer not found")
        return d

    def _same_origin(self):
        # Block other websites from driving the API through your browser.
        origin = self.headers.get("Origin")
        host = self.headers.get("Host", "")
        return not origin or urlparse(origin).netloc == host

    def _dispatch(self, fn):
        try:
            # Refuse requests addressed to any other name (blocks DNS-rebinding attacks
            # from websites that try to reach this local server through the browser).
            if ALLOWED_HOSTS is not None and self.headers.get("Host", "").lower() not in ALLOWED_HOSTS:
                return self._json(403, {"error": "Unexpected Host header"})
            if self.command != "GET" and not self._same_origin():
                return self._json(403, {"error": "Cross-site request blocked"})
            fn()
        except (ValueError, PrinterError) as e:
            self._json(400, {"error": str(e)})
        except LookupError as e:
            self._json(404, {"error": str(e)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001
            self._json(500, {"error": f"Unexpected error: {e}"})

    # ------------------------------------------------------------- routes
    def do_GET(self):
        self._dispatch(self._get)

    def do_POST(self):
        self._dispatch(self._post)

    def do_PUT(self):
        self._dispatch(self._put)

    def do_DELETE(self):
        self._dispatch(self._delete)

    def _get(self):
        parts, q = self._route()
        if parts in ([], ["index.html"]):
            return self._send(200, INDEX_FILE.read_bytes(), "text/html; charset=utf-8")
        if parts == ["api", "printers"]:
            return self._json(200, load_printers())
        if parts == ["api", "settings"]:
            return self._json(200, load_settings())
        if parts == ["api", "info"]:
            return self._json(200, {"version": VERSION})
        if parts == ["api", "status"]:
            return self._json(200, MANAGER.statuses())
        if len(parts) >= 4 and parts[:2] == ["api", "printers"]:
            d, what = self._driver(parts[2]), parts[3]
            if what == "camera.jpg":
                after = float((q.get("after") or ["0"])[0] or 0)
                jpg, ts = d.feed.get(after=after, force=(q.get("force") or [""])[0] == "1")
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(jpg)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Frame-Time", repr(ts))
                self.end_headers()
                self.wfile.write(jpg)
                return
            storage = (q.get("storage") or ["local"])[0]
            if what == "files" and len(parts) == 4:
                return self._json(200, d.list_files(storage))
            if what == "files" and len(parts) == 5:
                return self._json(200, d.file_detail(parts[4], storage))
            if what == "thumb":
                img = d.thumbnail((q.get("name") or [""])[0], storage, int((q.get("plate") or ["1"])[0] or 1))
                self.send_response(200)
                self.send_header("Content-Type", "image/png" if img[:4] == b"\x89PNG" else "image/jpeg")
                self.send_header("Content-Length", str(len(img)))
                self.send_header("Cache-Control", "private, max-age=600")
                self.end_headers()
                self.wfile.write(img)
                return
            if what == "canvas":
                return self._json(200, d.canvas())
            if what == "mesh":
                return self._get_mesh(d, parts[4:], q)
        raise LookupError("Not found")

    def _post(self):
        parts, _ = self._route()
        if parts in (["api", "hello"], ["api", "bye"]):
            page = str(self._body().get("id", ""))[:40]
            if TRACKER and page:
                (TRACKER.hello if parts[1] == "hello" else TRACKER.bye)(page)
            return self._json(200, {"ok": True})
        if parts == ["api", "printers"]:
            clean = validate(self._body())
            with _lock:
                printers = load_printers()
                if any(p["ip"] == clean["ip"] for p in printers):
                    raise ValueError(f"A printer with IP {clean['ip']} already exists")
                clean["id"] = uuid.uuid4().hex[:10]
                printers.append(clean)
                save_printers(printers)
            return self._json(201, clean)
        if len(parts) >= 4 and parts[:2] == ["api", "printers"]:
            d, what = self._driver(parts[2]), parts[3]
            if what == "command":
                d.command(str(self._body().get("action")))
                return self._json(200, {"ok": True})
            if what == "print":
                b = self._body()
                d.start_print(str(b.get("file", "")), b.get("slot_map") or [],
                              leveling=bool(b.get("leveling", True)), timelapse=bool(b.get("timelapse", False)),
                              storage=str(b.get("storage") or "local"), plate=int(b.get("plate") or 1),
                              flow_cali=bool(b.get("flow_cali", False)))
                return self._json(200, {"ok": True})
            if what == "control":
                b = self._body()
                kind = b.get("kind")
                if kind == "temperature":
                    d.set_temperature(nozzle=b.get("nozzle"), bed=b.get("bed"))
                elif kind == "light":
                    d.set_light(bool(b.get("on")))
                elif kind == "speed":
                    d.set_speed(b.get("mode") if isinstance(b.get("mode"), int) else -1)
                else:
                    raise ValueError("Unknown control")
                return self._json(200, d.snapshot())
            if what == "mesh":
                return self._post_mesh(d, parts[4:])
        raise LookupError("Not found")

    def _put(self):
        parts, q = self._route()
        if parts == ["api", "settings"]:
            accent = str(self._body().get("accent", ""))
            if not re.fullmatch(r"[a-z]{2,16}", accent):
                raise ValueError("Unknown accent color")
            with _lock:
                settings = load_settings()
                settings["accent"] = accent
                save_settings(settings)
            return self._json(200, settings)
        if len(parts) == 3 and parts[:2] == ["api", "printers"]:
            clean = validate(self._body())
            with _lock:
                printers = load_printers()
                target = next((p for p in printers if p["id"] == parts[2]), None)
                if not target:
                    raise LookupError("Printer not found")
                if any(p["ip"] == clean["ip"] and p["id"] != target["id"] for p in printers):
                    raise ValueError(f"A printer with IP {clean['ip']} already exists")
                target.clear()
                target.update(clean, id=parts[2])
                save_printers(printers)
            return self._json(200, target)
        if len(parts) == 4 and parts[:2] == ["api", "printers"] and parts[3] == "files":
            return self._upload(self._driver(parts[2]), (q.get("name") or [""])[0])
        raise LookupError("Not found")

    def _delete(self):
        parts, q = self._route()
        if len(parts) == 3 and parts[:2] == ["api", "printers"]:
            with _lock:
                printers = load_printers()
                remaining = [p for p in printers if p["id"] != parts[2]]
                if len(remaining) == len(printers):
                    raise LookupError("Printer not found")
                save_printers(remaining)
            return self._json(200, {"ok": True})
        if len(parts) == 5 and parts[:2] == ["api", "printers"]:
            d = self._driver(parts[2])
            if parts[3] == "files":
                d.delete_file(parts[4], (q.get("storage") or ["local"])[0])
                return self._json(200, {"ok": True})
            if parts[3] == "mesh":
                STORE.delete(parts[2], parts[4])
                return self._json(200, {"ok": True})
        raise LookupError("Not found")

    # ------------------------------------------------------------ features
    @staticmethod
    def _cc2(d):
        if not isinstance(d, CC2Driver):
            raise PrinterError("This is only available for the Centauri Carbon 2.")
        return d

    def _upload(self, d, name):
        name = os.path.basename(name.strip())
        if not SAFE_NAME.match(name):
            raise ValueError("That file name isn't allowed")
        if not name.lower().endswith((".gcode", ".3mf")):
            raise ValueError("Only .gcode and .3mf files can be uploaded")
        size = int(self.headers.get("Content-Length") or 0)
        if not 0 < size <= MAX_UPLOAD:
            raise ValueError("The file is empty or too large")
        fd, tmp = tempfile.mkstemp(suffix=".upload")
        try:
            with os.fdopen(fd, "wb") as fh:
                left = size
                while left:
                    block = self.rfile.read(min(left, 1024 * 1024))
                    if not block:
                        raise ValueError("Upload interrupted")
                    fh.write(block)
                    left -= len(block)
            d.upload_file(name, tmp, size)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        self._json(200, {"ok": True})

    def _get_mesh(self, d, rest, q):
        self._cc2(d)
        if not rest:
            return self._json(200, {"capture": d.mesh.snapshot(), "saved": STORE.list(d.p["id"])})
        return self._json(200, STORE.read(d.p["id"], rest[0]))

    def _post_mesh(self, d, rest):
        self._cc2(d)
        action = rest[0] if rest else ""
        if action == "arm":
            d._require_connected()
            d.mesh.arm(d.p)
        elif action == "cancel":
            d.mesh.cancel()
        elif action == "finish":
            d.mesh.finish()
        else:
            raise LookupError("Not found")
        self._json(200, d.mesh.snapshot())


def _existing_instance(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/info", timeout=2) as r:
            return "version" in json.loads(r.read())
    except (OSError, ValueError):
        return False


def main():
    ap = argparse.ArgumentParser(description="Printer Hub")
    ap.add_argument("--host", default="127.0.0.1", help="0.0.0.0 lets other devices on your network connect")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--server", action="store_true",
                    help="run without a window and keep running (for use from other devices)")
    ap.add_argument("--no-browser", action="store_true", help="same as --server")
    ap.add_argument("--window", action="store_true", help="open in an app window (the default for the .exe)")
    args = ap.parse_args()
    frozen = getattr(sys, "frozen", False)
    mode = "server" if (args.server or args.no_browser) else "window" if (frozen or args.window) else "browser"
    log_path = app_window.setup_log(DATA_DIR)

    global ALLOWED_HOSTS, TRACKER
    if args.host in ("127.0.0.1", "localhost"):
        ALLOWED_HOSTS = {f"localhost:{args.port}", f"127.0.0.1:{args.port}"}
    url = f"http://localhost:{args.port}"
    try:
        server = ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError:
        if mode != "server" and _existing_instance(args.port):
            # Already running: just show it.
            if mode == "window":
                app_window.open_window(url, DATA_DIR / "window-profile")
            else:
                webbrowser.open(url)
            return
        app_window.message_box(f"Port {args.port} is in use by another program, so Printer Hub can't start.\n\n"
                               f"Start it with a different port, for example:  PrinterHub.exe --port 8090")
        sys.exit(1)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    MANAGER.sync(load_printers())
    print(f"Printer Hub v{VERSION} is running at {url}", flush=True)
    print(f"Data folder: {DATA_DIR}" + (f"   Log: {log_path}" if log_path else ""), flush=True)

    def quit_app(reason):
        print(f"Shutting down: {reason}.", flush=True)
        threading.Thread(target=server.shutdown, daemon=True).start()

    if mode == "window":
        TRACKER = app_window.PageTracker(quit_app)
        proc = app_window.open_window(url, DATA_DIR / "window-profile")
        if proc:
            app_window.watch_process(proc, quit_app)
    elif mode == "browser":
        print("Keep this window open while you use it. Press Ctrl+C to stop.", flush=True)
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    else:
        print("Running without a window. Press Ctrl+C to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.", flush=True)
    finally:
        kill_ffmpeg()
        MANAGER.stop_all()
        server.server_close()


if __name__ == "__main__":
    main()
