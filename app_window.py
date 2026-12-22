"""Desktop behaviour for Printer Hub: its own app window, a log file instead of a
console, a single running copy, and quitting when the window is closed."""
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path


# ------------------------------------------------------------------ log file
def setup_log(data_dir: Path):
    """With no console (the windowed .exe), send messages to PrinterHubData/printerhub.log."""
    if sys.stdout is not None and sys.stderr is not None:
        return None
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / "printerhub.log"
    try:
        if path.exists() and path.stat().st_size > 1_000_000:
            path.replace(path.with_suffix(".old.log"))
    except OSError:
        pass
    log = open(path, "a", encoding="utf-8", buffering=1)
    log.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n")
    sys.stdout = sys.stderr = log
    return path


def message_box(text, title="Printer Hub"):
    """Show a message when there's no console to print to."""
    print(text, flush=True)
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, text, title, 0x40)
        except Exception:  # noqa: BLE001
            pass


# ------------------------------------------------------------------ app window
def find_app_browser():
    """Microsoft Edge first (part of Windows 10/11), then Google Chrome or Chromium."""
    names = ["msedge", "microsoft-edge", "chrome", "google-chrome", "chromium", "chromium-browser"]
    if os.name == "nt":
        roots = [os.environ.get(k) for k in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
        rel = [r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"]
        for r in rel:
            for root in roots:
                if root and Path(root, r).is_file():
                    return str(Path(root, r))
    for n in names:
        found = shutil.which(n)
        if found:
            return found
    return None


def open_window(url, profile_dir: Path):
    """Open url as a standalone app window (no tabs or address bar).

    Returns the browser process, or None when no suitable browser was found and
    the normal browser was used instead.
    """
    exe = find_app_browser()
    if exe:
        profile_dir.mkdir(parents=True, exist_ok=True)
        try:
            return subprocess.Popen(
                [exe, f"--app={url}", f"--user-data-dir={profile_dir}", "--window-size=1440,920",
                 "--no-first-run", "--no-default-browser-check", "--disable-features=Translate"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            print(f"Couldn't open the app window ({e}); using the default browser.", flush=True)
    import webbrowser
    webbrowser.open(url)
    return None


# ------------------------------------------------------------------ quit when closed
class PageTracker:
    """Knows which Printer Hub pages are open, so the app can quit when the last one closes.

    Pages say hello every 20 s and goodbye when they close. A page that goes quiet
    for 3 minutes (a closed laptop lid, a crashed browser) counts as closed.
    """
    TIMEOUT = 180
    GRACE = 8  # a reload says goodbye then hello again within a second or two

    def __init__(self, on_last_closed):
        self.on_last_closed = on_last_closed
        self.pages = {}
        self.seen_any = False
        self.empty_since = None
        self.lock = threading.Lock()
        threading.Thread(target=self._watch, daemon=True).start()

    def hello(self, page_id):
        with self.lock:
            self.pages[page_id] = time.monotonic()
            self.seen_any = True
            self.empty_since = None

    def bye(self, page_id):
        with self.lock:
            self.pages.pop(page_id, None)

    def _watch(self):
        while True:
            time.sleep(2)
            with self.lock:
                now = time.monotonic()
                self.pages = {k: t for k, t in self.pages.items() if now - t < self.TIMEOUT}
                if not self.seen_any or self.pages:
                    self.empty_since = None
                    continue
                self.empty_since = self.empty_since or now
                done = now - self.empty_since >= self.GRACE
            if done:
                self.on_last_closed("the Printer Hub window was closed")
                return


def watch_process(proc, on_exit):
    """Quit when the app window's browser process ends (if it stays up long enough to tell)."""
    def run():
        started = time.monotonic()
        proc.wait()
        if time.monotonic() - started > 5:  # a quick exit means it handed off; rely on the page tracker
            on_exit("the app window closed")
    threading.Thread(target=run, daemon=True).start()
