"""Starting prints on Bambu Lab printers: AMS state, sliced .3mf files, and the
project_file command with filament-to-slot mapping.

Protocol notes come from Bambu Studio's own source (SelectMachine.cpp: how
ams_mapping and ams_mapping2 are built), the ha-bambulab integration (file URLs,
flat slot numbering, AMS nozzle bits, recorded H2D/H2S reports) and OpenBambuAPI.
"""
import re
import zipfile
from xml.etree import ElementTree

# Flat slot numbers used by print.ams_mapping:
#   regular AMS unit u (0-3), tray t (0-3) -> u * 4 + t
#   AMS HT unit 128-135 (one tray)          -> 16 + (u - 128)
#   external spool                          -> 254 / 255 (not part of ams_mapping)
EXT_MAIN, EXT_DEPUTY = 255, 254
LEGACY_SDCARD = ("X1", "P1", "A1")          # these take file:///sdcard/<name>
LEGACY_SERIAL_PREFIXES = ("00M", "00W", "03W", "01S", "01P", "030", "039")
NOZZLE_NAMES = {0: "right", 1: "left"}


def flat_slot(ams_id, tray_id):
    if ams_id in (EXT_MAIN, EXT_DEPUTY):
        return ams_id
    if 128 <= ams_id < 136:
        return 16 + (ams_id - 128)
    return ams_id * 4 + tray_id


def _hex(value):
    try:
        return int(value, 16) if isinstance(value, str) else int(value)
    except (TypeError, ValueError):
        return None


def _color(c):
    c = (c or "").strip().lstrip("#")
    return "#" + c[:6] if re.fullmatch(r"[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?", c) else ""


def merge_ams(old, new):
    """AMS reports can be partial: merge units by id and trays by id."""
    if not isinstance(new, dict):
        return old
    out = dict(old or {})
    for k, v in new.items():
        if k != "ams":
            out[k] = v
    if isinstance(new.get("ams"), list):
        units = {str(u.get("id")): dict(u) for u in (out.get("ams") or []) if isinstance(u, dict)}
        for u in new["ams"]:
            if not isinstance(u, dict):
                continue
            cur = units.setdefault(str(u.get("id")), {})
            trays = {str(t.get("id")): dict(t) for t in cur.get("tray") or [] if isinstance(t, dict)}
            for k, v in u.items():
                if k != "tray":
                    cur[k] = v
            for t in u.get("tray") or []:
                if isinstance(t, dict):
                    trays.setdefault(str(t.get("id")), {}).update(t)
            if trays:
                cur["tray"] = [trays[k] for k in sorted(trays, key=lambda x: int(x) if x.isdigit() else 99)]
        out["ams"] = [units[k] for k in sorted(units, key=lambda x: int(x) if x.isdigit() else 999)]
    return out


def ams_overview(raw, dual_nozzle):
    """AMS units, trays and external spools in the shape the page uses for CANVAS."""
    ams = raw.get("ams") or {}
    units = []
    letters = "ABCDEFGH"
    for u in ams.get("ams") or []:
        if not str(u.get("id", "")).isdigit():
            continue
        uid = int(u["id"])
        info = _hex(u.get("info"))
        nozzle = NOZZLE_NAMES.get((info >> 8) & 0xF) if (dual_nozzle and info is not None) else None
        ht = 128 <= uid < 136
        label = f"HT-{letters[uid - 128]}" if ht else letters[uid] if uid < len(letters) else str(uid)
        trays = []
        for t in u.get("tray") or []:
            tid = int(t["id"]) if str(t.get("id", "")).isdigit() else None
            if tid is None:
                continue
            ttype = (t.get("tray_type") or "").strip()
            trays.append({
                "canvas_id": uid, "tray_id": tid, "slot": flat_slot(uid, tid),
                "label": label if ht else f"{label}{tid + 1}",
                "type": ttype, "name": (t.get("tray_sub_brands") or "").strip(),
                "brand": "", "color": _color(t.get("tray_color")), "loaded": bool(ttype), "nozzle": nozzle,
            })
        units.append({"canvas_id": uid, "connected": True, "label": f"AMS {label}", "nozzle": nozzle, "trays": trays})
    # External spool(s): vt_tray on single-nozzle printers, vir_slot on the H2 series.
    ext = []
    slots = raw.get("vir_slot") if isinstance(raw.get("vir_slot"), list) else (
        [raw["vt_tray"]] if isinstance(raw.get("vt_tray"), dict) else [])
    for v in slots:
        vid = int(v["id"]) if str(v.get("id", "")).isdigit() else EXT_MAIN
        if vid not in (EXT_MAIN, EXT_DEPUTY):
            vid = EXT_MAIN
        ttype = (v.get("tray_type") or "").strip()
        nozzle = ("right" if vid == EXT_MAIN else "left") if dual_nozzle else None
        ext.append({
            "canvas_id": vid, "tray_id": 0, "slot": vid,
            "label": "Ext",
            "type": ttype, "name": (v.get("tray_sub_brands") or "").strip(), "brand": "",
            "color": _color(v.get("tray_color")), "loaded": bool(ttype), "nozzle": nozzle,
        })
    if ext:
        units.append({"canvas_id": EXT_MAIN, "connected": True, "label": "External spool", "nozzle": None, "trays": ext})
    return {"units": units, "auto_refill": None}


# ------------------------------------------------------------------ sliced .3mf files
def read_3mf(path):
    """Plates and the filaments each one uses, from Metadata/slice_info.config."""
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        try:
            root = ElementTree.fromstring(z.read("Metadata/slice_info.config"))
        except KeyError:
            raise ValueError("This .3mf isn't sliced. In Bambu Studio, use File › Export › "
                             "Export plate sliced file, then upload that.") from None
        plates = []
        for plate in root.findall("plate"):
            meta = {m.get("key"): m.get("value") for m in plate.findall("metadata")}
            try:
                index = int(meta.get("index") or 0)
            except ValueError:
                continue
            if f"Metadata/plate_{index}.gcode" not in names:
                continue  # plate wasn't sliced into this file
            # Dual-nozzle files: one entry per project filament, 1 = left nozzle, 2 = right nozzle
            # (Bambu Studio's FilamentMapNozzleId). Single-nozzle printers ignore it.
            fmap = (meta.get("filament_maps") or "").split()
            filaments = []
            for f in plate.findall("filament"):
                try:
                    fid = int(f.get("id"))
                except (TypeError, ValueError):
                    continue
                side = fmap[fid - 1] if 0 <= fid - 1 < len(fmap) else ""
                filaments.append({
                    "t": fid - 1, "name": (f.get("type") or "").strip(), "color": _color(f.get("color")),
                    "used_g": float(f.get("used_g") or 0), "tray_info_idx": f.get("tray_info_idx") or "",
                    "nozzle": {"1": "left", "2": "right"}.get(side),
                })
            plates.append({
                "index": index, "name": meta.get("plate_name") or "",
                "prediction_s": int(float(meta.get("prediction") or 0)),
                "weight_g": float(meta.get("weight") or 0),
                "thumb": f"Metadata/plate_{index}.png" in names,
                "filaments": sorted(filaments, key=lambda x: x["t"]),
            })
        if not plates:
            raise ValueError("This .3mf has no sliced plates. In Bambu Studio, use File › Export › "
                             "Export plate sliced file, then upload that.")
        return sorted(plates, key=lambda p: p["index"])


def read_plate_image(path, index):
    with zipfile.ZipFile(path) as z:
        return z.read(f"Metadata/plate_{int(index)}.png")


# ------------------------------------------------------------------ print command
def is_legacy(model, serial):
    m = (model or "").upper()
    if m:
        return any(k in m for k in LEGACY_SDCARD)
    return (serial or "").upper().startswith(LEGACY_SERIAL_PREFIXES)


def project_file_command(name, plate, mapping, filament_count, *, model="", serial="",
                         leveling=True, flow_cali=False, timelapse=False):
    """mapping: {filament index (0-based): (ams_id, tray_id)}; unmapped filaments get -1."""
    url = f"file:///sdcard/{name}" if is_legacy(model, serial) else f"ftp:///{name}"
    v0, v2 = [], []
    for i in range(filament_count):
        if i in mapping:
            ams_id, tray_id = mapping[i]
            slot = flat_slot(ams_id, tray_id)
            v0.append(-1 if slot in (EXT_MAIN, EXT_DEPUTY) else slot)
            v2.append({"ams_id": ams_id, "slot_id": tray_id})
        else:
            v0.append(-1)
            v2.append({"ams_id": 255, "slot_id": 255})
    use_ams = any(s >= 0 for s in v0)
    subtask = re.sub(r"(\.gcode)?\.3mf$", "", name, flags=re.I)
    return {"print": {
        "sequence_id": "0", "command": "project_file",
        "param": f"Metadata/plate_{int(plate)}.gcode", "url": url, "md5": "",
        "project_id": "0", "profile_id": "0", "task_id": "0", "subtask_id": "0",
        "subtask_name": subtask, "bed_type": "auto",
        "timelapse": bool(timelapse),
        "bed_leveling": bool(leveling), "bed_levelling": bool(leveling), "auto_bed_leveling": 1 if leveling else 0,
        "flow_cali": bool(flow_cali), "extrude_cali_flag": 1 if flow_cali else 0,
        "vibration_cali": False, "layer_inspect": False,
        "use_ams": use_ams, "ams_mapping": v0, "ams_mapping2": v2,
    }}
