"""Printer connections for Printer Hub.

CC2Driver   - Elegoo Centauri Carbon 2, LAN Only mode. MQTT on port 1883
              (user "elegoo", password = access code), register + 10 s heartbeat,
              delta status on elegoo/<sn>/api_status, commands on
              elegoo/<sn>/<client_id>/api_request. Camera MJPEG on port 8080.
              Uploads: HTTP PUT http://<ip>/upload in 1 MB chunks.
              Protocol per the community CC2 documentation in
              danielcherubini/elegoo-homeassistant (docs/CC2_PROTOCOL.md).
BambuDriver - Bambu Lab LAN mode. MQTT over TLS on 8883 (user "bblp"), camera
              on port 6000 (P1/A1) or RTSPS 322 via ffmpeg (X1/H2), files on
              the SD card over implicit FTPS (port 990).
"""
import base64
import bambu_print
import collections
import ftplib
import hashlib
import http.client
import json
import random
import re
import select
import shutil
import sys
from pathlib import Path
import socket
import ssl
import struct
import subprocess
import threading
import zipfile
import tempfile
import time
import urllib.parse
import urllib.request
import uuid

ACTIONS = ("pause", "resume", "stop")


FFMPEG_PROCS = set()  # running ffmpeg processes, stopped when Printer Hub quits


def kill_ffmpeg():
    for proc in list(FFMPEG_PROCS):
        try:
            proc.kill()
        except OSError:
            pass


def ffmpeg_path():
    """Find ffmpeg: next to PrinterHub.exe first (so it can be swapped for another
    build), then the copy bundled inside the .exe, then the system PATH."""
    bases = []
    if getattr(sys, "frozen", False):
        bases.append(Path(sys.executable).resolve().parent)
        if getattr(sys, "_MEIPASS", None):
            bases.append(Path(sys._MEIPASS))
    bases.append(Path(__file__).resolve().parent)
    for base in bases:
        for name in ("ffmpeg.exe", "ffmpeg"):
            if (base / name).is_file():
                return str(base / name)
    return shutil.which("ffmpeg")


def insecure_ctx():
    # Printers use self-signed certificates on the local network.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def blank_status():
    return {
        "connected": False, "state": "connecting", "detail": None, "error": None,
        "progress": None, "remaining_min": None, "layer": None, "total_layers": None,
        "file": None, "nozzle": None, "nozzle_target": None, "bed": None,
        "bed_target": None, "chamber": None, "updated": None,
        "elapsed_min": None, "speed_mode": None, "light": None, "part_fan": None,
        "model": None, "serial": None, "firmware": None, "usb": None,
    }


STORAGES = ("local", "u-disk")
SPEED_MODES = (0, 1, 2, 3)  # Silent 50 %, Balanced 100 %, Sport 150 %, Ludicrous 200 %


def _storage(storage):
    if storage not in STORAGES:
        raise PrinterError("Unknown storage")
    return storage


def _temp(value, limit):
    try:
        v = int(round(float(value)))
    except (TypeError, ValueError):
        raise PrinterError("Enter a temperature in °C.") from None
    if not 0 <= v <= limit:
        raise PrinterError(f"Temperature must be between 0 and {limit} °C.")
    return v


def _num(v):
    try:
        f = float(v)
        return round(f, 1)
    except (TypeError, ValueError):
        return None


def _paho():
    try:
        import paho.mqtt.client as mqtt
        return mqtt
    except ImportError:
        return None


def _mqtt_client(mqtt, client_id):
    try:
        return mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id,
                           protocol=mqtt.MQTTv311)
    except AttributeError:  # paho-mqtt 1.x
        return mqtt.Client(client_id=client_id, protocol=mqtt.MQTTv311)


def split_jpegs(chunks):
    """Turn a byte stream (MJPEG or raw) into individual JPEG images."""
    buf = b""
    try:
        for chunk in chunks:
            buf += chunk
            while True:
                start = buf.find(b"\xff\xd8")
                end = buf.find(b"\xff\xd9", start + 2) if start >= 0 else -1
                if start < 0 or end < 0:
                    break
                yield buf[start:end + 2]
                buf = buf[end + 2:]
            if len(buf) > 8_000_000:
                buf = b""
    finally:
        close = getattr(chunks, "close", None)
        if close:
            close()


class CameraFeed:
    """One connection per printer camera, shared by every browser tab.

    The page asks for single frames; a background reader keeps the latest one.
    The reader stops on its own once nobody has asked for a frame for a while,
    so a closed tab or a hidden camera never leaves a connection open.
    """
    # Each start of a camera stream costs the printer a full TLS + RTSP handshake, and
    # Bambu printers pause their print when that happens too often. So a stream stays
    # open for a while after the last viewer leaves, and failed starts back off.
    IDLE_STOP = 45
    BACKOFF = (10, 20, 40)  # automatic retries after 1, 2, 3 failed starts; after that only on request

    @property
    def once(self):
        """Bambu printers: start the camera once per session, keep it running, retry only on request."""
        return getattr(self.driver, "CAMERA_ONCE", False)

    def __init__(self, driver):
        self.driver = driver
        self.lock = threading.Lock()
        self.frame = None
        self.frame_time = 0.0
        self.error = None
        self.error_time = 0.0
        self.failures = 0
        self.last_request = 0.0
        self.thread = None
        self.new_frame = threading.Condition(self.lock)

    def retry_in(self):
        """Seconds until the next automatic start attempt (0 = now, None = only when asked)."""
        if not self.error:
            return 0
        if self.once or self.failures > len(self.BACKOFF):
            return None
        wait = self.BACKOFF[self.failures - 1]
        return max(0, int(wait - (time.monotonic() - self.error_time)))

    def get(self, after=0.0, wait=8.0, force=False):
        """Return (jpeg, timestamp) newer than `after`, or raise PrinterError."""
        deadline = time.monotonic() + wait
        st = self.driver.snapshot()
        if not st.get("connected") and not (self.thread and self.thread.is_alive()):
            # Leave the camera alone while the printer itself can't be reached.
            raise PrinterError("Waiting for the printer to connect…" if st.get("state") == "connecting"
                               else "The printer isn't reachable right now, so its camera can't be shown.")
        with self.lock:
            self.last_request = time.monotonic()
            if force and self.error and time.monotonic() - self.error_time > 2:
                self.error, self.failures = None, 0 if self.once else len(self.BACKOFF)  # Retry: one attempt now
            left_wait = self.retry_in()
            if left_wait is None:
                raise PrinterError(f"{self.error} Click Retry to try again.")
            if left_wait:
                raise PrinterError(f"{self.error} Trying again in {left_wait} s.")
            if not (self.thread and self.thread.is_alive()):
                self.error = None
                self.thread = threading.Thread(target=self._read, daemon=True)
                self.thread.start()
            while not (self.frame and self.frame_time > after):
                left = deadline - time.monotonic()
                if self.error:
                    raise PrinterError(self.error)
                if left <= 0:
                    if self.frame:
                        return self.frame, self.frame_time
                    raise PrinterError("The camera isn't sending pictures yet.")
                self.new_frame.wait(left)
            return self.frame, self.frame_time

    def _read(self):
        frames = None
        try:
            frames = self.driver.camera_frames()
            for jpg in frames:
                with self.lock:
                    self.frame, self.frame_time = jpg, time.time()
                    self.failures = 0
                    self.new_frame.notify_all()
                    idle = not self.once and time.monotonic() - self.last_request > self.IDLE_STOP
                    if idle or self.driver._stop.is_set():
                        break
            else:
                raise PrinterError("The camera stream ended.")
        except PrinterError as e:
            self._fail(str(e))
        except Exception as e:  # noqa: BLE001
            self._fail(f"Camera unavailable ({e.__class__.__name__}).")
        finally:
            close = getattr(frames, "close", None)
            if close:
                try:
                    close()
                except Exception:  # noqa: BLE001
                    pass
            with self.lock:
                self.frame = None
                self.new_frame.notify_all()

    def _fail(self, msg):
        with self.lock:
            self.failures += 1
            self.error, self.error_time = msg, time.monotonic()
            self.new_frame.notify_all()


def deep_merge(base, update):
    for k, v in update.items():
        if isinstance(base.get(k), dict) and isinstance(v, dict):
            deep_merge(base[k], v)
        else:
            base[k] = v


class PrinterError(Exception):
    """An error worth showing to the user as-is."""


class Driver:
    def __init__(self, printer):
        self.p = dict(printer)
        self.status = blank_status()
        self._lock = threading.Lock()
        self._stop = threading.Event()

    def snapshot(self):
        with self._lock:
            return dict(self.status)

    def _set(self, **kw):
        with self._lock:
            self.status.update(kw)
            self.status["updated"] = time.time()

    def _require_connected(self):
        if not self.snapshot()["connected"]:
            raise PrinterError("The printer isn't connected right now.")

    def start(self):
        pass

    def stop(self):
        self._stop.set()

    # Overridden per printer type
    def command(self, action):
        raise PrinterError("Not supported for this printer.")

    def camera_frames(self):
        raise PrinterError("Not supported for this printer.")

    @property
    def feed(self):
        if not hasattr(self, "_feed"):
            self._feed = CameraFeed(self)
        return self._feed

    def list_files(self, storage="local"):
        raise PrinterError("Not supported for this printer.")

    def upload_file(self, name, path, size):
        raise PrinterError("Not supported for this printer.")

    def delete_file(self, name, storage="local"):
        raise PrinterError("Not supported for this printer.")

    def thumbnail(self, name, storage="local", plate=1):
        raise PrinterError("No thumbnail for this printer.")

    def file_detail(self, name, storage="local"):
        raise PrinterError("Not supported for this printer.")

    def canvas(self):
        raise PrinterError("Not supported for this printer.")

    def start_print(self, name, slot_map, **options):
        raise PrinterError("Starting prints isn't supported for this printer.")

    def set_temperature(self, nozzle=None, bed=None):
        raise PrinterError("Not supported for this printer.")

    def set_light(self, on):
        raise PrinterError("Not supported for this printer.")

    def set_speed(self, mode):
        raise PrinterError("Not supported for this printer.")


# ======================================================================= CC2
CC2_PRINT_SUB = {
    1045: ("preparing", "Heating nozzle"), 1096: ("preparing", "Heating nozzle"),
    1405: ("preparing", "Heating bed"), 1906: ("preparing", "Heating bed"),
    2077: ("finished", None), 2401: ("printing", "Resuming"), 2501: ("pausing", None),
    2502: ("paused", None), 2505: ("paused", None), 2503: ("stopping", None),
    2504: ("stopped", None), 2801: ("preparing", "Homing"), 2901: ("preparing", "Auto leveling"),
}
CC2_MACHINE = {
    0: ("busy", "Starting up"), 1: ("idle", None), 3: ("busy", "Loading / unloading filament"),
    4: ("busy", "Loading / unloading filament"), 5: ("busy", "Auto bed leveling"),
    6: ("busy", "PID calibration"), 7: ("busy", "Resonance test"), 8: ("busy", "Self check"),
    9: ("busy", "Updating firmware"), 10: ("busy", "Homing"), 11: ("busy", "Transferring a file"),
    12: ("busy", "Making timelapse"), 13: ("busy", "Extruder maintenance"),
    14: ("error", "Emergency stop"), 15: ("busy", "Power-loss recovery"),
}
CC2_METHODS = {"pause": 1021, "stop": 1022, "resume": 1023}
CHUNK = 1024 * 1024


class CC2Driver(Driver):
    client = None

    def __init__(self, printer, mesh=None):
        super().__init__(printer)
        self.mesh = mesh
        self.serial = printer.get("serial") or ""
        self.cache = {}
        self._pending = {}
        self._next_id = 1
        self._id_lock = threading.Lock()
        self._reg_evt = threading.Event()
        self._reg_result = None
        self._serial_evt = threading.Event()
        self._disconnected = threading.Event()
        self._thumbs = {}

    # ---------------------------------------------------------- connection
    def start(self):
        if not _paho():
            self._set(state="setup", error="Missing library: run  pip install -r requirements.txt")
            return
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self):
        super().stop()
        self._disconnected.set()
        self._close()

    def _close(self):
        c, self.client = self.client, None
        if c:
            try:
                c.disconnect()
                c.loop_stop()
            except Exception:  # noqa: BLE001
                pass

    def _discover_serial(self):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(3)
                s.sendto(json.dumps({"id": 0, "method": 7000}).encode(), (self.p["ip"], 52700))
                data = json.loads(s.recv(4096))
                return str((data.get("result") or {}).get("sn") or "")
        except (OSError, ValueError):
            return ""

    def _run(self):
        mqtt = _paho()
        while not self._stop.is_set():
            if not self.serial:
                self.serial = self._discover_serial()
            err = self._session(mqtt)
            self._close()
            if self._stop.is_set():
                break
            self._set(connected=False, state="offline", error=err)
            self._stop.wait(10)

    def _session(self, mqtt):
        """Connect, register and stay connected. Returns an error message when it ends."""
        ts = format(int(time.time() * 1000), "x")[-5:]
        self.client_id = f"0cli{ts}{random.randint(0, 4095):x}"[:10]
        self.request_id = uuid.uuid4().hex[:16] + format(int(time.time() * 1000), "x")
        self._reg_evt.clear()
        self._disconnected.clear()
        self._serial_evt.clear()
        c = _mqtt_client(mqtt, self.client_id)
        c.username_pw_set("elegoo", self.p.get("access_code") or "123456")
        c.on_message = self._on_message
        c.on_disconnect = lambda *a: self._disconnected.set()
        self.client = c
        try:
            c.connect(self.p["ip"], 1883, keepalive=60)
        except (OSError, socket.timeout) as e:
            return f"Can't reach the printer on port 1883 ({e.__class__.__name__}). Is it on and in LAN Only mode?"
        except Exception as e:  # noqa: BLE001
            return f"Connection failed: {e}"
        c.loop_start()

        if not self.serial:  # Learn the serial from the status topic
            c.subscribe("elegoo/+/api_status")
            if not self._serial_evt.wait(10):
                return ("Couldn't find the printer's serial number. Check the access code, "
                        "or enter the serial number in the printer's settings here.")
            c.unsubscribe("elegoo/+/api_status")

        sn = self.serial
        for t in (f"elegoo/{sn}/api_status", f"elegoo/{sn}/{self.client_id}/api_response",
                  f"elegoo/{sn}/{self.request_id}/register_response"):
            c.subscribe(t)
        time.sleep(0.3)
        c.publish(f"elegoo/{sn}/api_register",
                  json.dumps({"client_id": self.client_id, "request_id": self.request_id}))
        if not self._reg_evt.wait(5):
            return "The printer didn't accept the login. Check the access code."
        reg = (self._reg_result or {}).get("error")
        if reg != "ok":
            if reg == "too many clients":
                return "The printer has too many apps connected (about 4 max). Close one and it will retry."
            return f"The printer refused registration ({reg}). Check the access code."

        self._set(connected=True, error=None)
        for method in (1001, 1002, 2005):
            threading.Thread(target=self._safe_request, args=(method,), daemon=True).start()

        last_full = time.monotonic()
        while not self._stop.is_set() and not self._disconnected.is_set():
            try:
                c.publish(f"elegoo/{sn}/{self.client_id}/api_request", json.dumps({"type": "PING"}))
            except Exception:  # noqa: BLE001
                break
            if time.monotonic() - last_full > 300:  # resync now and then
                threading.Thread(target=self._safe_request, args=(1002,), daemon=True).start()
                last_full = time.monotonic()
            self._disconnected.wait(10)
        return None if self._stop.is_set() else "Lost connection to the printer. Reconnecting…"

    def _safe_request(self, method, params=None):
        try:
            self.request(method, params)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ messages
    def _on_message(self, client, userdata, msg):
        topic = msg.topic
        try:
            data = json.loads(msg.payload)
        except (ValueError, UnicodeDecodeError):
            return
        if not isinstance(data, dict):
            return
        if not self.serial and topic.endswith("/api_status"):
            self.serial = topic.split("/")[1]
            self._serial_evt.set()
            return
        if topic.endswith("/register_response"):
            self._reg_result = data
            self._reg_evt.set()
        elif topic.endswith("/api_response"):
            self.handle_response(data)
        elif topic.endswith("/api_status"):
            self.handle_status_event(data)

    def handle_response(self, data):
        if data.get("type") == "PONG":
            return
        result = data.get("result") if isinstance(data.get("result"), dict) else {}
        if data.get("method") == 1002 and isinstance(result.get("machine_status"), dict):
            with self._lock:
                self.cache = json.loads(json.dumps(result))
            self._update_status()
        elif data.get("method") == 2005:
            self.canvas_cache = result.get("canvas_info")
        elif data.get("method") == 1001:
            self._apply_attrs(result)
        waiter = self._pending.get(data.get("id"))
        if waiter:
            waiter[1] = result
            waiter[0].set()

    def _apply_attrs(self, a):
        sv = a.get("software_version") or {}
        self._set(model=a.get("machine_model") or self.status.get("model"),
                  firmware=sv.get("ota_version") or a.get("firmware_version") or self.status.get("firmware"),
                  serial=a.get("sn") or self.serial or None)

    def handle_status_event(self, data):
        result = data.get("result")
        if data.get("method") == 6008 and isinstance(result, dict):
            return self._apply_attrs(result)
        if data.get("method") != 6000 or not isinstance(result, dict):
            return
        with self._lock:
            deep_merge(self.cache, result)
        self._update_status()
        if self.mesh:
            self.mesh.feed(result)

    def _update_status(self):
        with self._lock:
            c = self.cache
        ms, ps = c.get("machine_status") or {}, c.get("print_status") or {}
        status, sub = ms.get("status"), ms.get("sub_status")
        if status == 2:
            state, detail = CC2_PRINT_SUB.get(sub, ("printing", None))
        else:
            state, detail = CC2_MACHINE.get(status, ("idle", None))
        printing = status == 2
        rem = ps.get("remaining_time_sec")
        exc = ms.get("exception_status") or []
        self._set(
            connected=True, state=state, detail=detail,
            error=(f"Printer reports error code(s): {', '.join(map(str, exc))}" if exc else None),
            progress=_num(ps.get("progress", ms.get("progress"))) if printing else None,
            remaining_min=round(rem / 60) if printing and isinstance(rem, (int, float)) else None,
            layer=ps.get("current_layer") if printing else None,
            total_layers=ps.get("total_layer") if printing else None,
            file=ps.get("filename") or None if printing else None,
            nozzle=_num((c.get("extruder") or {}).get("temperature")),
            nozzle_target=_num((c.get("extruder") or {}).get("target")),
            bed=_num((c.get("heater_bed") or {}).get("temperature")),
            bed_target=_num((c.get("heater_bed") or {}).get("target")),
            chamber=_num((c.get("ztemperature_sensor") or {}).get("temperature")),
            elapsed_min=round(ps["print_duration"] / 60) if printing and isinstance(ps.get("print_duration"), (int, float)) else None,
            speed_mode=(c.get("gcode_move_inf") or {}).get("speed_mode"),
            light=(bool((c.get("led") or {}).get("status")) if "led" in c else None),
            part_fan=(round(f / 255 * 100) if isinstance(f := ((c.get("fans") or {}).get("fan") or {}).get("speed"), (int, float)) else None),
            usb=(bool((c.get("external_device") or {}).get("u_disk")) if "external_device" in c else None),
            serial=self.serial or None,
            model=self.status.get("model") or "Centauri Carbon 2",
        )

    def _optimistic(self, update):
        """Show a setting change at once; the printer's next status confirms it."""
        with self._lock:
            deep_merge(self.cache, update)
        self._update_status()

    # ------------------------------------------------------------ controls
    def set_temperature(self, nozzle=None, bed=None):
        self._require_connected()
        params = {}
        if nozzle is not None:
            params["extruder"] = _temp(nozzle, 350)
        if bed is not None:
            params["heater_bed"] = _temp(bed, 120)
        if not params:
            raise PrinterError("Nothing to set.")
        self.request(1028, params)
        self._optimistic({k: {"target": v} for k, v in params.items()})

    def set_light(self, on):
        self._require_connected()
        self.request(1029, {"brightness": 255 if on else 0})
        self._optimistic({"led": {"status": 1 if on else 0}})

    def set_speed(self, mode):
        self._require_connected()
        if mode not in SPEED_MODES:
            raise PrinterError("Unknown speed mode")
        self.request(1031, {"mode": mode})
        self._optimistic({"gcode_move_inf": {"speed_mode": mode}})

    # ------------------------------------------------------------ requests
    def request(self, method, params=None, timeout=10):
        if not self.client or not self.serial:
            raise PrinterError("The printer isn't connected right now.")
        with self._id_lock:
            rid, self._next_id = self._next_id, self._next_id + 1
        waiter = [threading.Event(), None]
        self._pending[rid] = waiter
        try:
            self.client.publish(f"elegoo/{self.serial}/{self.client_id}/api_request",
                                json.dumps({"id": rid, "method": method, "params": params or {}}))
            if not waiter[0].wait(timeout):
                raise PrinterError("The printer didn't answer in time.")
        finally:
            self._pending.pop(rid, None)
        result = waiter[1] or {}
        code = result.get("error_code", 0)
        if code not in (0, None):
            raise PrinterError(f"The printer refused the request (error {code}).")
        return result

    def command(self, action):
        if action not in CC2_METHODS:
            raise PrinterError("Unknown action")
        self._require_connected()
        self.request(CC2_METHODS[action])

    def camera_frames(self):
        if not self.snapshot()["connected"]:
            raise PrinterError("The printer isn't reachable right now, so its camera can't be shown.")
        if self.client:
            try:
                self.request(1042, {"enable": True}, timeout=5)
            except PrinterError:
                pass  # stream is usually on anyway
        try:
            resp = urllib.request.urlopen(f"http://{self.p['ip']}:8080/?action=stream", timeout=10)
        except OSError as e:
            raise PrinterError(f"Camera unavailable ({e.__class__.__name__}). The CC2 camera allows one "
                               "viewer at a time, so close it in other apps (slicer, phone).") from e

        def chunks():
            try:
                while True:
                    b = resp.read(16384)
                    if not b:
                        break
                    yield b
            finally:
                resp.close()
        return split_jpegs(chunks())

    # --------------------------------------------------------------- files
    def list_files(self, storage="local"):
        self._require_connected()
        if storage == "u-disk" and self.snapshot().get("usb") is False:
            raise PrinterError("No USB drive is plugged into the printer.")
        result = self.request(1044, {"storage_media": _storage(storage), "path": "/"})
        files = []
        for f in result.get("file_list") or []:
            if not isinstance(f, dict) or f.get("type") in ("folder", "dir", "directory"):
                continue
            files.append({
                "name": f.get("filename") or f.get("name"),
                "size": f.get("size"), "time": f.get("create_time"),
                "layers": f.get("layer") or f.get("total_layer") or f.get("TotalLayers"),
                "print_time": f.get("print_time"), "filament_g": f.get("total_filament_used"),
                "colors": f.get("color_map") or [],
            })
        return sorted([f for f in files if f["name"]], key=lambda f: -(f["time"] or 0))

    def file_detail(self, name, storage="local"):
        self._require_connected()
        r = self.request(1046, {"storage_media": _storage(storage), "filename": name})
        return {"name": name, "colors": r.get("color_map") or [],
                "layers": r.get("layer") or r.get("total_layer") or r.get("TotalLayers"),
                "print_time": r.get("print_time"), "filament_g": r.get("total_filament_used")}

    def upload_file(self, name, path, size):
        self._require_connected()
        md5 = hashlib.md5()
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(CHUNK), b""):
                md5.update(block)
        offset = 0
        with open(path, "rb") as fh:
            while offset < size:
                chunk = fh.read(CHUNK)
                conn = http.client.HTTPConnection(self.p["ip"], 80, timeout=60)
                try:
                    conn.request("PUT", "/upload", body=chunk, headers={
                        "Content-Type": "application/octet-stream",
                        "Content-Range": f"bytes {offset}-{offset + len(chunk) - 1}/{size}",
                        "X-File-Name": name, "X-File-MD5": md5.hexdigest(),
                        "X-Token": self.p.get("access_code") or "123456",
                        "User-Agent": "ElegooLink/1.3.6", "Accept": "application/json",
                    })
                    resp = conn.getresponse()
                    body = resp.read()
                except OSError as e:
                    raise PrinterError(f"Upload failed at {offset} bytes ({e.__class__.__name__}).") from e
                finally:
                    conn.close()
                if resp.status == 429:
                    raise PrinterError("The printer is busy. Try again in a moment.")
                if resp.status != 200:
                    raise PrinterError(f"Upload failed: HTTP {resp.status}.")
                try:
                    code = json.loads(body).get("error_code", 0)
                except ValueError:
                    code = 0
                if code:
                    raise PrinterError(f"The printer refused the upload (error {code}).")
                offset += len(chunk)

    def delete_file(self, name, storage="local"):
        self._require_connected()
        if self.snapshot().get("file") == name:
            raise PrinterError("That file is printing right now.")
        self.request(1047, {"storage_media": _storage(storage), "file_path": [name]})
        self._thumbs.pop((storage, name), None)

    def thumbnail(self, name, storage="local", plate=1):
        key = (_storage(storage), name)
        if key not in self._thumbs:
            self._require_connected()
            r = self.request(1045, {"storage_media": storage, "file_name": name})
            data = r.get("thumbnail") or ""
            if "," in data[:64]:  # tolerate a data: URI
                data = data.split(",", 1)[1]
            try:
                img = base64.b64decode(data, validate=False) if data else b""
            except ValueError:
                img = b""
            if len(self._thumbs) > 200:
                self._thumbs.clear()
            self._thumbs[key] = img
        img = self._thumbs[key]
        if not img:
            raise PrinterError("This file has no thumbnail.")
        return img

    # -------------------------------------------------- canvas + start print
    def canvas(self):
        self._require_connected()
        info = self.request(2005).get("canvas_info") or {}
        units = []
        for unit in info.get("canvas_list") or []:
            trays = [{
                "canvas_id": unit.get("canvas_id", 0), "tray_id": t.get("tray_id"),
                "label": f"{'ABCDEFGH'[unit.get('canvas_id', 0) % 8]}{(t.get('tray_id') or 0) + 1}",
                "type": t.get("filament_type") or "", "name": t.get("filament_name") or "",
                "brand": t.get("brand") or "", "color": t.get("filament_color") or "",
                "loaded": t.get("status") in (1, 2),
            } for t in unit.get("tray_list") or []]
            units.append({"canvas_id": unit.get("canvas_id", 0),
                          "connected": bool(unit.get("connected")), "trays": trays})
        return {"units": units, "auto_refill": bool(info.get("auto_refill"))}

    def start_print(self, name, slot_map, leveling=True, timelapse=False, storage="local", **_):
        self._require_connected()
        if self.snapshot()["state"] not in ("idle", "finished", "stopped"):
            raise PrinterError("The printer is busy. Wait until it's idle to start a print.")
        clean = []
        if slot_map:
            loaded = {(t["canvas_id"], t["tray_id"])
                      for u in self.canvas()["units"] for t in u["trays"] if t["loaded"]}
            for m in slot_map:
                key = (int(m["canvas_id"]), int(m["tray_id"]))
                if key not in loaded:
                    raise PrinterError(f"CANVAS slot {key[1] + 1} has no filament loaded.")
                clean.append({"t": int(m["t"]), "canvas_id": key[0], "tray_id": key[1]})
        self.request(1020, {"storage_media": _storage(storage), "filename": name, "config": {
            "delay_video": bool(timelapse), "printer_check": bool(leveling),
            "print_layout": "A", "bedlevel_force": False, "slot_map": clean}})


# ===================================================================== Bambu
BAMBU_STATES = {
    "RUNNING": "printing", "PAUSE": "paused", "FINISH": "finished", "FAILED": "failed",
    "IDLE": "idle", "PREPARE": "preparing", "SLICING": "preparing",
}


class TLSRelay:
    """Local relay: plain RTSP on 127.0.0.1 <-> TLS to the printer's camera.

    ffmpeg on Windows rejects the camera's self-signed certificate, while Python's
    TLS (the same one used for status and controls) accepts it. So Printer Hub does
    the TLS itself and gives ffmpeg a plain rtsp:// address on this computer only.
    The camera's replies are rewritten so that any rtsps:// address in them (a
    redirect, a Content-Base) points back at this relay instead of the printer, so
    ffmpeg never opens a TLS connection of its own.
    """

    def __init__(self, host, port, log=None, user="bblp", password=""):
        self.host, self.port, self.log = host, port, log or (lambda m: None)
        self.user, self.password = user, password
        self.remote = f"rtsps://{host}:{port}".encode()
        self.error = None
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(4)
        self.server.settimeout(1)
        self.local_port = self.server.getsockname()[1]
        self.local = f"rtsp://127.0.0.1:{self.local_port}".encode()
        self._closed = threading.Event()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self._closed.is_set():
            try:
                client, _ = self.server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _rewrite(self, msg):
        """Point rtsps:// addresses of the printer back at the relay (headers and SDP)."""
        host = self.host.encode()
        out = re.sub(rb"rtsps?://" + re.escape(host) + rb"(:\d+)?", self.local, msg)
        if out != msg:
            head, sep, body = out.partition(b"\r\n\r\n")
            if body:
                head = re.sub(rb"(?im)^(content-length:\s*)\d+", lambda m: m.group(1) + str(len(body)).encode(), head)
                out = head + sep + body
        return out

    def _fix_digest(self, head):
        """After rewriting request URIs, recompute an HTTP Digest answer for the new URI."""
        m = re.search(rb"(?im)^authorization:\s*digest\s+(.*)$", head)
        if not m:
            return head
        fields = dict((k.lower(), v.strip('"')) for k, v in
                      re.findall(r'(\w+)=("[^"]*"|[^,\s]*)', m.group(1).decode("latin-1")))
        method = head.split(b" ", 1)[0].decode("latin-1")
        md5 = lambda t: hashlib.md5(t.encode("latin-1")).hexdigest()  # noqa: E731
        ha1 = md5(f"{fields.get('username', self.user)}:{fields.get('realm', '')}:{self.password}")
        ha2 = md5(f"{method}:{fields.get('uri', '')}")
        if fields.get("qop"):
            resp = md5(f"{ha1}:{fields.get('nonce', '')}:{fields.get('nc', '')}:{fields.get('cnonce', '')}:{fields['qop']}:{ha2}")
        else:
            resp = md5(f"{ha1}:{fields.get('nonce', '')}:{ha2}")
        line = re.sub(rb'response="?[0-9a-fA-F]*"?', b'response="' + resp.encode() + b'"', m.group(0))
        return head[:m.start()] + line + head[m.end():]

    def _client_to_server(self, buf, remote):
        """Forward ffmpeg's requests with the relay address swapped for the camera's own address."""
        local = self.local
        while buf:
            if buf[:1] == b"$":
                if len(buf) < 4:
                    return buf
                size = 4 + int.from_bytes(buf[2:4], "big")
                if len(buf) < size:
                    return buf
                remote.sendall(buf[:size])
                buf = buf[size:]
                continue
            end = buf.find(b"\r\n\r\n")
            if end < 0:
                return buf if len(buf) < 65536 else (remote.sendall(buf) or b"")
            m = re.search(rb"(?im)^content-length:\s*(\d+)", buf[:end])
            total = end + 4 + (int(m.group(1)) if m else 0)
            if len(buf) < total:
                return buf
            head, body = buf[:end], buf[end + 4:total]
            head = self._fix_digest(head.replace(local, self.remote))
            body = body.replace(local, self.remote)
            if m:
                head = re.sub(rb"(?im)^(content-length:\s*)\d+", lambda x: x.group(1) + str(len(body)).encode(), head)
            remote.sendall(head + b"\r\n\r\n" + body)
            buf = buf[total:]
        return buf

    def _server_to_client(self, buf, client):
        """Forward complete RTSP replies (rewritten) and interleaved RTP frames (as-is)."""
        while buf:
            if buf[:1] == b"$":
                if len(buf) < 4:
                    return buf
                size = 4 + int.from_bytes(buf[2:4], "big")
                if len(buf) < size:
                    return buf
                client.sendall(buf[:size])
                buf = buf[size:]
                continue
            end = buf.find(b"\r\n\r\n")
            if end < 0:
                return buf if len(buf) < 65536 else (client.sendall(buf) or b"")
            m = re.search(rb"(?im)^content-length:\s*(\d+)", buf[:end])
            total = end + 4 + (int(m.group(1)) if m else 0)
            if len(buf) < total:
                return buf
            msg = buf[:total]
            first = msg.split(b"\r\n", 1)[0].decode("latin-1", "replace")
            notable = [ln.decode("latin-1", "replace") for ln in msg[:end].split(b"\r\n")[1:]
                       if ln.lower().startswith((b"location", b"content-base", b"www-authenticate"))]
            self.log(f"camera replied: {first}" + (f" ({'; '.join(notable)})" if notable else ""))
            client.sendall(self._rewrite(msg))
            buf = buf[total:]
        return buf

    def _serve(self, client):
        remote = None
        try:
            try:
                raw = socket.create_connection((self.host, self.port), timeout=10)
                remote = insecure_ctx().wrap_socket(raw, server_hostname=self.host)
            except (OSError, ssl.SSLError) as e:
                self.error = f"{e.__class__.__name__}: {e}"
                return
            client.settimeout(None)
            remote.settimeout(None)
            pending, outgoing = b"", b""
            while not self._closed.is_set():
                ready = [remote] if remote.pending() else select.select([client, remote], [], [], 30)[0]
                for sock in ready:
                    try:
                        data = sock.recv(65536)
                    except ssl.SSLWantReadError:
                        continue
                    if not data:
                        return
                    if sock is remote:
                        pending = self._server_to_client(pending + data, client)
                    else:
                        outgoing = self._client_to_server(outgoing + data, remote)
        except (OSError, ssl.SSLError) as e:
            if not self._closed.is_set() and not self.error:
                self.error = f"{e.__class__.__name__}: {e}"
        finally:
            for sock in (client, remote):
                try:
                    if sock:
                        sock.close()
                except OSError:
                    pass

    def close(self):
        self._closed.set()
        try:
            self.server.close()
        except OSError:
            pass


class ImplicitFTPS(ftplib.FTP_TLS):
    """Bambu printers use implicit FTPS on port 990 and require TLS session reuse."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._sock = None

    @property
    def sock(self):
        return self._sock

    @sock.setter
    def sock(self, value):
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value, server_hostname=self.host)
        self._sock = value

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host,
                                            session=self.sock.session)
        return conn, size

    def storbinary(self, cmd, fp, blocksize=65536, callback=None, rest=None):
        # Same as ftplib's, minus conn.unwrap(), which hangs on Bambu firmware.
        self.voidcmd("TYPE I")
        with self.transfercmd(cmd, rest) as conn:
            while True:
                buf = fp.read(blocksize)
                if not buf:
                    break
                conn.sendall(buf)
                if callback:
                    callback(buf)
        return self.voidresp()


class BambuDriver(Driver):
    client = None

    def __init__(self, printer):
        super().__init__(printer)
        self._files = {}  # name -> (local copy, size) of .3mf files read for printing
    CAMERA_ONCE = True  # see CameraFeed.once

    def start(self):
        if not self.p.get("serial"):
            self._set(state="setup", error="Add the printer's serial number to enable live status.")
            return
        mqtt = _paho()
        if not mqtt:
            self._set(state="setup", error="Missing library: run  pip install -r requirements.txt")
            return
        self.raw = {}
        c = _mqtt_client(mqtt, "printerhub-" + uuid.uuid4().hex[:8])
        c.username_pw_set("bblp", self.p["access_code"])
        c.tls_set_context(insecure_ctx())
        c.on_connect = self._on_connect
        c.on_disconnect = self._on_disconnect
        c.on_message = self._on_message
        c.on_connect_fail = lambda *a: self._set(
            connected=False, state="offline",
            error="Can't reach the printer on port 8883. Check the IP address and that LAN mode is on.")
        c.reconnect_delay_set(5, 120)
        self.client = c
        try:
            c.connect_async(self.p["ip"], 8883, keepalive=60)
            c.loop_start()
        except Exception as e:  # noqa: BLE001
            self._set(state="offline", error=f"Couldn't connect: {e}")

    def stop(self):
        super().stop()
        if self.client:
            try:
                self.client.disconnect()
                self.client.loop_stop()
            except Exception:  # noqa: BLE001
                pass

    @property
    def _req_topic(self):
        return f"device/{self.p['serial']}/request"

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        if getattr(rc, "value", rc) != 0:
            self._set(connected=False, state="offline",
                      error="Printer refused the connection. Check the access code, serial number and that LAN mode is on.")
            return
        self._set(connected=True, error=None)
        client.subscribe(f"device/{self.p['serial']}/report")
        if not getattr(self, "_model", None):
            client.publish(self._req_topic, json.dumps({"info": {"sequence_id": "0", "command": "get_version"}}))
        # A full status dump is heavy for the printer: at most once every 5 minutes (Bambu's guidance).
        if time.monotonic() - getattr(self, "_last_pushall", -1e9) > 300:
            self._last_pushall = time.monotonic()
            client.publish(self._req_topic, json.dumps({"pushing": {"sequence_id": "0", "command": "pushall"}}))

    def _on_disconnect(self, client, userdata, *args):
        if not self._stop.is_set():
            self._set(connected=False, state="offline")

    def _on_message(self, client, userdata, msg):
        try:
            data = json.loads(msg.payload)
            info = data.get("info")
            if isinstance(info, dict) and info.get("command") == "get_version":
                ota = next((m for m in info.get("module") or [] if isinstance(m, dict) and m.get("name") == "ota"), {})
                self._model = (ota.get("product_name") or "").strip() or None
                self._firmware = ota.get("sw_ver") or None
                self._set(model=self._model or "Bambu Lab", firmware=self._firmware)
            self.handle_report(data)
        except (ValueError, UnicodeDecodeError, AttributeError):
            pass

    def handle_report(self, data):
        pr = data.get("print")
        if not isinstance(pr, dict):
            return
        ams = pr.pop("ams", None)
        device = pr.pop("device", None)
        self.raw.update(pr)  # P1/A1 send partial updates; merge them
        if isinstance(device, dict):
            deep_merge(self.raw.setdefault("device", {}), device)
        if ams is not None:
            self.raw["ams"] = bambu_print.merge_ams(self.raw.get("ams"), ams)
        r = self.raw
        dev = r.get("device") if isinstance(r.get("device"), dict) else {}

        def packed(section):  # H2 series: low 16 bits = current, high 16 bits = target
            v = ((dev.get(section) or {}).get("info") or {}).get("temp") if isinstance(dev.get(section), dict) else None
            return (v & 0xFFFF, (v >> 16) & 0xFFFF) if isinstance(v, int) else (None, None)
        ext_info = ((dev.get("extruder") or {}).get("info") or []) if isinstance(dev.get("extruder"), dict) else []
        self._dual_nozzle = len(ext_info) > 1
        bed_now, bed_tgt = packed("bed")
        ch_now, _ = packed("ctc")
        noz = next((e.get("temp") for e in ext_info if isinstance(e, dict) and e.get("id") == 0
                    and isinstance(e.get("temp"), int)), None)
        state = BAMBU_STATES.get(str(r.get("gcode_state", "")).upper(), "idle")
        active = state in ("printing", "paused", "preparing")
        self._set(
            connected=True, error=None, state=state, detail=None,
            progress=_num(r.get("mc_percent")) if active else None,
            remaining_min=_num(r.get("mc_remaining_time")) if active else None,
            layer=r.get("layer_num") if active else None,
            total_layers=r.get("total_layer_num") if active else None,
            file=(r.get("subtask_name") or r.get("gcode_file") or None) if active else None,
            nozzle=_num(r.get("nozzle_temper")) if noz is None or not self._dual_nozzle else noz & 0xFFFF,
            nozzle_target=_num(r.get("nozzle_target_temper")) if noz is None or not self._dual_nozzle else (noz >> 16) & 0xFFFF,
            bed=_num(r.get("bed_temper")) if bed_now is None else bed_now,
            bed_target=_num(r.get("bed_target_temper")) if bed_tgt is None else bed_tgt,
            chamber=_num(r.get("chamber_temper")) if ch_now is None else ch_now,
            speed_mode=(int(r["spd_lvl"]) - 1 if str(r.get("spd_lvl", "")).isdigit()
                        and 1 <= int(r["spd_lvl"]) <= 4 else None),
            light=next((ln.get("mode") == "on" for ln in r.get("lights_report") or []
                        if isinstance(ln, dict) and ln.get("node") == "chamber_light"), None),
            part_fan=(round(int(r["cooling_fan_speed"]) / 15 * 100)
                      if str(r.get("cooling_fan_speed", "")).isdigit() else None),
            serial=self.p.get("serial"), model=getattr(self, "_model", None) or "Bambu Lab",
            firmware=getattr(self, "_firmware", None),
        )

    def _publish(self, payload):
        if not self.client:
            raise PrinterError("The printer isn't connected right now.")
        self._require_connected()
        self.client.publish(self._req_topic, json.dumps(payload), qos=1)

    def set_temperature(self, nozzle=None, bed=None):
        lines = []
        if nozzle is not None:
            lines.append(f"M104 S{_temp(nozzle, 300)}")
        if bed is not None:
            lines.append(f"M140 S{_temp(bed, 120)}")
        if not lines:
            raise PrinterError("Nothing to set.")
        self._publish({"print": {"sequence_id": "0", "command": "gcode_line", "param": "\n".join(lines) + "\n"}})
        upd = {}
        if nozzle is not None:
            upd["nozzle_target_temper"] = _temp(nozzle, 300)
        if bed is not None:
            upd["bed_target_temper"] = _temp(bed, 120)
        self.handle_report({"print": upd})

    def set_light(self, on):
        self._publish({"system": {"sequence_id": "0", "command": "ledctrl", "led_node": "chamber_light",
                                  "led_mode": "on" if on else "off", "led_on_time": 500,
                                  "led_off_time": 500, "loop_times": 0, "interval_time": 0}})
        self.handle_report({"print": {"lights_report": [{"node": "chamber_light", "mode": "on" if on else "off"}]}})

    def set_speed(self, mode):
        if mode not in SPEED_MODES:
            raise PrinterError("Unknown speed mode")
        if self.snapshot()["state"] not in ("printing", "paused", "preparing"):
            raise PrinterError("Bambu printers only change speed during a print.")
        self._publish({"print": {"sequence_id": "0", "command": "print_speed", "param": str(mode + 1)}})
        self.handle_report({"print": {"spd_lvl": mode + 1}})

    def command(self, action):
        if action not in ACTIONS:
            raise PrinterError("Unknown action")
        if not self.client:
            raise PrinterError("The printer isn't connected right now.")
        self._require_connected()
        self.client.publish(self._req_topic, json.dumps(
            {"print": {"sequence_id": "0", "command": action, "param": ""}}), qos=1)

    # --------------------------------------------------------------- camera
    def camera_frames(self):
        mode = getattr(self, "_cam_mode", None) or self.p.get("camera") or "auto"
        if mode == "auto":
            # X1, H2 and similar printers serve RTSPS on port 322; P1/A1 don't. A plain TCP
            # check decides, without sending anything to the printer's other services.
            try:
                socket.create_connection((self.p["ip"], 322), timeout=5).close()
                mode = "rtsp"
            except OSError:
                mode = "jpeg"
            self._cam_mode = mode
        if mode == "rtsp":
            return self._rtsp_frames()
        try:
            sock = self._jpeg_socket()
        except OSError as e:
            self._cam_mode = None  # detect again next time
            raise PrinterError(f"Camera unavailable ({e.__class__.__name__}). If this is an X1 or H2, "
                               "edit the printer and set the camera type to Auto or X1 / H2.") from e
        return self._jpeg_frames(sock)

    def _jpeg_socket(self):
        raw = socket.create_connection((self.p["ip"], 6000), timeout=10)
        s = insecure_ctx().wrap_socket(raw, server_hostname=self.p["ip"])
        s.sendall(struct.pack("<IIII", 0x40, 0x3000, 0, 0) + b"bblp".ljust(32, b"\0")
                  + self.p["access_code"].encode()[:32].ljust(32, b"\0"))
        return s

    @staticmethod
    def _recv_exact(s, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = s.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("Camera stream closed")
            buf += chunk
        return bytes(buf)

    def _jpeg_frames(self, s):
        try:
            while True:
                size = struct.unpack("<I", self._recv_exact(s, 16)[:4])[0]
                if not 0 < size < 10_000_000:
                    raise ConnectionError("Bad frame from camera")
                yield self._recv_exact(s, size)
        finally:
            s.close()

    def _explain_ffmpeg(self, lines):
        """Turn ffmpeg's last error lines into a message for the card, without the access code."""
        code = self.p["access_code"]
        text = " ".join(lines).replace(urllib.parse.quote(code, safe=""), "****").replace(code, "****")
        low = text.lower()
        if "401" in low or "unauthorized" in low:
            return "The printer refused the access code for the camera. Check the access code in Edit printer."
        if "tls to camera" in low and any(k in low for k in ("certificate", "handshake", "ssl")):
            return f"The secure connection to the camera failed. Details: {text[:200]}"
        if any(k in low for k in ("connection refused", "timed out", "timeout", "no route", "unreachable",
                                  "error number -138", "connectionrefused", "winerror 10061", "winerror 10060")):
            return ("Can't reach the camera on port 322. On the printer, turn on LAN mode liveview in its network "
                    "settings, and close the camera in Bambu Studio or Bambu Handy if it's open there.")
        if "protocol not found" in low:
            return "This copy of ffmpeg can't open secure (RTSPS) streams. Use the ffmpeg bundled with Printer Hub."
        generic = ("error opening input", "unknown error occurred")
        specific = [ln for ln in lines if not any(g in ln.lower() for g in generic)]
        best = (specific or lines or [""])[0]
        best = re.sub(r"^\[[^\]]+\]\s*", "", best)  # drop ffmpeg's "[rtsp @ 0x...]" prefix
        best = best.replace(urllib.parse.quote(code, safe=""), "****").replace(code, "****")
        return "The camera stream couldn't start." + (f" Details: {best[:220]}" if best else "")

    def _rtsp_frames(self):
        ffmpeg = ffmpeg_path()
        if not ffmpeg:
            raise PrinterError("ffmpeg is needed for the X1/H2 camera, and this copy of Printer Hub "
                               "doesn't include it. Use a build that bundles ffmpeg, or install ffmpeg.")
        code = urllib.parse.quote(self.p["access_code"], safe="")
        relay = TLSRelay(self.p["ip"], 322,
                         log=lambda m: print(f"[{self.p['name']}] X1/H2 camera: {m}", flush=True),
                         password=self.p["access_code"])
        proc = subprocess.Popen(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-rtsp_transport", "tcp", "-timeout", "10000000",
             "-tls_verify", "0",
             "-i", f"rtsp://bblp:{code}@127.0.0.1:{relay.local_port}/streaming/live/1",
             "-an", "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "5", "-r", "2", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        FFMPEG_PROCS.add(proc)
        errors = collections.deque(maxlen=12)

        def read_errors():
            for raw in iter(proc.stderr.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    errors.append(line)
        threading.Thread(target=read_errors, daemon=True).start()
        buf, frames = b"", 0
        try:
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                buf += chunk
                while True:
                    start = buf.find(b"\xff\xd8")
                    end = buf.find(b"\xff\xd9", start + 2)
                    if start < 0 or end < 0:
                        break
                    frames += 1
                    yield buf[start:end + 2]
                    buf = buf[end + 2:]
                if len(buf) > 5_000_000:
                    buf = b""
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
            time.sleep(0.2)  # let the error reader catch the last lines
            if relay.error:
                errors.appendleft(f"TLS to camera: {relay.error}")
            message = self._explain_ffmpeg(list(errors))
            print(f"[{self.p['name']}] X1/H2 camera: ffmpeg exited (code {proc.returncode}) after {frames} frames. "
                  + " | ".join(errors).replace(code, "****").replace(self.p["access_code"], "****"), flush=True)
            raise PrinterError(message)
        finally:
            proc.kill()
            FFMPEG_PROCS.discard(proc)
            relay.close()

    # ---------------------------------------------------------------- files
    def _ftp(self):
        ftp = ImplicitFTPS(context=insecure_ctx())
        try:
            ftp.connect(self.p["ip"], 990, timeout=15)
            ftp.login("bblp", self.p["access_code"])
            ftp.prot_p()
        except ftplib.error_perm as e:
            raise PrinterError("The printer rejected the access code for file access.") from e
        except OSError as e:
            raise PrinterError(f"Can't reach the printer's file storage ({e.__class__.__name__}). "
                               "Is an SD card / storage present and LAN mode on?") from e
        return ftp

    def list_files(self, storage="local"):
        if storage != "local":
            raise PrinterError("Bambu printers have one storage location.")
        ftp = self._ftp()
        try:
            files = []
            try:
                for name, facts in ftp.mlsd("/", facts=["type", "size", "modify"]):
                    if facts.get("type") == "file":
                        files.append({"name": name, "size": int(facts.get("size") or 0) or None})
            except ftplib.error_perm:
                lines = []
                ftp.retrlines("LIST /", lines.append)
                for line in lines:
                    parts = line.split(None, 8)
                    if len(parts) == 9 and not line.startswith("d"):
                        files.append({"name": parts[8], "size": int(parts[4]) if parts[4].isdigit() else None})
            keep = (".3mf", ".gcode")
            return sorted([f for f in files if f["name"].lower().endswith(keep)], key=lambda f: f["name"].lower())
        finally:
            try:
                ftp.quit()
            except Exception:  # noqa: BLE001
                ftp.close()

    def upload_file(self, name, path, size):
        ftp = self._ftp()
        try:
            with open(path, "rb") as fh:
                ftp.storbinary(f"STOR /{name}", fh)
        except ftplib.Error as e:
            raise PrinterError(f"Upload failed: {e}") from e
        finally:
            ftp.close()

    def delete_file(self, name, storage="local"):
        ftp = self._ftp()
        try:
            ftp.delete(f"/{name}")
        except ftplib.Error as e:
            raise PrinterError(f"Delete failed: {e}") from e
        finally:
            ftp.close()
        self._files.pop(name, None)

    # ------------------------------------------------------- AMS + start print
    def canvas(self):
        """AMS units, trays and external spools (same shape as the CC2's CANVAS)."""
        self._require_connected()
        return bambu_print.ams_overview(self.raw, getattr(self, "_dual_nozzle", False))

    def _local_copy(self, name):
        """Copy a .3mf from the printer once (kept while its size stays the same) to read it."""
        if not name.lower().endswith(".3mf"):
            raise PrinterError("Only sliced .3mf files can be started from Printer Hub.")
        cache_dir = Path(tempfile.gettempdir()) / "printerhub-cache" / re.sub(r"\W", "_", self.p["serial"])
        cache_dir.mkdir(parents=True, exist_ok=True)
        ftp = self._ftp()
        try:
            try:
                ftp.voidcmd("TYPE I")
                size = ftp.size(f"/{name}")
            except ftplib.Error:
                size = None
            cached = self._files.get(name)
            if cached and cached[1] == size and Path(cached[0]).exists():
                return cached[0]
            if size and size > 1_000_000_000:
                raise PrinterError("That file is too large to read here.")
            path = cache_dir / (hashlib.md5(name.encode()).hexdigest() + ".3mf")
            with open(path, "wb") as fh:
                ftp.retrbinary(f"RETR /{name}", fh.write)
            self._files[name] = (str(path), size)
            return str(path)
        except ftplib.Error as e:
            raise PrinterError(f"Couldn't read the file from the printer: {e}") from e
        finally:
            ftp.close()

    def file_detail(self, name, storage="local"):
        path = self._local_copy(name)
        try:
            plates = bambu_print.read_3mf(path)
        except ValueError as e:
            raise PrinterError(str(e)) from e
        except (OSError, zipfile.BadZipFile) as e:
            raise PrinterError("That file couldn't be read as a .3mf project.") from e
        return {"name": name, "plates": plates, "colors": plates[0]["filaments"]}

    def thumbnail(self, name, storage="local", plate=1):
        cached = self._files.get(name)
        if not cached:
            raise PrinterError("Open the file's print dialog first.")
        try:
            return bambu_print.read_plate_image(cached[0], plate)
        except (KeyError, OSError, zipfile.BadZipFile) as e:
            raise PrinterError("This plate has no picture.") from e

    def start_print(self, name, slot_map, leveling=True, timelapse=False, storage="local",
                    plate=1, flow_cali=False):
        self._require_connected()
        if self.snapshot()["state"] not in ("idle", "finished", "failed", "stopped"):
            raise PrinterError("The printer is busy. Wait until it's idle to start a print.")
        detail = self.file_detail(name)
        chosen = next((p for p in detail["plates"] if p["index"] == int(plate)), None)
        if not chosen:
            raise PrinterError("That plate isn't in the file.")
        needed = {f["t"] for f in chosen["filaments"]}
        loaded = {(t["canvas_id"], t["tray_id"]) for u in self.canvas()["units"] for t in u["trays"] if t["loaded"]}
        mapping = {}
        for m in slot_map or []:
            key = (int(m["canvas_id"]), int(m["tray_id"]))
            if key not in loaded:
                raise PrinterError("One of the chosen slots has no filament loaded.")
            mapping[int(m["t"])] = key
        missing = needed - set(mapping)
        if missing:
            raise PrinterError("Choose a slot for every filament the plate uses.")
        count = max([f["t"] for f in chosen["filaments"]] + list(mapping) + [0]) + 1
        cmd = bambu_print.project_file_command(
            name, chosen["index"], mapping, count, model=getattr(self, "_model", "") or "",
            serial=self.p.get("serial", ""), leveling=leveling, flow_cali=flow_cali, timelapse=timelapse)
        print(f"[{self.p['name']}] start print: {json.dumps(cmd)}", flush=True)
        self._publish(cmd)


# =================================================================== Manager
class Manager:
    def __init__(self, mesh_factory=None):
        self.drivers = {}
        self._lock = threading.Lock()
        self.mesh_factory = mesh_factory
        self.meshes = {}
        threading.Thread(target=self._tick, daemon=True).start()

    def _tick(self):
        while True:
            for m in list(self.meshes.values()):
                try:
                    m.tick()
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(1)

    def sync(self, printers):
        with self._lock:
            wanted = {p["id"]: p for p in printers}
            for pid in list(self.drivers):
                if pid not in wanted or self.drivers[pid].p != wanted[pid]:
                    # Stop in the background so a slow disconnect never delays a save.
                    threading.Thread(target=self.drivers.pop(pid).stop, daemon=True).start()
                    if pid not in wanted:
                        self.meshes.pop(pid, None)
            for pid, p in wanted.items():
                if pid in self.drivers:
                    continue
                if p["type"] == "bambu":
                    d = BambuDriver(p)
                else:
                    if pid not in self.meshes and self.mesh_factory:
                        self.meshes[pid] = self.mesh_factory()
                    d = CC2Driver(p, self.meshes.get(pid))
                self.drivers[pid] = d
                d.start()

    def get(self, pid):
        return self.drivers.get(pid)

    def statuses(self):
        return {pid: d.snapshot() for pid, d in list(self.drivers.items())}

    def stop_all(self):
        for d in list(self.drivers.values()):
            try:
                d.stop()
            except Exception:  # noqa: BLE001
                pass
