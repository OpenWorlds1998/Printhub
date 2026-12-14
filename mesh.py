"""Bed mesh capture for the Elegoo Centauri Carbon 2.

Stock CC2 firmware doesn't expose its bed mesh, so this rebuilds the probe grid
from the toolhead positions the printer reports on its status stream while Auto
Bed Leveling runs. Saved files use the same JSON layout as
human-automatica/cc2-bed-mesh (schema_version 1), so captures are interchangeable.

The reconstruction method is adapted from Sixth49/cc2-bed-mesh-sniffer (MIT,
Copyright (c) 2026 Sixth49), via human-automatica/cc2-bed-mesh (MIT).
See THIRD_PARTY_NOTICES.md.
"""
import json
import math
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path

BUILD_X = BUILD_Y = 256
CONTACT_THRESHOLD_MM = 1.5
EXPECTED_POINTS = 121            # 11 x 11 on stock firmware
AUTO_FINISH_QUIET_SECONDS = 30
MAX_CAPTURE_SECONDS = 5400
MAX_WAIT_FOR_PROBE_SECONDS = 900
PROBE_SUB_STATUS = 2901
FILE_RE = re.compile(r"^[0-9A-Za-z_-]*bed-mesh[0-9A-Za-z_.-]*\.json$")


def reconstruct(events):
    """Rebuild the probe grid from (x, y, z, phase) motion events."""
    by_phase = {}
    current = None
    last_key = last_phase = None

    def flush():
        if current is not None:
            by_phase.setdefault(current["phase"], []).append(current)

    for ev in events:
        key = (round(ev["x"]), round(ev["y"]))
        if key != last_key or ev["phase"] != last_phase:
            flush()
            current = {"x": key[0], "y": key[1], "phase": ev["phase"], "zs": []}
            last_key, last_phase = key, ev["phase"]
        current["zs"].append(ev["z"])
    flush()

    best, best_score = None, -1.0
    for phase, visits in by_phase.items():
        readings = {}
        for visit in visits:
            contacts = [z for z in visit["zs"] if abs(z) < CONTACT_THRESHOLD_MM]
            if contacts:
                readings.setdefault((visit["x"], visit["y"]), []).append(contacts[-1])
        points = {xy: sum(v) / len(v) for xy, v in readings.items()}
        xs = sorted({xy[0] for xy in points})
        ys = sorted({xy[1] for xy in points})
        expected = len(xs) * len(ys)
        count = len(points)
        coverage = count / expected if expected else 0.0
        score = count * coverage if count >= 9 else 0.0
        if score > best_score:
            best_score = score
            missing = [(x, y) for y in ys for x in xs if (x, y) not in points]
            best = {"phase": phase, "points": points, "xs": xs, "ys": ys, "count": count,
                    "expected": expected,
                    "complete": bool(expected and not missing and len(xs) >= 3 and len(ys) >= 3)}
    return best or {"phase": None, "points": {}, "xs": [], "ys": [], "count": 0,
                    "expected": 0, "complete": False}


class MeshStore:
    """Saved meshes live in data/meshes/<printer_id>/*.json."""

    def __init__(self, root: Path):
        self.root = root

    def _dir(self, printer_id):
        if not re.fullmatch(r"[0-9a-f]{6,32}", printer_id or ""):
            raise ValueError("Bad printer id")
        return self.root / printer_id

    def list(self, printer_id):
        d = self._dir(printer_id)
        out = []
        for path in sorted(d.glob("*.json"), reverse=True) if d.exists() else []:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                cap = data.get("capture", {})
                out.append({"file": path.name, "captured_at": data.get("captured_at"),
                            "points": cap.get("point_count"),
                            "range_mm": cap.get("peak_to_valley_mm"),
                            "label": data.get("label", "")})
            except (OSError, ValueError):
                continue
        return out

    def read(self, printer_id, name):
        if not FILE_RE.match(name or ""):
            raise ValueError("Bad file name")
        return json.loads((self._dir(printer_id) / name).read_text(encoding="utf-8"))

    def delete(self, printer_id, name):
        if not FILE_RE.match(name or ""):
            raise ValueError("Bad file name")
        (self._dir(printer_id) / name).unlink()

    def save(self, printer, grid):
        d = self._dir(printer["id"])
        d.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().astimezone()
        stem = stamp.strftime("%Y-%m-%d-%H%M%S-bed-mesh")
        path, n = d / f"{stem}.json", 1
        while path.exists():
            path, n = d / f"{stem}-{n}.json", n + 1
        z = [[round(grid["points"][(x, y)], 4) for x in grid["xs"]] for y in grid["ys"]]
        values = [v for row in z for v in row]
        data = {
            "schema_version": 1,
            "printer": printer["name"],
            "printer_model": "Elegoo Centauri Carbon 2",
            "printer_profile_id": printer["id"],
            "captured_at": stamp.isoformat(timespec="seconds"),
            "units": "mm",
            "plate_width_mm": BUILD_X, "plate_height_mm": BUILD_Y,
            "x_mm": grid["xs"], "y_mm": grid["ys"], "z_mm": z,
            "capture": {
                "source": "MQTT api_status status-stream reconstruction (Printer Hub)",
                "probe_phase": grid["phase"],
                "point_count": grid["count"], "expected_points": grid["expected"],
                "min_z_mm": min(values), "max_z_mm": max(values),
                "peak_to_valley_mm": round(max(values) - min(values), 4),
                "raw_messages_saved": False,
            },
            "note": "Candidate reconstruction; not compared with the printer's stored mesh.",
        }
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        return path.name


class MeshCapture:
    """Listens to a CC2 driver's status messages while armed."""

    def __init__(self, store: MeshStore):
        self.store = store
        self.lock = threading.RLock()
        self._reset("idle", "Not capturing.")

    def _reset(self, state, message):
        self.state, self.message = state, message
        self.events, self.saved_file = [], None
        self.position = {"x": None, "y": None, "z": None}
        self.sub_status = None
        self.last_sig = None
        self.last_motion = 0.0
        self.started = 0.0
        self.printer = None

    def arm(self, printer):
        with self.lock:
            if self.state == "listening":
                return
            self._reset("listening", "Armed. Start Auto Bed Leveling on the printer's touchscreen.")
            self.printer, self.started = dict(printer), time.monotonic()

    def cancel(self):
        with self.lock:
            if self.state == "listening":
                self._reset("idle", "Capture cancelled; nothing was saved.")

    def feed(self, result):
        """Called with each status `result` dict (full or delta)."""
        with self.lock:
            if self.state != "listening":
                return
            ms = result.get("machine_status")
            if isinstance(ms, dict) and "sub_status" in ms:
                self.sub_status = ms.get("sub_status")
            move = result.get("gcode_move_inf") or result.get("gcode_move")
            if not isinstance(move, dict):
                return
            for k in ("x", "y", "z"):
                v = move.get(k)
                if isinstance(v, (int, float)) and math.isfinite(v):
                    self.position[k] = float(v)
            if self.sub_status is None or any(self.position[k] is None for k in "xyz"):
                return
            sig = (self.sub_status, round(self.position["x"], 2),
                   round(self.position["y"], 2), round(self.position["z"], 3))
            if sig != self.last_sig:
                self.events.append({**self.position, "phase": self.sub_status})
                self.last_sig, self.last_motion = sig, time.monotonic()

    def tick(self):
        """Called about once a second; auto-finishes or times out."""
        with self.lock:
            if self.state != "listening":
                return
            now = time.monotonic()
            if now - self.started > MAX_CAPTURE_SECONDS:
                return self._reset("error", "Capture timed out after 90 minutes; nothing was saved.")
            if not self.last_motion and now - self.started > MAX_WAIT_FOR_PROBE_SECONDS:
                return self._reset("error", "No probing movement within 15 minutes. Arm again when ready.")
            grid = reconstruct(self.events)
            if (grid["complete"] and grid["count"] >= EXPECTED_POINTS
                    and now - self.last_motion >= AUTO_FINISH_QUIET_SECONDS):
                self._save(grid)

    def finish(self):
        with self.lock:
            if self.state != "listening":
                raise ValueError("There is no active capture.")
            grid = reconstruct(self.events)
            if not grid["complete"]:
                raise ValueError(f"The grid isn't complete yet ({grid['count']} points so far).")
            self._save(grid)

    def _save(self, grid):
        name = self.store.save(self.printer, grid)
        self.state, self.saved_file = "complete", name
        self.message = f"{grid['count']}-point mesh captured and saved."

    def snapshot(self):
        with self.lock:
            grid = reconstruct(self.events) if self.state == "listening" else None
            return {
                "state": self.state, "message": self.message, "saved_file": self.saved_file,
                "points": grid["count"] if grid else None,
                "expected": EXPECTED_POINTS,
                "live": ({"xs": grid["xs"], "ys": grid["ys"],
                          "z": [[grid["points"].get((x, y)) for x in grid["xs"]] for y in grid["ys"]]}
                         if grid and grid["count"] else None),
            }
