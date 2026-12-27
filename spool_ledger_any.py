# /// script
# requires-python = ">=3.12"
#
# [tool.orcaslicer.plugin]
# name = "Spool Ledger"
# description = "Tracks how much filament is left on each spool. Deducts the sliced weight when a print is sent, with undo."
# author = "cooper645"
# version = "0.5.1"
# ///
"""Spool Ledger: per-spool filament tracking for OrcaSlicer 2.5 and later.

How a print is measured
    Just before Orca sends a print it writes the job as a .3mf in its temp folder. That file lists the
    grams, colour and preset of every filament on the plate, purge included. The plugin reads it on
    PrintJobStarted and deducts on PrintJobFinished, which means "sent", not "print completed".

How a stopped print is measured
    The sent .3mf also holds the G-code. When the print is sent, profile_from_3mf() works out how much of
    each filament is used by the start of every layer and at every percent of progress. If the print then
    fails or is stopped, the last layer the printer reported tells what each filament really used. The
    layer comes from Orca's log too, see read_stop(). When it is not known, the user is asked.

What Orca does not expose
    The AMS slot picked in the send dialog. Filaments are matched to spools by preset and colour, and a
    filament without a spool waits in the page for the user instead of being guessed.
    The filaments loaded in the AMS. Orca 2.5 has no call for them, but it writes them to its log
    whenever the printer reports, so read_ams() takes them from there. If that ever stops, only the list
    of AMS filaments disappears; tracking does not depend on it.

Locking rule: never call orca.host.ui while holding Ledger.lock. A worker thread that waits for the UI
thread while the UI thread waits for the lock would hang the app.
"""
import colorsys
import hashlib
import json
import math
import os
import re
import threading
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
import zlib
from datetime import datetime

import orca

DATA_FILE = "spool_ledger.json"
ICON_FILE = "spools_tab.svg"
SCHEMA = 1
FRESH_SECONDS = 600          # a job file older than this belongs to some earlier print
FAILED_WINDOW = 3 * 86400    # how long a sent print may still be reported as failed
NEAR_COLOR = 48              # RGB distance at which two colours still count as the same filament
LOG_TAILS = (1 << 20, 1 << 24)  # how much of the end of Orca's log to search, then to retry with
PROFILES_KEPT = 10           # how many of the newest prints can still be charged by layer
GCODE_CHUNK = 1 << 23
GCODE_EDGE = 1024 * 1024     # the config is at one end of a G-code file and the totals at the other


# ---------------------------------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------------------------------

def norm_color(value):
    """'#rrggbb' or '#rrggbbaa' -> '#RRGGBB'; anything else -> ''."""
    match = re.fullmatch(r"#?([0-9a-fA-F]{6})(?:[0-9a-fA-F]{2})?", str(value or "").strip())
    return "#" + match.group(1).upper() if match else ""


def norm_preset(value):
    return " ".join(str(value or "").split()).casefold()


def color_gap(one, two):
    if not one or not two:
        return 442      # as far apart as black and white
    a, b = ([int(c[i:i + 2], 16) for i in (1, 3, 5)] for c in (one, two))
    return sum((x - y) ** 2 for x, y in zip(a, b)) ** 0.5


def is_type(item, kind):
    """Whether a spool or filament is of a type such as 'PETG', going by its preset name if need be."""
    if item.get("type"):
        return item["type"].casefold() == kind.casefold()
    return bool(kind) and kind.casefold() in norm_preset(item["preset"]).split()


def color_name(color):
    if not color:
        return ""
    hue, light, strength = colorsys.rgb_to_hls(*(int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)))
    if light < 0.13:
        return "Black"
    if light > 0.93:
        return "White"
    if strength < 0.15:
        return "Grey"
    if 15 <= hue * 360 < 45 and light < 0.4:
        return "Brown"
    for limit, name in ((15, "Red"), (42, "Orange"), (70, "Yellow"), (165, "Green"), (195, "Cyan"),
                        (255, "Blue"), (290, "Purple"), (345, "Pink"), (361, "Red")):
        if hue * 360 < limit:
            return name


def to_grams(value, what="Weight"):
    try:
        grams = float(str(value).strip().replace(",", "."))
    except ValueError:
        raise UserError(f"{what} must be a number of grams.") from None
    if not 0 <= grams <= 100000:
        raise UserError(f"{what} must be between 0 and 100000 g.")
    return round(grams, 2)


def show(grams):
    return f"{grams:.2f}".rstrip("0").rstrip(".") + " g"


def new_id():
    return uuid.uuid4().hex[:12]


def device_tag(device_id):
    """Enough to recognise the same printer again without storing its serial number."""
    return hashlib.sha256(device_id.encode()).hexdigest()[:16] if device_id else ""


class UserError(Exception):
    """A problem to show in the page as it is worded."""


# ---------------------------------------------------------------------------------------------------
# Reading what a print uses
# ---------------------------------------------------------------------------------------------------

def temp_roots():
    """Where OrcaSlicer 2.5+ keeps the files of the open project."""
    base = next((os.environ[k] for k in ("TMPDIR", "TMP", "TEMP") if os.environ.get(k)), "/tmp")
    base = base.rstrip("/\\") or base
    if hasattr(os, "getuid"):
        base = os.path.join(base, f"orcaslicer_{os.getuid()}")
    return [os.path.join(base, "orcaslicer_model"), os.path.join(base, "calib")]


def _subdirs(path):
    try:
        with os.scandir(path) as entries:
            return [e.path for e in entries if e.is_dir(follow_symlinks=False)]
    except OSError:
        return []


def find_job_file(known_dirs, used, now):
    """The newest .3mf written for sending, or None. `used` holds the ones already accounted for."""
    models, calib = temp_roots()
    folders = set(known_dirs) | {calib}
    for day in _subdirs(models):
        for project in _subdirs(day):
            folders.add(os.path.join(project, "Metadata"))
    best = None
    for folder in folders:
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if not entry.name.endswith(".3mf") or entry.name.endswith("_config.3mf"):
                        continue
                    stamp = entry.stat().st_mtime_ns
                    if now - stamp / 1e9 > FRESH_SECONDS or (entry.path, stamp) in used:
                        continue
                    if best is None or stamp > best[1]:
                        best = (entry.path, stamp)
        except OSError:
            continue
    return best


def usage_from_3mf(path):
    """[{slot, type, preset, color, grams}] for every filament used by the plates in a sent .3mf."""
    with zipfile.ZipFile(path) as archive:
        root = ET.fromstring(archive.read("Metadata/slice_info.config"))
        try:
            config = json.loads(archive.read("Metadata/project_settings.config"))
        except (KeyError, ValueError):
            config = {}
    presets = config.get("filament_settings_id") or []
    if isinstance(presets, str):
        presets = split_config_strings(presets)
    lines = {}
    # A single-plate job holds one <plate>; "print all plates" holds every plate, and prints them all.
    for node in root.iter("filament"):
        slot = int(node.get("id", "0"))
        grams = float(node.get("used_g", "0"))
        if slot < 1 or grams <= 0:
            continue
        line = lines.setdefault(slot, {
            "slot": slot,
            "type": node.get("type", ""),
            "preset": presets[slot - 1] if slot <= len(presets) else "",
            "color": norm_color(node.get("color")),
            "grams": 0.0,
        })
        line["grams"] = round(line["grams"] + grams, 2)
    return [lines[slot] for slot in sorted(lines)]


GCODE_MARK = re.compile(rb"^[ \t]*(?:T(\d+)|M73 L(\d+)|M73 P(\d+)|; (FLUSH_START|FLUSH_END))", re.MULTILINE)
GCODE_EXTRUDE = re.compile(rb"^[ \t]*G[0-3] [^;\nE]*[XYIJ][^;\nE]*E(\.?\d[\d.]*)", re.MULTILINE)
GCODE_FEED = re.compile(rb"^[ \t]*G[01] E(\.?\d[\d.]*)", re.MULTILINE)


def profile_from_3mf(path):
    """How far each filament of a sent .3mf is used up as the print goes on, or None if that is not certain.

    {"layers": {slot: shares}, "percent": {slot: shares}}: entry n is the share of the filament's total used
    when layer n+1, or n percent, begins, and the last entry is 1. It counts the way Orca's GCodeProcessor
    does, and is only trusted if it arrives at the lengths Orca wrote in the file.
    """
    with zipfile.ZipFile(path) as archive:
        plates = [name for name in archive.namelist() if re.fullmatch(r"Metadata/plate_\d+\.gcode", name)]
        if len(plates) != 1:
            return None
        root = ET.fromstring(archive.read("Metadata/slice_info.config"))
        totals = {int(n.get("id", "0")): float(n.get("used_m", "0")) * 1000 for n in root.iter("filament")}
        config = json.loads(archive.read("Metadata/project_settings.config"))
        volume, width = (float((config.get(key) or [default])[0])
                         for key, default in (("nozzle_volume", 0), ("filament_diameter", 1.75)))
        with archive.open(plates[0]) as handle:
            used, layers, percent = _measure(handle, volume / (math.pi / 4 * width ** 2))
    slots = [slot for slot, length in totals.items() if length > 0]
    if not slots or any(abs(used.get(slot, 0) - totals[slot]) > max(20, 0.01 * totals[slot]) for slot in slots):
        return None
    return {kind: {str(slot): [round(min(1, at.get(slot, 0) / used[slot]), 4) for at in marks] + [1]
                   for slot in slots} if marks else {}
            for kind, marks in (("layers", layers), ("percent", percent))}


def _measure(handle, nozzle_mm):
    """({slot: mm}, [the same as each layer begins], [the same as each percent begins]) of a G-code file."""
    used, layers, percent = {}, [], []
    slot = before = None
    left = 0.0          # of the previous filament in the nozzle, which is flushed out first
    flushing, by_layer = False, True

    def feed(text, start, end):
        nonlocal left
        length = sum(map(float, GCODE_EXTRUDE.findall(text, start, end)))
        if flushing:
            for value in GCODE_FEED.findall(text, start, end):
                old = min(left, float(value)) if before else 0
                left -= old
                if old:
                    used[before] = used.get(before, 0) + old
                length += float(value) - old
        if slot and length:
            used[slot] = used.get(slot, 0) + length

    rest = b""
    while True:
        chunk = handle.read(GCODE_CHUNK)
        text = rest + chunk
        cut = text.rfind(b"\n") + 1 if chunk else len(text)
        text, rest = text[:cut], text[cut:]
        at = 0
        for mark in GCODE_MARK.finditer(text):
            feed(text, at, mark.start())
            at = mark.end()
            tool, layer, done, flush = mark.groups()
            if tool:
                if int(tool) < 255 and int(tool) + 1 != slot:      # higher numbers are printer commands
                    before, slot, left = slot, int(tool) + 1, nozzle_mm
            elif flush:
                flushing = flush == b"FLUSH_START"
            elif layer:
                by_layer = by_layer and int(layer) > len(layers)      # else objects are printed one by one
                layers += [dict(used)] * (int(layer) - len(layers))
            else:
                percent += [dict(used)] * (int(done) + 1 - len(percent))
        feed(text, at, len(text))
        if not chunk:
            return used, layers if by_layer else [], percent


def split_config_strings(text):
    """Split Orca's serialised string list: values joined by ';', quoted and escaped when needed."""
    values, current, quoted, i = [], [], False, 0
    while i < len(text):
        char = text[i]
        if quoted and char == "\\" and i + 1 < len(text):
            i += 1
            current.append({"n": "\n", "r": "\r"}.get(text[i], text[i]))
        elif char == '"':
            quoted = not quoted
        elif char == ";" and not quoted:
            values.append("".join(current))
            current = []
        else:
            current.append(char)
        i += 1
    values.append("".join(current))
    return values


def usage_from_gcode(path):
    """The same list as usage_from_3mf(), read from the comments of a freshly sliced G-code file."""
    with open(path, "rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        handle.seek(0)
        text = handle.read(GCODE_EDGE)
        if size > GCODE_EDGE:
            handle.seek(max(GCODE_EDGE, size - GCODE_EDGE))
            text += b"\n" + handle.read()
    text = text.decode("utf-8", "replace")

    def comment(key):
        match = re.search(rf"^; {re.escape(key)} = ?(.*?)\r?$", text, re.MULTILINE)
        return match.group(1) if match else ""

    presets = split_config_strings(comment("filament_settings_id"))
    colors = split_config_strings(comment("filament_colour"))
    types = split_config_strings(comment("filament_type"))
    lines = []
    for index, value in enumerate(comment("filament used [g]").split(",")):
        try:
            grams = float(value)
        except ValueError:
            continue
        if grams > 0:
            lines.append({
                "slot": index + 1,
                "type": types[index] if index < len(types) else "",
                "preset": presets[index] if index < len(presets) else "",
                "color": norm_color(colors[index]) if index < len(colors) else "",
                "grams": round(grams, 2),
            })
    return lines


def spool_name(item):
    """A name the user can live with: the preset without its printer part, else 'Black PETG'."""
    return item.get("preset", "").split(" @")[0].strip() or \
        f"{color_name(item['color'])} {item.get('type') or 'filament'}".strip()


def parse_inventory_export(text):
    """Rows from a Filament Inventory JSON export, which holds one balance per preset."""
    try:
        data = json.loads(text)
    except ValueError:
        raise UserError("That is not a JSON file.") from None
    materials = data.get("materials") if isinstance(data, dict) else None
    if not isinstance(materials, dict) or not materials:
        raise UserError("No filaments found. Expected a Filament Inventory export with a \"materials\" list.")
    colors = data.get("colors") if isinstance(data.get("colors"), dict) else {}
    rows = []
    for preset, entry in materials.items():
        raw = entry.get("remaining_g") if isinstance(entry, dict) else entry
        try:
            remaining = to_grams(raw)
        except UserError:
            continue
        color = colors.get(preset)
        rows.append({
            "preset": preset,
            "name": preset.split(" @")[0].strip() or preset,
            "color": norm_color(color.get("color") if isinstance(color, dict) else color),
            "remaining": remaining,
        })
    if not rows:
        raise UserError("The file has filaments, but none with a readable weight.")
    return rows


# ---------------------------------------------------------------------------------------------------
# Reading what is loaded in the AMS
# ---------------------------------------------------------------------------------------------------

TRAY_LINE = re.compile(rb"build_filament_ams_list: name (\S+) setting_id .*? type (.*?) color (\S*)\s*$", re.MULTILINE)
TRAY_COUNT = re.compile(rb"load_ams_list: (\d+) items")


def orca_logs(storage):
    """The log files of the running Orca, newest first."""
    head = os.path.abspath(storage)
    while os.path.basename(head) != "orca_plugins":
        parent = os.path.dirname(head)
        if parent == head:
            return []
        head = parent
    folder, mine = os.path.join(os.path.dirname(head), "log"), f"_{os.getpid()}.log"
    with os.scandir(folder) as entries:
        found = [(e.stat().st_mtime_ns, e.path) for e in entries if e.name.startswith("debug_") and mine in e.name]
    return [path for _stamp, path in sorted(found, reverse=True)]


def read_ams(storage):
    """(trays, why). Trays are [{slot, type, color}] as the printer last reported them, with type "" for a
    slot that is empty or has no filament set. Without any, `why` tells the user which step is missing.
    """
    try:
        logs = orca_logs(storage)
        if not logs:
            return [], "Your AMS can't be shown: Orca is not keeping a log in its data folder."
        for path in logs:
            with open(path, "rb") as handle:
                size = handle.seek(0, os.SEEK_END)
                for tail in LOG_TAILS:
                    handle.seek(max(0, size - tail))
                    text = handle.read(tail)
                    counts = list(TRAY_COUNT.finditer(text))
                    if counts:
                        count = int(counts[-1].group(1))
                        if not count:
                            return [], "Your AMS can't be shown: Orca is not connected to a printer with an AMS. " \
                                       "Select your printer on the Device page."
                        rows = list(TRAY_LINE.finditer(text, 0, counts[-1].start()))
                        if len(rows) >= count:
                            return _numbered([_tray(*row.groups()) for row in rows[len(rows) - count:]]), ""
                    if tail >= size:
                        break
                if counts:
                    return [], "Your AMS can't be shown: this version of Orca logs it in a form the plugin can't read."
        if not _logs_info(logs[-1], logs[0]):
            return [], "Your AMS can't be shown yet because Orca's log level is too low. In Orca, open Help > " \
                       "Troubleshoot Center and set Log level to info. The list appears here within a few seconds."
        return [], "Waiting for your printer to report its AMS. Check that it is selected and online on the Device page."
    except (OSError, ValueError) as error:
        return [], f"Your AMS can't be shown: Orca's log could not be read ({error})."


def _numbered(trays):
    """Printers with two nozzles report two external spools under one name."""
    outside = [tray for tray in trays if tray["slot"] == "External"]
    for number, tray in enumerate(outside if len(outside) > 1 else [], 1):
        tray["slot"] = f"External {number}"
    return trays


def _logs_info(oldest, newest):
    """Whether Orca logs at "info" or finer, the level of the tray lines.

    Every run starts at info and switches to the user's level once the settings are loaded. Profiles that
    began with Orca 2.0 to 2.3 have "warning" saved, the default of the time. So the first lines prove
    nothing: look for one written after the plugin system started, or well after the first line.
    """
    with open(oldest, "rb") as handle:
        head = handle.read(LOG_TAILS[1])
    if b"[AUDIT] CPython audit hook installed" in head:
        return True
    with open(newest, "rb") as handle:
        handle.seek(max(0, handle.seek(0, os.SEEK_END) - LOG_TAILS[0]))
        times = re.findall(rb"^\[(?:info|debug|trace)\]\s+(\S+ \d\d:\d\d:\d\d)", handle.read(), re.MULTILINE)
    first = re.search(rb"^\[\w+\]\s+(\S+ \d\d:\d\d:\d\d)", head, re.MULTILINE)
    if not times or not first:
        return False
    start, last = (datetime.fromisoformat(t.decode()) for t in (first.group(1), times[-1]))
    return (last - start).total_seconds() > 60


def _tray(slot, kind, color):
    slot, kind, color = (v.decode("utf-8", "replace").strip() for v in (slot, kind, color))
    clear = len(color) == 8 and color.endswith("00")
    return {"slot": "External" if slot == "Ext" else slot, "type": kind, "color": "" if clear else norm_color(color)}


def read_stop(storage, device_id):
    """(layer, percent) at which the printer's last print stopped, as far as it reported them, else None.

    Orca logs every report of the printer. Those that come before and after a print can still hold the
    numbers of another one, so only what was reported while printing counts.
    """
    line = re.compile(rb"parse_json: dev_id=" + re.escape(device_id.encode()) + rb",[^\n]*? playload=(\{.*)")
    try:
        for path in orca_logs(storage):
            with open(path, "rb") as handle:
                handle.seek(max(0, handle.seek(0, os.SEEK_END) - LOG_TAILS[1]))
                text = handle.read()
            state, seen = "", {}
            for match in line.finditer(text):
                if not re.search(rb'"(?:gcode_state|layer_num|mc_percent)"', match.group(1)):
                    continue
                try:
                    report = json.loads(match.group(1)).get("print")
                except ValueError:
                    continue
                if not isinstance(report, dict) or report.get("command", "push_status") != "push_status":
                    continue
                new = report.get("gcode_state", state)
                running = new in ("RUNNING", "PAUSE")
                if running and state not in ("", "RUNNING", "PAUSE"):
                    seen = {}
                if running or not new or (new == "FAILED" and not state):      # the last: Orca was closed meanwhile
                    seen.update({key: report[key] for key in ("layer_num", "mc_percent") if key in report})
                elif new not in ("FAILED", state):
                    seen = {}
                state = new
            if state:
                return tuple(int(seen.get(key) or 0) or None for key in ("layer_num", "mc_percent"))
    except (OSError, ValueError, TypeError) as error:
        print(f"Spool Ledger: could not read where the print stopped: {error}")
    return None, None


# ---------------------------------------------------------------------------------------------------
# The ledger
# ---------------------------------------------------------------------------------------------------

class Ledger:
    """Spools and prints, kept in one JSON file.

    A balance is never stored. It is the last weight the user entered (base_g at base_at) minus every
    print line charged to the spool since then, so undoing, re-assigning or correcting a print can
    never leave a balance out of step, and entering a new weight settles everything before it.
    """

    def __init__(self, folder):
        self.lock = threading.RLock()
        self.path = os.path.join(folder, DATA_FILE)
        self.notice = ""
        self.data = self._load()

    # -- storage --------------------------------------------------------------------------------

    @staticmethod
    def _empty():
        return {"schema": SCHEMA, "spools": [], "jobs": [], "links": {}, "low_g": 100, "theme": "system"}

    @staticmethod
    def _read(path):
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict) or not isinstance(data.get("spools"), list) \
                or not isinstance(data.get("jobs"), list):
            raise ValueError("not a spool ledger")
        if data.get("schema", 0) > SCHEMA:
            raise UserError("The saved spools come from a newer Spool Ledger. Update the plugin to open them.")
        for spool in data["spools"]:      # files from 0.1 kept an AMS slot instead
            spool.setdefault("in_use", bool(spool.pop("slot", "")))
            spool.setdefault("type", "")
        return {**Ledger._empty(), **data}

    def _load(self):
        if os.path.exists(self.path):
            try:
                return self._read(self.path)
            except (OSError, ValueError):
                kept = f"{self.path}.damaged-{int(time.time())}"
                os.replace(self.path, kept)
                self.notice = f"The spool file was damaged and is kept as {os.path.basename(kept)}."
        if os.path.exists(self.path + ".bak"):
            try:
                data = self._read(self.path + ".bak")
                self.notice = (self.notice + " Restored the previous save; check the last print.").strip()
                return data
            except (OSError, ValueError):
                pass
        elder = None if self.notice else self._find_other_copy()
        if elder:
            try:
                data = self._read(elder)
                self.notice = "Copied your spools from the other installed copy of Spool Ledger. " \
                              "Keep only one copy active, or prints are tracked twice."
                return data
            except (OSError, ValueError):
                pass
        return self._empty()

    def _find_other_copy(self):
        """Orca stores data per install, so moving from a local file to the plugin hub starts empty."""
        head = os.path.dirname(self.path)
        while os.path.basename(head) != "plugin_data":
            parent = os.path.dirname(head)
            if parent == head:
                return None
            head = parent
        found = []
        for folder, _dirs, files in os.walk(head):
            path = os.path.join(folder, DATA_FILE)
            if DATA_FILE in files and path != self.path:
                found.append((os.stat(path).st_mtime, path))
        return max(found)[1] if found else None

    def save(self):
        temp = self.path + ".tmp"
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(self.data, handle, indent=1, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        if os.path.exists(self.path):
            os.replace(self.path, self.path + ".bak")
        os.replace(temp, self.path)

    # -- balances -------------------------------------------------------------------------------

    def spool(self, spool_id):
        for spool in self.data["spools"]:
            if spool["id"] == spool_id:
                return spool
        raise UserError("That spool no longer exists.")

    def job(self, job_id):
        for job in self.data["jobs"]:
            if job["id"] == job_id:
                return job
        raise UserError("That print no longer exists.")

    @staticmethod
    def counts(job, line, spool):
        """False once a newer weight was entered for the spool: that weight already includes the print."""
        return max(job["at"], line.get("assigned_at", 0)) >= spool["base_at"]

    @staticmethod
    def used(job, line):
        """Grams of a line that count: all of it, or for a stopped print what this filament used until then."""
        return line["grams"] * line.get("share", job["fraction"])

    def remaining(self, spool):
        used = sum(self.used(job, line)
                   for job in self.data["jobs"] for line in job["lines"]
                   if line.get("spool") == spool["id"] and self.counts(job, line, spool))
        return round(spool["base_g"] - used, 2)

    # -- matching -------------------------------------------------------------------------------

    @staticmethod
    def link_key(line):
        return f"{norm_preset(line['preset'])}|{line['color']}"

    def _current(self, twins):
        """Which of several identical spools a print uses: the one the user picked, else the last used."""
        filled = [s for s in twins if self.remaining(s) > 0] or twins
        used = {}
        for job in self.data["jobs"]:
            for line in job["lines"]:
                used[line.get("spool")] = job["at"]
        return max(filled, key=lambda s: (s["in_use"], used.get(s["id"], 0), -s["created_at"]))["id"]

    @staticmethod
    def _same(spool, line):
        """Same filament, colour aside. A spool added from the AMS has a type until a print names its preset."""
        if spool["preset"] and line["preset"]:
            return norm_preset(spool["preset"]) == norm_preset(line["preset"])
        kind = spool["type"] or line.get("type")
        return bool(kind) and is_type(spool, kind) and is_type(line, kind)

    def match(self, line):
        """The spool id for a filament, or None when the user has to say."""
        active = [s for s in self.data["spools"] if not s["retired"]]
        same = [s for s in active if self._same(s, line)]
        exact = [s for s in same if line["color"] and s["color"] == line["color"]]
        if exact:
            return self._current(exact)
        linked = next((s for s in self.data["spools"] if s["id"] == self.data["links"].get(self.link_key(line))), None)
        if linked:      # a fresh spool of the same filament takes over the answer given for the old one
            twins = self._twins(linked) or ([] if linked["retired"] else [linked])
            if twins:
                return self._current(twins)
        close = [s for s in same if line["color"] and s["color"] and color_gap(s["color"], line["color"]) <= NEAR_COLOR]
        if len({s["color"] for s in close}) == 1:
            return self._current(close)
        if len(same) == 1 and not same[0]["color"]:
            return same[0]["id"]
        return None

    def matched(self, usage):
        with self.lock:
            return [{**line, "spool": self.match(line)} for line in usage]

    def _learn(self, line):
        """Fill in what the user never had to type: the preset and colour, from the first print."""
        if line["spool"]:
            spool = self.spool(line["spool"])
            for key in ("preset", "color", "type"):
                spool[key] = spool[key] or line.get(key, "")

    def _waiting_lines(self):
        for job in self.data["jobs"]:
            for index, line in enumerate(job["lines"]):
                if not line.get("spool") and not line.get("ignored") and self.used(job, line) > 0:
                    yield job, index, line

    def waiting(self):
        """Printed filaments that have no spool yet, one entry per filament."""
        with self.lock:
            groups = {}
            for job, index, line in self._waiting_lines():
                group = groups.setdefault(self.link_key(line), {
                    "job": job["id"], "line": index, "name": job["name"], "prints": 0, "grams": 0,
                    "preset": line["preset"], "type": line["type"], "color": line["color"]})
                group["prints"] += 1
                group["grams"] = round(group["grams"] + self.used(job, line), 2)
            return list(groups.values())

    def suggest(self, job_id, index, loaded):
        """The spool a waiting filament most likely came from, for the user to confirm.

        That is the closest colour of the same material, among the spools in the AMS (`loaded`) if known,
        leaving out what the same print already used for its other filaments.
        """
        with self.lock:
            line = self._line(job_id, index)
            kind = line["type"]
            taken = {other.get("spool") for other in self.job(job_id)["lines"]}
            fits = [s for s in self.data["spools"] if not s["retired"] and s["id"] not in taken and is_type(s, kind)
                    and (not loaded or s["id"] in loaded)]
            best = min(fits, key=lambda s: color_gap(s["color"], line["color"]), default=None)
            return best and best["id"]

    # -- prints ---------------------------------------------------------------------------------

    def add_job(self, name, usage, kind="print", fraction=1.0, outcome="sent", device="", profile=None):
        with self.lock:
            job = {"id": new_id(), "at": time.time(), "kind": kind, "name": name or "Untitled print",
                   "fraction": fraction, "outcome": outcome, "device": device,
                   "lines": self.matched(usage)}
            for line in job["lines"]:
                self._learn(line)
            if profile:
                job["profile"] = json.dumps(profile, separators=(",", ":"))     # one line in the saved file
            self.data["jobs"].append(job)
            for old in self.data["jobs"][:-PROFILES_KEPT]:
                old.pop("profile", None)
            self.save()
            return job

    def shortages(self, usage):
        """[(spool, needed, remaining)] for the spools that cannot cover `usage`."""
        with self.lock:
            needed = {}
            for line in self.matched(usage):
                if line["spool"]:
                    needed[line["spool"]] = needed.get(line["spool"], 0) + line["grams"]
            result = []
            for spool_id, grams in needed.items():
                spool = self.spool(spool_id)
                left = self.remaining(spool)
                if grams > left:
                    result.append((spool, round(grams, 2), left))
            return result

    def printer_state(self, device, state):
        """Follow the newest sent print. Returns it when it has just failed and is still deducted."""
        with self.lock:
            job = next((j for j in reversed(self.data["jobs"])
                        if j["kind"] == "print" and j["device"] == device), None)
            if job is None or job["outcome"] not in ("sent", "printing") \
                    or time.time() - job["at"] > FAILED_WINDOW:
                return None
            if state in ("RUNNING", "PREPARE", "PAUSE"):
                outcome = "printing"
            elif state in ("FINISH", "FAILED") and job["outcome"] == "printing":
                # Without having seen it run, these can be left over from the print before.
                outcome = "finished" if state == "FINISH" else "failed"
            else:
                return None
            if outcome == job["outcome"]:
                return None
            job["outcome"] = outcome
            self.save()
            return job if outcome == "failed" and job["fraction"] > 0 else None

    # -- edits from the page --------------------------------------------------------------------

    @staticmethod
    def _spool_fields(values):
        name = str(values.get("name") or "").strip()[:80]
        if not name:
            raise UserError("Give the spool a name.")
        return {"name": name, "preset": str(values.get("preset") or "").strip()[:200],
                "color": norm_color(values.get("color")),
                "full_g": to_grams(values.get("full_g") or 1000, "Full weight"),
                "tare_g": to_grams(values.get("tare_g") or 0, "Empty spool weight")}

    def add_spools(self, rows):
        """All or nothing, so that a typo in one weight cannot leave half of the spools added."""
        with self.lock:
            spools, now = [], time.time()
            for values in rows:
                fields = self._spool_fields(values)
                left = values.get("remaining")
                base = fields["full_g"] if left in (None, "") else to_grams(left, "Weight left")
                fields["full_g"] = max(fields["full_g"], base)
                spools.append({"id": new_id(), **fields, "type": str(values.get("type") or "")[:40],
                               "base_g": base, "base_at": now, "created_at": now, "retired": False, "in_use": False})
            self.data["spools"].extend(spools)
            for spool, values in zip(spools, rows):
                if values.get("in_use"):
                    self._put_in_use(spool)
            self.save()
            return spools

    def edit_spool(self, spool_id, values):
        with self.lock:
            spool = self.spool(spool_id)
            fields = self._spool_fields(values)
            if values.get("remaining") not in (None, ""):
                fields.update(base_g=to_grams(values["remaining"], "Weight left"), base_at=time.time())
            spool.update(fields)
            self.save()

    def _twins(self, spool):
        return [s for s in self.data["spools"] if not s["retired"] and spool["color"]
                and s["color"] == spool["color"] and self._same(s, spool)]

    def _put_in_use(self, spool):
        for twin in self._twins(spool):
            twin["in_use"] = False
        spool["in_use"] = True

    def use(self, spool_id):
        with self.lock:
            self._put_in_use(self.spool(spool_id))
            self.save()

    def load(self, spool_id, tray):
        """A spool from the shelf went into the AMS under a slightly different colour than it was added with."""
        with self.lock:
            spool = self.spool(spool_id)
            if spool["preset"] and spool["color"] and spool["color"] != tray["color"]:
                self.data["links"][self.link_key(spool)] = spool_id      # prints may still use the old colour
            spool["type"], spool["color"] = tray["type"], tray["color"] or spool["color"]
            self._put_in_use(spool)
            self.save()

    def place(self, trays):
        """The spool in each tray, or None: [spool id]. Two trays never share a spool."""
        with self.lock:
            placed, taken = [None] * len(trays), set()
            # The external holder keeps its last filament set when it is empty, so the AMS slots go first.
            for index in sorted(range(len(trays)), key=lambda i: trays[i]["slot"].startswith("External")):
                found = self.match({**trays[index], "preset": ""}) if trays[index]["type"] else None
                if found and found in taken:
                    twins = [s for s in self._twins(self.spool(found)) if s["id"] not in taken]
                    found = self._current(twins) if twins else None
                placed[index] = found
                taken.add(found)
            return placed

    def retire(self, spool_id, retired):
        with self.lock:
            spool = self.spool(spool_id)
            spool["retired"] = bool(retired)
            if retired:
                spool["in_use"] = False
            self.save()

    def delete_spool(self, spool_id):
        with self.lock:
            spool = self.spool(spool_id)
            if any(line.get("spool") == spool_id for job in self.data["jobs"] for line in job["lines"]):
                raise UserError("Prints are charged to this spool, so it can't be deleted. Mark it as finished instead.")
            self.data["spools"].remove(spool)
            self.save()

    def set_fraction(self, job_id, fraction):
        with self.lock:
            job = self.job(job_id)
            try:
                job["fraction"] = min(1.0, max(0.0, float(fraction)))
            except (TypeError, ValueError):
                raise UserError("Enter a percentage from 0 to 100.") from None
            job.pop("stop", None)
            for line in job["lines"]:
                line.pop("share", None)
            self.save()

    @staticmethod
    def _shares(job, kind):
        """[shares] for each line of the job by layer or percent, or None if they are not known."""
        known = json.loads(job.get("profile", "{}")).get(kind, {})
        shares = [known.get(str(line["slot"])) for line in job["lines"]]
        return shares if shares and all(shares) else None

    def set_stop(self, job_id, layer=None, percent=None):
        """Charge every filament what it had used when the print stopped. False if that can't be worked out."""
        with self.lock:
            job = self.job(job_id)
            for kind, at in (("layers", layer), ("percent", percent)):
                shares = self._shares(job, kind)
                # Layers count from 1 and percents from 0. The last entry is the end of the print.
                index = None if at is None else at - 1 if kind == "layers" else at
                if not shares or index is None or not 0 <= index < len(shares[0]) - 1:
                    continue
                for line, share in zip(job["lines"], shares):      # it stopped somewhere in that layer: take the middle
                    line["share"] = round((share[index] + share[index + 1]) / 2, 4)
                total = sum(line["grams"] for line in job["lines"])
                job["fraction"] = sum(self.used(job, line) for line in job["lines"]) / total
                job["stop"] = {"at": at, "of": len(shares[0]) - 1} if kind == "layers" else {"percent": at}
                self.save()
                return True
            return False

    def stop_by_hand(self, job_id, layer, percent):
        def whole(value, what):
            try:
                return int(str(value).strip())
            except ValueError:
                raise UserError(f"Enter the {what} as a whole number.") from None

        with self.lock:
            job = self.job(job_id)
            layers = self._shares(job, "layers")
            if layers and str(layer or "").strip():
                if not self.set_stop(job_id, layer=whole(layer, "layer")):
                    raise UserError(f"Enter a layer from 1 to {len(layers[0]) - 1}.")
                return
            at = whole(str(percent or "").strip().rstrip("%"), "percentage")
            if not 0 <= at <= 100:
                raise UserError("Enter a percentage from 0 to 100.")
            if at in (0, 100) or not self.set_stop(job_id, percent=at):
                self.set_fraction(job_id, at / 100)

    def _line(self, job_id, index):
        try:
            return self.job(job_id)["lines"][int(index)]
        except (IndexError, TypeError, ValueError):
            raise UserError("That print has changed. Try again.") from None

    def _alike(self, line):
        """The line itself, plus every other one that waits for the same filament."""
        if line.get("spool"):
            return [line]
        key = self.link_key(line)
        return [line] + [other for _job, _index, other in self._waiting_lines()
                         if other is not line and self.link_key(other) == key]

    def assign(self, job_id, index, spool_id):
        with self.lock:
            line, spool = self._line(job_id, index), self.spool(spool_id)
            for item in self._alike(line):
                item["spool"], item["assigned_at"] = spool_id, time.time()
            self._learn(line)
            if len(self._twins(spool)) > 1:
                self._put_in_use(spool)
            if line["preset"]:
                self.data["links"][self.link_key(line)] = spool_id
            self.save()

    def track_line(self, job_id, index, grams):
        """Start a spool from a print that is already sent. `grams` is what it held before that."""
        with self.lock:
            line = self._line(job_id, index)
            if line.get("spool"):
                raise UserError("That print already has a spool.")
            spool = self.add_spools([{"name": spool_name(line), "preset": line["preset"], "color": line["color"],
                                      "type": line["type"], "remaining": grams}])[0]
            self.assign(job_id, index, spool["id"])

    def ignore(self, job_id, index):
        with self.lock:
            for item in self._alike(self._line(job_id, index)):
                item["ignored"] = True
            self.save()

    def log_manual(self, spool_id, grams, note):
        with self.lock:
            spool = self.spool(spool_id)
            grams = to_grams(grams, "Weight used")
            if not grams:
                raise UserError("Enter how many grams were used.")
            job = {"id": new_id(), "at": time.time(), "kind": "manual",
                   "name": str(note or "").strip()[:120] or "Logged by hand",
                   "fraction": 1.0, "outcome": "manual", "device": "",
                   "lines": [{"slot": 0, "type": "", "preset": spool["preset"], "color": spool["color"],
                              "grams": grams, "spool": spool_id}]}
            self.data["jobs"].append(job)
            self.save()

    def set_low(self, grams):
        with self.lock:
            self.data["low_g"] = to_grams(grams, "Low warning")
            self.save()

    def set_theme(self, theme):
        if theme not in ("system", "light", "dark"):
            raise UserError("Choose system, light or dark.")
        with self.lock:
            self.data["theme"] = theme
            self.save()

    # -- what the page shows --------------------------------------------------------------------

    def view(self):
        with self.lock:
            by_id = {s["id"]: s for s in self.data["spools"]}
            jobs = []
            for job in reversed(self.data["jobs"][-150:]):
                lines = []
                for line in job["lines"]:
                    spool = by_id.get(line.get("spool"))
                    lines.append({**line, "used": round(self.used(job, line), 2), "settled": bool(spool) and not self.counts(job, line, spool)})
                jobs.append({k: job[k] for k in ("id", "at", "kind", "name", "fraction", "outcome")} | {
                    "lines": lines, "stop": job.get("stop"), "layers": len((self._shares(job, "layers") or [[0]])[0]) - 1})
            spools = []
            for spool in self.data["spools"]:
                twins = [] if spool["retired"] else self._twins(spool)
                spools.append({**spool, "remaining": self.remaining(spool), "group": (twins or [spool])[0]["id"], "twin": len(twins) > 1,
                               "current": len(twins) > 1 and self._current(twins) == spool["id"]})
            return {"spools": spools, "waiting": self.waiting(),
                    "jobs": jobs, "low_g": self.data["low_g"], "theme": self.data["theme"], "path": self.path, "notice": self.notice}


# ---------------------------------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------------------------------

PAGE = r"""<!DOCTYPE html>
<html lang="en" data-theme="system"><head><meta charset="utf-8"><title>Spool Ledger</title>
<style>
  * { box-sizing: border-box; }
  body { margin: 0; padding: 22px 26px 60px; font-size: 13px; line-height: 1.45; }
  main { max-width: 820px; margin: 0 auto; }
  h1 { font-size: 19px; margin: 0; } h2 { font-size: 14px; margin: 30px 0 6px; }
  header, .bar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  header h1, .grow { flex: 1; min-width: 0; }
  .muted { color: var(--orca-muted); } .num { font-variant-numeric: tabular-nums; white-space: nowrap; }
  .name { font-weight: 600; overflow-wrap: anywhere; } .sub { font-size: 12px; overflow-wrap: anywhere; }
  button.quiet { background: transparent; color: var(--orca-fg); border-color: var(--orca-border); }
  button.link { background: none; border: 0; padding: 2px 4px; color: var(--orca-fg); text-decoration: underline; }
  button:focus-visible, select:focus-visible, input:focus-visible, summary:focus-visible { outline: 2px solid var(--orca-accent); outline-offset: 1px; }
  select, input { max-width: 100%; }
  html { --sl-panel: #f3f5f5; --sl-flange: #dfe4e4; --sl-track: #c3cbcc; --sl-edge: rgba(20,30,32,.55); --sl-low-bg: #fde8d8; --sl-low: #9a3412; }
  html[data-orca-theme=dark]:not([data-theme=light]), html[data-theme=dark] { --sl-panel: #353538; --sl-flange: #d8d5cb; --sl-track: #8f8d86; --sl-edge: rgba(255,255,255,.65); --sl-low-bg: #5b2c12; --sl-low: #ffd2b0; }
  /* Orca sets these for its own theme. They are only replaced when the user picked the other one here. */
  html[data-theme=light] { color-scheme: light; --orca-bg: #ffffff; --orca-fg: #262e30; --orca-muted: #626b6e; --orca-border: #dbdbdb; --orca-accent: #009688; }
  html[data-theme=dark] { color-scheme: dark; --orca-bg: #2d2d31; --orca-fg: #efeff0; --orca-muted: #b0b0b4; --orca-border: #4a4a51; --orca-accent: #00675b; }
  .status { margin-top: 18px; padding: 14px 16px; border: 1px solid var(--orca-border); border-left: 5px solid #ea580c; border-radius: 8px; }
  .status b { display: block; font-size: 15px; }
  .on { margin: 12px 0 0; color: var(--orca-muted); } .on b { color: var(--orca-fg); } .on i { display: inline-block; width: 9px; height: 9px; border-radius: 50%; background: #16a34a; margin-right: 8px; }
  .warn { display: flex; gap: 6px 22px; align-items: center; flex-wrap: wrap; margin-top: 14px; padding: 10px 16px; background: var(--sl-low-bg); color: var(--sl-low); border-radius: 7px; } .warn b { margin-right: auto; } .warn .dot { margin-right: 7px; }
  .low { display: inline-block; background: var(--sl-low-bg); color: var(--sl-low); border-radius: 4px; padding: 1px 8px; font-size: 12px; font-weight: 600; }
  .note { margin-top: 12px; padding: 12px 16px; border: 1px solid var(--orca-border); border-radius: 8px; }
  .status.ok { border-left-color: #16a34a; } .status b { display: block; font-size: 15px; }
  .ask { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; padding: 12px 0; border-bottom: 1px solid var(--orca-border); }
  .ask .grow { min-width: 200px; } .ask input { width: 74px; text-align: right; }
  .dot { display: inline-block; flex: none; width: 14px; height: 14px; border-radius: 50%; border: 1.5px solid var(--sl-edge); vertical-align: -2px; }
  .dot.none { background: repeating-linear-gradient(45deg, transparent 0 3px, rgba(128,128,128,.6) 3px 4px); }
  .ams { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); background: var(--sl-panel); border-radius: 14px; padding: 14px 0; }
  .bay { text-align: center; padding: 0 8px; min-width: 0; } .bay + .bay { border-left: 1px solid var(--orca-border); } .bay .name { min-height: 19px; }
  .bay .at { color: var(--orca-muted); font-weight: 600; margin-bottom: 6px; } .bay .sub { min-height: 24px; padding-top: 2px; } .bay input { width: 66px; text-align: right; } .bay .weight { font-size: 19px; font-weight: 700; font-variant-numeric: tabular-nums; line-height: 1.35; }
  .bay .acts { display: flex; flex-wrap: wrap; justify-content: center; align-items: center; gap: 4px; margin-top: 6px; } .bay label { display: block; margin-top: 4px; }
  .ring { display: block; width: 128px; max-width: 100%; margin: 0 auto 8px; } .ring .flange { fill: var(--sl-flange); } .ring .track { fill: var(--sl-track); } .ring .fil { stroke: rgba(20,30,32,.5); } .ring .hub { fill: var(--sl-panel); } .ring text { fill: var(--orca-fg); font-size: 15px; font-weight: 700; text-anchor: middle; }
  .ring.none .flange { fill: none; stroke: var(--sl-track); stroke-width: 2; stroke-dasharray: 5 5; }
  .units { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; } .unit { background: var(--sl-panel); border-radius: 12px; padding: 10px 0; min-width: 0; } .unit h3 { font-size: 13px; margin: 0 14px 8px; }
  .unit:last-child:nth-child(odd) { grid-column: 1 / -1; justify-self: center; width: calc(50% - 6px); } .unit.many { width: 100% !important; }
  .unit.single .ams { grid-template-columns: repeat(auto-fit, minmax(84px, 100px)); justify-content: center; }
  .unit .ams { background: none; border-radius: 0; padding: 0; } .unit .bay { padding: 0 4px; } .unit .bay .name { font-size: 12px; line-height: 1.3; min-height: 31px; display: flex; align-items: center; justify-content: center; } .unit .weight { font-size: 14px; } .unit .ring { width: 66px; margin-bottom: 5px; } .unit .ring text { font-size: 21px; } .unit .ring .full { font-size: 17px; } .unit .bay .at { margin-bottom: 3px; font-size: 12px; } .unit .low { padding: 1px 5px; font-size: 11px; } .unit button { padding: 3px 8px; font-size: 12px; } .unit .acts { margin-top: 2px; }
  .right { text-align: right; } .head h2 { margin-bottom: 10px; } .head button { margin-top: 18px; }
  .row { display: grid; grid-template-columns: 12px 14px minmax(0, 1fr) 150px 40px 76px 82px; gap: 11px; align-items: center; min-height: 50px; padding: 5px 0; border-bottom: 1px solid var(--orca-border); }
  .row .num, .fold .num { font-weight: 600; text-align: right; } .row .muted.num { font-weight: 400; } .row > :last-child { text-align: right; } .row.kid { padding-left: 38px; } .row.kid .name { font-weight: 400; } .row .low { margin-left: 6px; }
  .gauge { height: 12px; border-radius: 6px; border: 1.5px solid var(--sl-edge); background: var(--sl-track); overflow: hidden; } .gauge i { display: block; height: 100%; box-shadow: 1.5px 0 0 var(--sl-edge); }
  button.fold { width: 100%; background: none; border: 0; border-bottom: 1px solid var(--orca-border); border-radius: 0; color: var(--orca-fg); text-align: left; } button.fold.row { padding: 5px 0; }
  .chev { width: 12px; height: 12px; display: block; } [aria-expanded=true] > .chev { transform: rotate(90deg); }
  .fold.job { display: grid; grid-template-columns: 12px minmax(0, 1fr) auto 76px 130px; gap: 11px; align-items: center; min-height: 44px; padding: 5px 0; } .fold.job[aria-expanded=true] { border-bottom-color: transparent; }
  .job .muted, .job .flag { margin-left: 8px; } .dots { display: flex; } .dots .dot + .dot { margin-left: -4px; } .when { color: var(--orca-muted); text-align: right; }
  .body { padding: 0 0 14px 23px; border-bottom: 1px solid var(--orca-border); } .body .act { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; margin-top: 8px; }
  .flag { color: #d9480f; color: color-mix(in srgb, #e8590c 72%, var(--orca-fg)); font-weight: 600; }
  .line { display: flex; align-items: center; gap: 8px; margin-top: 5px; flex-wrap: wrap; } .line .num { min-width: 64px; text-align: right; font-weight: 600; }
  details { margin-top: 26px; } summary { cursor: pointer; font-weight: 600; }
  .set { display: flex; align-items: center; justify-content: space-between; gap: 8px 20px; flex-wrap: wrap; padding: 11px 0; border-bottom: 1px solid var(--orca-border); } .set > :first-child { flex: 1; min-width: 200px; } .set input { width: 74px; text-align: right; }
  .seg { display: flex; border: 1px solid var(--orca-border); border-radius: 6px; overflow: hidden; } .seg button { border: 0; border-radius: 0; padding: 6px 15px; } .seg button + button { border-left: 1px solid var(--orca-border); } .seg button:focus-visible { outline-offset: -3px; }
  .empty { padding: 10px 0; margin: 0; }
  .veil { position: fixed; inset: 0; background: rgba(0,0,0,.45); display: flex; align-items: flex-start; justify-content: center; padding: 6vh 16px; overflow: auto; }
  .sheet { background: var(--orca-bg); color: var(--orca-fg); border: 1px solid var(--orca-border); border-radius: 10px; padding: 18px 20px; width: 440px; max-width: 100%; }
  .sheet h2 { margin: 0 0 12px; } .sheet label { display: block; margin: 10px 0 3px; font-size: 12px; color: var(--orca-muted); }
  .sheet input:not([type=color]):not([type=checkbox]):not([type=file]), .sheet select, .sheet textarea { width: 100%; }
  .sheet input[type=color] { width: 52px; height: 30px; padding: 2px; } .sheet details { margin-top: 16px; }
  .sheet .bar { margin-top: 18px; justify-content: flex-end; }
  .sheet label.pick { display: flex; gap: 8px; align-items: center; margin: 0; padding: 9px 0; font-size: 13px; border-bottom: 1px solid var(--orca-border); }
  .sheet.wide { width: 620px; } .sheet h3 { font-size: 13px; margin: 16px 0 4px; } .sheet ul, .sheet ol { margin: 0; padding-left: 20px; } .sheet li { margin: 4px 0; }
  @media (max-width: 700px) { .units { grid-template-columns: minmax(0, 1fr); } .unit { width: 100% !important; } }
  @media (max-width: 620px) { .big { grid-template-columns: repeat(2, minmax(0, 1fr)); row-gap: 18px; } .big .bay:nth-child(3) { border-left: 0; }
    .row { grid-template-columns: 12px 14px minmax(0, 1fr) 40px 70px 82px; } .row .gauge { display: none; } .row.kid { padding-left: 20px; } .fold.job { grid-template-columns: 12px minmax(0, 1fr) auto 70px; } .fold.job .when { display: none; } }
</style></head><body><main>
<header><h1>Spool Ledger</h1><button class="quiet" data-act="help">How it works</button><button data-act="add">Add spool</button></header>
<div id="error" role="alert"></div><div id="app"><p class="muted empty">Loading your spools…</p></div>
</main><div id="modal"></div>
<script>
(function () {
  "use strict";
  var S = null, all = false, more = false, sheet = null, unfolded = {};
  var $ = function (id) { return document.getElementById(id); };
  function esc(v) { return String(v == null ? "" : v).replace(/[&<>"']/g, function (c) { return "&#" + c.charCodeAt(0) + ";"; }); }
  function g(v) { return (Math.round(v * 100) / 100).toLocaleString(undefined, {maximumFractionDigits: 2}) + " g"; }
  function send(m) { orca.postMessage(m); }
  function dot(c) { return '<span class="dot' + (c ? '" style="background:' + esc(c) : ' none') + '"></span>'; }
  function spool(id) { return S.spools.find(function (s) { return s.id === id; }); }
  function active() { return S.spools.filter(function (s) { return !s.retired; }); }
  function short(p) { return (p || "").split(" @")[0]; }
  function btn(act, id, text, cls) { return '<button class="' + (cls || "quiet") + '" data-act="' + act + '" data-id="' + esc(id) + '">' + text + '</button>'; }
  function options(sel, blank) {
    var list = active(), cur = sel && spool(sel);
    if (cur && cur.retired) list = list.concat([cur]);
    return '<option value="">' + esc(blank) + '</option>' + list.map(function (s) {
      return '<option value="' + s.id + '"' + (s.id === sel ? " selected" : "") + '>' + esc(s.name + ", " + g(s.remaining) + " left") + '</option>'; }).join("");
  }
  function share(left, full) { return Math.max(0, Math.min(1, left / (full || 1000))); }
  function low(s) { return s.remaining < 0 ? "Check weight" : s.remaining < S.low_g ? "Running low" : ""; }
  function pill(s) { return low(s) ? '<span class="low">' + low(s) + '</span>' : ""; }
  function slotOf(s) { var t = S.ams.find(function (t) { return t.spool === s.id; }); return t && t.slot; }
  function names(list) { return list.length > 1 ? list.slice(0, -1).join(", ") + " and " + list[list.length - 1] : list[0]; }
  var CHEVRON = '<svg class="chev" viewBox="0 0 12 12" aria-hidden="true"><path d="M4 2l4 4-4 4" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  function fold(key, cls, html, first) {      // a line that opens to show more; `first` is whether it starts open
    var open = key in unfolded ? unfolded[key] : !!first;
    return '<button id="x-' + esc(key) + '" class="fold ' + cls + '" data-act="fold" data-id="' + esc(key) + '" aria-expanded="' + open + '">' + CHEVRON + html + '</button>';
  }
  function isOpen(key, first) { return key in unfolded ? unfolded[key] : !!first; }
  function planText() {
    var need = {}, open = 0, total = 0, short = [];
    S.plan.forEach(function (l) { total += l.grams; if (l.spool) need[l.spool] = (need[l.spool] || 0) + l.grams; else open += 1; });
    Object.keys(need).forEach(function (id) { var s = spool(id); if (s.remaining < need[id]) short.push(s.name + " by " + g(need[id] - s.remaining)); });
    return {short: short, text: "Your last slice needs " + g(total) + (short.length ? "." : open ? ". You are asked which spool it uses once you print." : ", and " + (Object.keys(need).length > 1 ? "every spool has enough." : "there is enough."))};
  }
  function planHtml() {
    var open = isOpen("plan");
    return btn("fold", "plan", open ? "Hide" : "Show each colour", "link").replace("<button", '<button id="x-plan" aria-expanded="' + open + '"') + (open ? S.plan.map(function (l) {
      var s = l.spool && spool(l.spool);
      return '<div class="line"><span class="num">' + g(l.grams) + '</span>' + dot(s ? s.color : l.color) + '<span>' + esc(s ? s.name : short(l.preset) || l.type) + '</span><span>' + (s ? "has " + g(s.remaining) : "no spool matches yet") + '</span></div>'; }).join("") : "");
  }
  function statusHtml() {
    var s = S.status, plan = S.plan.length ? planText() : null, lows = active().filter(low).sort(function (a, b) { return !slotOf(a) - !slotOf(b) || a.remaining - b.remaining; });
    var html = s.ok ? '<div class="on" role="status"><i></i><b>' + esc(s.title) + '.</b> ' + esc(plan ? plan.text : s.text) + (plan ? " " + planHtml() : "") + '</div>' :
      '<div class="status" role="status"><b>' + esc(s.title) + '</b>' + esc(s.text) + '</div>';
    if (S.notice) html += '<div class="note">' + esc(S.notice) + '</div>';
    if (plan && plan.short.length) html += '<div class="warn" role="status"><b>Not enough for your last slice</b><span>Short: ' + esc(names(plan.short)) + '</span></div>';
    if (lows.length) html += '<div class="warn"><b>' + (lows.length > 1 ? lows.length + " spools are running low" : "1 spool is running low") + '</b>' + lows.slice(0, 3).map(function (s) {
      return '<span>' + dot(s.color) + esc(s.name + (slotOf(s) ? " in " + slotOf(s) : s.stock ? " in stock" : "") + ", " + g(s.remaining)) + '</span>'; }).join("") + (lows.length > 3 ? '<span>and ' + (lows.length - 3) + ' more</span>' : "") + '</div>';
    return html;
  }
  function ring(color, part) {      // the reel seen from the side, like the icon
    function arc(p) {
      if (p > 0.999) return "M66,10A56,56 0 1 1 65.99,10ZM66,33A33,33 0 1 0 66.01,33Z";
      var a = 2 * Math.PI * p, x = Math.sin(a), y = -Math.cos(a), big = p > 0.5 ? 1 : 0;
      return "M66,10A56,56 0 " + big + " 1 " + (66 + 56 * x) + "," + (66 + 56 * y) + "L" + (66 + 33 * x) + "," + (66 + 33 * y) + "A33,33 0 " + big + " 0 66,33Z";
    }
    if (part === null) return '<svg class="ring none" viewBox="0 0 132 132" aria-hidden="true"><circle class="flange" cx="66" cy="66" r="55"/>' + (color === null ? "" : '<circle cx="66" cy="66" r="26" fill="' + esc(color || "#888888") + '" stroke="var(--sl-edge)" stroke-width="2"/>') + '</svg>';
    return '<svg class="ring" viewBox="0 0 132 132" aria-hidden="true"><circle class="flange" cx="66" cy="66" r="64"/><path class="track" fill-rule="evenodd" d="' + arc(1) + '"/>' +
      (part > 0 ? '<path class="fil" fill-rule="evenodd" d="' + arc(part) + '" fill="' + esc(color || "#888888") + '"/>' : "") + '<circle class="hub" cx="66" cy="66" r="26"/><text' + (part > 0.994 ? ' class="full"' : "") + ' x="66" y="66" dy=".36em">' + Math.round(part * 100) + '%</text></svg>';
  }
  function weigh(id, label) { return '<label>' + label + ' <input id="' + esc(id) + '" inputmode="decimal" value="1000"> g</label>'; }
  function amsHtml() {
    if (!S.ams.length) return '<div class="note">' + esc(S.ams_why) + ' ' + btn("refresh", "", "Check again", "link") + '</div>' + (S.untracked.length ? '<h2>In your open project, not tracked yet</h2>' + S.untracked.map(function (p) {
        return '<div class="ask">' + dot(p.color) + '<div class="grow name">' + esc(short(p.preset)) + '</div>' + weigh("u-" + p.slot, "Left now") + btn("track", p.slot, "Track it", "main") + '</div>'; }).join("") : "");
    var open = S.ams.filter(function (t) { return t.type && !t.spool; });
    // Orca names the slots A1 to A4 in the first AMS, B1 to B4 in the second, and HT-A for an AMS HT, which holds one spool.
    var units = {}, single = [];
    S.ams.forEach(function (t) {
      var unit = /^([A-Z])\d$/.exec(t.slot);
      if (unit) (units[unit[1]] = units[unit[1]] || []).push(t); else if (t.type || t.slot.indexOf("External") !== 0) single.push(t);
    });
    var keys = Object.keys(units).sort(), big = keys.length === 1, small = big ? [] : keys.map(function (k) { return panel("AMS " + (k.charCodeAt(0) - 64), units[k]); });
    if (single.length) small.push(panel(single.every(function (t) { return t.slot.indexOf("External") === 0; }) ? "External spool" : "One-spool holders", single, " single" + (single.length > 4 ? " many" : "")));
    return '<div class="bar head"><h2 class="grow">In your AMS</h2>' + (open.length > 1 ? btn("track-all", "", "Track all " + open.length, "main") : "") + '</div>' +
      (big ? '<div class="ams big">' + units[keys[0]].map(function (t) { return bay(t, true); }).join("") + '</div>' : "") + (small.length ? '<div class="units"' + (big ? ' style="margin-top:12px"' : "") + '>' + small.join("") + '</div>' : "");
  }
  function panel(title, trays, cls) {
    return '<section class="unit' + (cls || "") + '"><h3>' + esc(title) + '</h3><div class="ams">' + trays.map(function (t) { return bay(t, false); }).join("") + '</div></section>';
  }
  function bay(t, big) {
    var s = t.spool && spool(t.spool), at = '<div class="at">' + esc(t.slot) + '</div>';
    if (!t.type) return '<div class="bay">' + at + ring(null, null) + '<div class="name muted">Empty</div>' + (big ? '<div class="sub muted">or its filament is not set on the Device page</div>' : "") + '</div>';
    if (!s) return '<div class="bay">' + at + ring(t.color, null) + '<div class="name">' + esc(t.name) + '</div>' + (big ? weigh("a-" + t.slot, "Left") : "") + '<div class="acts">' + btn(big ? "track-ams" : "swap", t.slot, "Track it", big && S.ams.filter(function (x) { return x.type && !x.spool; }).length > 1 ? "quiet" : "main") + (t.stock.length ? btn("stock", t.slot, big ? "It was in stock" : "In stock", "link") : "") + '</div></div>';
    return '<div class="bay">' + at + ring(s.color, share(s.remaining, s.full_g)) + '<div class="name">' + esc(s.name) + '</div><div class="weight">' + g(s.remaining) + '</div><div class="sub">' + pill(s) + '</div><div class="acts">' + (big ? btn("swap", t.slot, "New spool") : "") + btn("edit", s.id, "Edit", "link").replace("<button", '<button aria-label="Edit ' + esc(s.name) + ' in ' + esc(t.slot) + '"') + '</div></div>';
  }
  function askHtml() {
    return S.waiting.map(function (w) {
      var at = '" data-id="' + w.job + '" data-line="' + w.line + '">';
      var s = w.suggest && spool(w.suggest), used = 'Used ' + g(w.grams) + ' in ' + (w.prints > 1 ? w.prints + " prints" : esc(w.name));
      var name = esc(short(w.preset) || w.type || "Unknown filament"), ignore = '<button class="link" data-act="ignore' + at + 'Ignore</button></div>';
      if (s) return '<div class="ask">' + dot(w.color) + '<div class="grow"><div class="name">Was this ' + name + ' your ' + esc(s.name) + '?</div><div class="sub muted">' + used + '. ' + (w.slot ? 'Closest colour in your AMS, slot ' + esc(w.slot) + '.' : 'Closest colour you track.') + '</div></div>' +
        '<button data-spool="' + s.id + '" data-act="confirm' + at + dot(s.color) + ' Yes, use it</button><button class="quiet" data-act="move' + at + 'No, another</button>' + ignore;
      return '<div class="ask">' + dot(w.color) + '<div class="grow"><div class="name">' + name + ' has no spool yet</div><div class="sub muted">' + used + '</div></div>' +
        weigh("w-" + w.job + "-" + w.line, "Spool had") + '<button data-act="track-line' + at + 'Track it</button>' +
        (active().length ? '<button class="quiet" data-act="move' + at + 'Pick a spool</button>' : '') + ignore;
    }).join("");
  }
  function gauge(color, part) { return '<span class="gauge" aria-hidden="true"><i style="width:' + part * 100 + '%;background:' + esc(color || "#888888") + '"></i></span><span class="muted right num">' + Math.round(part * 100) + '%</span>'; }
  function spoolRow(s, name) {
    var note = !s.preset && !s.type ? '<div class="sub muted">No filament preset set, so prints can\'t find it</div>' : "";
    var use = !s.twin ? "" : s.current ? ' <span class="sub muted">Used next</span>' : " " + btn("use", s.id, "Use this one", "link");
    return '<div class="row' + (name ? " kid" : "") + '"><span></span>' + dot(s.color) + '<div><span class="name">' + esc(name || s.name) + '</span>' + pill(s) + use + note + '</div>' + gauge(s.color, share(s.remaining, s.full_g)) +
      '<span class="num">' + g(s.remaining) + '</span><span>' + (s.remaining <= 0 ? btn("retire", s.id, "Finished") : btn("edit", s.id, "Edit")) + '</span></div>';
  }
  function spoolsHtml() {
    var list = active(), groups = {}; if (S.ams.length) list = list.filter(function (s) { return s.stock; });
    if (!list.length) return "";
    list.forEach(function (s) { (groups[s.group] = groups[s.group] || []).push(s); });
    function sum(of, key) { return of.reduce(function (t, s) { return t + (key ? s[key] || 1000 : Math.max(0, s.remaining)); }, 0); }
    list = Object.keys(groups).map(function (k) { return groups[k]; }).sort(function (a, b) { return !a.some(low) - !b.some(low); });
    return '<h2>' + (S.ams.length ? "In stock" : "Spools") + '</h2>' + list.map(function (of) {
      if (of.length === 1) return spoolRow(of[0]);
      var s = of[0], key = "g-" + s.group, same = of.every(function (x) { return x.name === s.name; }), bad = of.find(low);
      return fold(key, "row", dot(s.color) + '<span><span class="name">' + esc(s.name) + '</span> <span class="sub muted">' + of.length + ' spools</span>' + (bad ? pill(bad) : "") + '</span>' + gauge(s.color, share(sum(of), sum(of, "full_g"))) + '<span class="num">' + g(sum(of)) + '</span><span></span>') +
        (isOpen(key) ? of.map(function (x, i) { return spoolRow(x, same ? "Spool " + (i + 1) : x.name); }).join("") : "");
    }).join("");
  }
  function when(at) {
    var d = new Date(at * 1000), now = new Date(), days = Math.round((new Date(now.getFullYear(), now.getMonth(), now.getDate()) - new Date(d.getFullYear(), d.getMonth(), d.getDate())) / 864e5);
    return (days === 0 ? "Today" : days === 1 ? "Yesterday" : d.toLocaleDateString(undefined, {day: "numeric", month: "short"})) + ", " + d.toLocaleTimeString(undefined, {timeStyle: "short"});
  }
  function jobHtml(j) {
    var part = j.fraction && Math.max(1, Math.round(j.fraction * 100)), ask = j.outcome === "failed" && !j.stop && j.fraction === 1, key = "j-" + j.id;
    var state = !j.lines.length ? "Orca gave no weight" : j.outcome === "stored" && !part ? "Saved to the printer, not deducted" : j.outcome === "cancelled" && !part ? "Cancelled, not deducted" :
      ask ? "Failed. Where did it stop?" : !part ? "Undone" : j.stop ? "Stopped at " + (j.stop.at ? "layer " + j.stop.at + " of " + j.stop.of : j.stop.percent + "%") : part < 100 ? part + "% deducted" : "";
    var total = j.lines.reduce(function (t, l) { return t + l.used; }, 0), head = fold(key, "job", '<span><span class="name">' + esc(j.name) + '</span>' + (state ? '<span class="' + (ask ? "flag" : "muted") + '">' + state + '</span>' : "") + '</span><span class="dots">' +
      j.lines.map(function (l) { return dot(l.color); }).join("") + '</span><span class="num">' + g(total) + '</span><span class="when">' + esc(when(j.at)) + '</span>', ask);
    if (!isOpen(key, ask)) return head;
    var mine = j.lines.filter(function (l) { return l.spool; }), open = mine.filter(function (l) { return !l.settled; });
    var sum = open.reduce(function (t, l) { return t + (part ? l.used : l.grams); }, 0), many = new Set(open.map(function (l) { return l.spool; })).size > 1 ? "spools" : "spool";
    var again = j.outcome === "stored" || j.outcome === "cancelled" ? "Deduct" : "Deduct again";
    function act(button, help) { return '<div class="act">' + button + '<span class="sub muted">' + help + '</span></div>'; }
    var where = btn("part", j.id, ask ? "Where did it stop?" : j.stop ? "Change where it stopped" : "Only part used", ask ? "main" : "quiet");
    return head + '<div class="body">' + (!j.lines.length ? '<span class="muted">Nothing was deducted. Enter the weight under Settings and tools, Log use.</span>' : "") + j.lines.map(function (l, i) {
      var s = l.spool && spool(l.spool);
      return '<div class="line"><span class="num">' + g(part ? l.used : l.grams) + '</span>' + dot(l.color) + '<span>' + esc(s ? s.name : short(l.preset) || l.type) + '</span>' + (s ? "" : '<span class="muted">no spool</span>') +
        (l.settled ? '<span class="muted">before the last weight you set</span>' : "") + '<button class="link" data-act="move" data-id="' + j.id + '" data-line="' + i + '">' + (s ? "Wrong spool?" : "Pick a spool") + '</button></div>';
    }).join("") + (!j.lines.length ? "" : (mine.length && !open.length ? '<p class="sub muted">You set the spool\'s weight after this print, so these buttons no longer change it.</p>' : "") +
      (part ? (ask ? act(where, "The whole print is still deducted, because the printer did not say where it stopped.") : "") + act(btn("undo", j.id, "Undo"), open.length ? "Puts " + g(sum) + " back on your " + many + "." : "") + (ask ? "" : act(where, j.stop ? "If that is not right." : "If it stopped before the end.")) :
        act(btn("redo", j.id, again), open.length ? "Takes " + g(sum) + " off your " + many + "." : ""))) + '</div>';
  }
  function moreHtml() {
    var old = S.spools.filter(function (s) { return s.retired; });
    function set(title, text, control) { return '<div class="set"><div><b>' + title + '</b><div class="sub muted">' + text + '</div></div>' + control + '</div>'; }
    return '<details id="more"' + (more ? " open" : "") + '><summary>Settings and tools</summary>' +
      set("Appearance", "System matches OrcaSlicer" + (/Mac/.test(navigator.platform) ? ", which follows your Mac." : "."), '<div class="seg" role="group" aria-label="Appearance">' + ["system", "light", "dark"].map(function (t) {
        return '<button id="t-' + t + '" class="' + (S.theme === t ? "main" : "quiet") + '" data-act="theme" data-id="' + t + '" aria-pressed="' + (S.theme === t) + '">' + t.charAt(0).toUpperCase() + t.slice(1) + '</button>'; }).join("") + '</div>') +
      set("Running low", "Mark a spool when it has less than this left.", '<label><input id="low" type="number" min="0" aria-label="Running low, in grams" value="' + S.low_g + '"> g</label>') +
      set("Log use by hand", "For prints started on the printer itself.", btn("log", "", "Log use")) +
      set("Filament Inventory", "Bring in spools from its export file.", btn("import", "", "Import")) +
      (old.length ? set("Finished spools", old.length > 1 ? old.length + " spools you marked as finished." : "1 spool you marked as finished.", btn("fold", "old", isOpen("old") ? "Hide" : "Show").replace("<button", '<button id="x-old" aria-expanded="' + isOpen("old") + '"')) +
        (isOpen("old") ? old.map(function (s) { return '<div class="line">' + dot(s.color) + '<span class="grow">' + esc(s.name) + '</span>' + btn("restore", s.id, "Bring back") + '</div>'; }).join("") : "") : "") +
      '<p class="sub muted">Saved on this computer only: ' + esc(S.path) + '</p></details>';
  }
  function render() {
    if (!S) return;
    document.documentElement.dataset.theme = S.theme;
    var y = window.scrollY, at = document.activeElement, jobs = all ? S.jobs : S.jobs.slice(0, 5), typed = {};
    document.querySelectorAll(".ask input, .bay input").forEach(function (e) { typed[e.id] = e.value; });
    $("app").innerHTML = statusHtml() + askHtml() + amsHtml() + spoolsHtml() + (S.jobs.length ? '<h2>Prints</h2>' + jobs.map(jobHtml).join("") +
      (S.jobs.length > 5 ? '<p>' + btn("all", "", all ? "Show fewer" : "Show all " + S.jobs.length + " prints", "link") + '</p>' : "") : "") + moreHtml();
    $("more").addEventListener("toggle", function () { more = this.open; });
    Object.keys(typed).forEach(function (k) { if ($(k)) $(k).value = typed[k]; });
    if (at && at.id && $(at.id) && $(at.id) !== at) { $(at.id).focus(); if (at.type === "text") $(at.id).setSelectionRange(at.selectionStart, at.selectionEnd); }
    window.scrollTo(0, y);
  }
  function close() { sheet = null; $("modal").innerHTML = ""; }
  function open(title, body, ok, submit) {
    sheet = submit;
    $("modal").innerHTML = '<div class="veil"><form class="sheet" role="dialog" aria-modal="true" aria-label="' + esc(title) + '"><h2>' + esc(title) + '</h2>' + body +
      '<div id="sheet-error" class="flag" role="alert"></div><div class="bar"><button type="button" class="quiet" data-act="close">Cancel</button><button type="submit">' + esc(ok) + '</button></div></form></div>';
    var first = $("modal").querySelector("input:not([type=color]):not([type=checkbox]),select,textarea"); if (first) first.focus();
  }
  function val(id) { var e = $(id); return e ? e.value.trim() : ""; }
  function colorSet() { delete $("f-color").dataset.unset; if ($("f-nocolor")) $("f-nocolor").remove(); }
  function fill(p) {
    $("f-preset").value = p.preset; $("f-name").value = p.name; $("f-type").value = p.type;
    if (p.color) { $("f-color").value = p.color.toLowerCase(); colorSet(); }
  }
  function sources() {
    return S.ams.filter(function (t) { return t.type; }).map(function (t) { return {label: t.slot + ", " + t.name, name: t.name, preset: "", type: t.type, color: t.color, slot: t.slot}; })
      .concat(S.project.map(function (p) { return {label: short(p.preset) + (p.color ? " " + p.color : ""), name: short(p.preset), preset: p.preset, type: "", color: p.color}; }));
  }
  function spoolSheet(s, slot) {
    var isNew = !s, from = isNew ? sources() : [], pick = from.length, src = from.find(function (p) { return p.slot === slot; }) || from[0]; s = s || {name: "", preset: "", color: "", full_g: 1000, tare_g: 0};
    open(isNew ? "Add spool" : s.name, (pick ? '<label for="f-from">Filament</label><select id="f-from">' + from.map(function (p, i) {
        return '<option value="' + i + '"' + (p === src ? " selected" : "") + '>' + esc(p.label) + '</option>'; }).join("") + '<option value="">Another filament</option></select>' : '') +
      (isNew ? '<label for="f-left">Filament left now (g)</label><input id="f-left" inputmode="decimal" value="1000">' :
        '<label for="f-left">Filament left (g)</label><input id="f-left" inputmode="decimal" value="' + s.remaining + '">' + (s.tare_g ? '<label for="f-gross">Or weight on the scale, spool included (g)</label><input id="f-gross" inputmode="decimal">' : '')) +
      '<input type="hidden" id="f-type"><label for="f-name">Name</label><input id="f-name" maxlength="80" value="' + esc(s.name) + '">' +
      '<details' + (isNew && !pick ? " open" : "") + '><summary>Details</summary><label for="f-preset">Filament preset, as in Orca</label><input id="f-preset" list="presets" value="' + esc(s.preset) + '"><datalist id="presets">' + S.presets.map(function (p) { return '<option value="' + esc(p) + '">'; }).join("") + '</datalist>' +
      '<label for="f-color">Colour, as in Orca</label><input type="color" id="f-color"' + (s.color ? "" : " data-unset") + ' value="' + esc((s.color || "#808080").toLowerCase()) + '">' + (s.color ? "" : ' <span id="f-nocolor" class="sub muted">Taken from the first print</span>') +
      '<label for="f-full">Filament when full (g)</label><input id="f-full" inputmode="decimal" value="' + s.full_g + '">' +
      '<label for="f-tare">Empty spool weight (g), only for weighing on a scale</label><input id="f-tare" inputmode="decimal" value="' + (s.tare_g || "") + '"></details>' +
      (isNew ? '' : '<p>' + (slotOf(s) ? '<button type="button" class="link" data-act="swap" data-id="' + esc(slotOf(s)) + '">New spool in ' + esc(slotOf(s)) + '</button> ' : "") + '<button type="button" class="link" data-act="retire" data-id="' + s.id + '">Spool is finished</button> <button type="button" class="link" data-act="delete" data-id="' + s.id + '">Delete</button></p>'),
      isNew ? "Add spool" : "Save", function () {
        var left = val("f-left"), gross = val("f-gross");
        if (gross) { left = parseFloat(gross.replace(",", ".")) - s.tare_g; if (!(left >= 0)) return fail("That is less than the empty spool."); }
        if (!isNew && !gross && left === String(s.remaining)) left = "";
        var values = {name: val("f-name") || short(val("f-preset")), preset: val("f-preset"), type: val("f-type"), color: "unset" in $("f-color").dataset ? "" : val("f-color"), full_g: val("f-full"), tare_g: val("f-tare"), remaining: left, in_use: !!slot};
        send(isNew ? {do: "add_spool", spools: [values]} : {do: "edit_spool", id: s.id, values: values});
      });
    if (pick) fill(src);
  }
  function moveSheet(job, line) {
    var j = S.jobs.find(function (x) { return x.id === job; }), l = j && j.lines[line]; if (!l) return;
    if (!active().length) return fail("Add a spool first.");
    open("Which spool did this use?", '<p class="muted">' + esc(j.name) + ', ' + g(l.grams) + ' of ' + esc(short(l.preset) || l.type) + '</p><label for="m-spool">Spool</label><select id="m-spool">' + options(l.spool, "Choose a spool") + (l.spool ? "" : '<option value="new">A spool that is not listed yet</option>') + '</select>' +
      '<div id="m-new" hidden><label for="m-left">Filament it had before this print (g)</label><input id="m-left" inputmode="decimal" value="1000"></div>', "Save", function () {
      if (!val("m-spool")) return fail("Choose a spool.");
      if (val("m-spool") === "new") return send({do: "track_line", id: job, line: line, remaining: val("m-left")});
      send({do: "assign", id: job, line: line, spool: val("m-spool")}); });
  }
  function stockSheet(slot) {
    var t = S.ams.find(function (x) { return x.slot === slot; });
    open("Which spool is in " + slot + "?", '<label for="k-spool">Spool from stock</label><select id="k-spool">' + t.stock.map(function (id) { var s = spool(id); return '<option value="' + id + '">' + esc(s.name + ", " + g(s.remaining) + " left") + '</option>'; }).join("") + '</select>' +
      '<p class="sub muted">It keeps its weight and takes the colour set on the printer.</p>', "Use this spool", function () { send({do: "from_stock", id: val("k-spool"), slot: slot}); });
  }
  function copy(text) {      // the clipboard API is not available in every web view Orca uses
    var e = document.createElement("textarea"); e.value = text; document.body.appendChild(e); e.select(); document.execCommand("copy"); e.remove();
  }
  function helpSheet() {
    open("How it works", '<p>Spool Ledger keeps count of the filament on each spool. When you send a print, it takes the weight Orca worked out, purge included, off the spools you used.</p>' +
      '<h3>Start</h3><ol><li>Open the Device page once, so Orca connects to your printer. Then come back here.</li><li>Your loaded filament is listed. If a spool is not full, type how many grams are left. A guess is fine.</li><li>Press <b>Track it</b>, or <b>Track all</b>. Now just print.</li></ol>' +
      '<h3>When you change a spool</h3><ul><li><b>Another filament or colour:</b> load it and set it on the Device page. It shows up here with Track it. The old spool moves to In stock and keeps its weight.</li>' +
      '<li><b>A new spool of the same filament:</b> press <b>New spool</b> under its slot. With more than one AMS, press <b>Edit</b> first.</li><li><b>Back to an older one of the same filament:</b> open its line in the list and press <b>Use this one</b>.</li><li><b>A spool is empty:</b> press <b>Edit</b>, then <b>Spool is finished</b>.</li></ul>' +
      '<h3>When a print goes wrong</h3><ul><li><b>It never started:</b> open it under Prints and press <b>Undo</b>.</li><li><b>It failed or you stopped it:</b> nothing to do. Each colour is charged only what it had used by the layer it stopped on. If the printer did not report the layer, you are asked for it.</li><li><b>That layer is wrong:</b> press <b>Change where it stopped</b>.</li><li><b>It came off the wrong spool:</b> press <b>Wrong spool?</b></li></ul>' +
      '<h3>Good to know</h3><ul><li>The weight comes off when you send the print, not when it finishes.</li><li>If a colour does not clearly match a spool, you are asked once and the answer is remembered.</li>' +
      '<li>Prints started on the printer itself are not seen. Add them under Settings and tools, <b>Log use</b>.</li><li>If a weight looks off, press <b>Edit</b> and enter the right one.</li><li>Everything stays on this computer.</li></ul>' +
      '<p class="sub muted">Spool Ledger is free. To support it: <span style="user-select:all;-webkit-user-select:all">buymeacoffee.com/cooper645</span> ' + btn("copy", "", "Copy address", "link").replace("<button", '<button type="button"') + '</p>', "Close", close);
    $("modal").querySelector("[data-act=close]").remove(); $("modal").querySelector(".sheet").classList.add("wide");
  }
  function logSheet() {
    if (!active().length) return fail("Add a spool first.");
    open("Log use by hand", '<label for="l-spool">Spool</label><select id="l-spool">' + options("", "Choose a spool") + '</select><label for="l-g">Used (g)</label><input id="l-g" inputmode="decimal"><label for="l-note">What for, optional</label><input id="l-note" maxlength="120">', "Deduct", function () {
      send({do: "log", id: val("l-spool"), grams: val("l-g"), note: val("l-note")}); });
  }
  function partSheet(j) {
    var at = j.stop || {};
    open("Where did it stop?", '<p class="muted">' + esc(j.name) + '</p>' + (j.layers ? '<label for="p-layer">Layer it stopped on, from 1 to ' + j.layers + '</label><input id="p-layer" inputmode="numeric" value="' + (at.at || "") + '">' : "") +
      '<label for="p-pct">' + (j.layers ? "Or the progress the printer showed (%)" : "How much was printed (%)") + '</label><input id="p-pct" inputmode="numeric" value="' + (at.percent || "") + '">' +
      (j.layers ? '<p class="sub muted">Each colour is charged what it had used by then, purge included.</p>' : ""), "Save", function () {
      send({do: "stop", id: j.id, layer: val("p-layer"), percent: val("p-pct")}); });
  }
  function importSheet() {
    open("Import from Filament Inventory", '<label for="i-file">Choose its JSON export</label><input id="i-file" type="file" accept=".json,application/json"><label for="i-text">Or paste the contents</label><textarea id="i-text" rows="6"></textarea>', "Continue", function () { send({do: "import_preview", text: val("i-text")}); });
  }
  function previewSheet(rows) {
    open("Import spools", '<p class="muted">Untick any you no longer use. You can change weights afterwards.</p>' + rows.map(function (r, i) {
      return '<label class="pick"><input type="checkbox" data-pick="' + i + '"' + (r.exists ? "" : " checked") + '>' + dot(r.color) + '<span class="grow" style="color:var(--orca-fg)">' + esc(short(r.preset)) + (r.exists ? ' <span class="muted">(already added)</span>' : '') + '</span><span class="num">' + g(r.remaining) + '</span></label>'; }).join(""), "Import", function () {
      var picked = rows.filter(function (r, i) { return $("modal").querySelector('[data-pick="' + i + '"]').checked; });
      if (!picked.length) return fail("Tick at least one spool.");
      send({do: "add_spool", spools: picked}); });
  }
  function fail(text) { var e = $("sheet-error"); if (sheet && e) e.textContent = text; else $("error").innerHTML = text ? '<p class="flag">' + esc(text) + '</p>' : ""; }
  document.addEventListener("click", function (ev) {
    var b = ev.target.closest("[data-act]"); if (!b || !S) return;
    var id = b.dataset.id, a = b.dataset.act, p; if (!sheet) fail("");
    if (a === "copy") { copy("https://buymeacoffee.com/cooper645"); b.textContent = "Copied"; } else if (a === "help") helpSheet(); else if (a === "stock") stockSheet(id); else if (a === "add") spoolSheet(); else if (a === "edit") spoolSheet(spool(id)); else if (a === "close") close();
    else if (a === "refresh") send({do: "refresh"}); else if (a === "log") logSheet(); else if (a === "import") importSheet();
    else if (a === "track") { p = S.untracked.find(function (x) { return String(x.slot) === id; }); send({do: "add_spool", spools: [{name: short(p.preset), preset: p.preset, color: p.color, remaining: val("u-" + id)}]}); }
    else if (a === "track-ams" || a === "track-all") send({do: "add_spool", spools: S.ams.filter(function (t) { return a === "track-all" ? t.type && !t.spool : t.slot === id; }).map(function (t) {
      return {name: t.name, type: t.type, color: t.color, remaining: val("a-" + t.slot)}; })});
    else if (a === "confirm") send({do: "assign", id: id, line: +b.dataset.line, spool: b.dataset.spool});
    else if (a === "swap") spoolSheet(null, id);
    else if (a === "fold") { unfolded[id] = b.getAttribute("aria-expanded") !== "true"; render(); } else if (a === "theme") send({do: "theme", value: id});
    else if (a === "track-line") send({do: "track_line", id: id, line: +b.dataset.line, remaining: val("w-" + id + "-" + b.dataset.line)});
    else if (a === "move") moveSheet(id, +b.dataset.line); else if (a === "ignore") send({do: "ignore", id: id, line: +b.dataset.line});
    else if (a === "use") send({do: "use", id: id}); else if (a === "all") { all = !all; render(); }
    else if (a === "undo") send({do: "fraction", id: id, value: 0}); else if (a === "redo") send({do: "fraction", id: id, value: 1});
    else if (a === "part") partSheet(S.jobs.find(function (j) { return j.id === id; }));
    else if (a === "retire" || a === "restore") send({do: "retire", id: id, value: a === "retire"}); else if (a === "delete") send({do: "delete_spool", id: id});
  });
  document.addEventListener("submit", function (ev) { ev.preventDefault(); if (sheet) { fail(""); sheet(); } });
  document.addEventListener("keydown", function (ev) { if (ev.key === "Escape" && sheet) close(); });
  document.addEventListener("change", function (ev) {
    var t = ev.target;
    if (t.id === "f-color") colorSet(); else if (t.id === "m-spool") $("m-new").hidden = t.value !== "new"; else if (t.id === "low") send({do: "low", grams: t.value});
    else if (t.id === "f-from") { if (t.value) fill(sources()[+t.value]); else { $("f-preset").value = ""; $("f-name").value = ""; $("f-type").value = ""; $("modal").querySelector("details").open = true; $("f-preset").focus(); } }
    else if (t.id === "i-file" && t.files[0]) { var r = new FileReader(); r.onload = function () { $("i-text").value = r.result; send({do: "import_preview", text: r.result}); }; r.onerror = function () { fail("That file could not be read. Paste its contents instead."); }; r.readAsText(t.files[0]); }
  });
  // Filaments may have changed in Orca while this tab was hidden.
  function refresh() { if (!document.hidden && S && !sheet) send({do: "refresh"}); }
  document.addEventListener("visibilitychange", refresh); window.addEventListener("focus", refresh);
  // Orca does not promise either event when its own tabs are switched, and the printer reports at any time.
  setInterval(function () { if (!document.hidden && S && !sheet) send({do: "poll"}); }, 4000);
  orca.onMessage(function (m) {
    if (m.type === "state") { S = m; if (m.done) { close(); fail(""); } render(); }
    else if (m.type === "preview") previewSheet(m.rows);
    else if (m.type === "error") { if (!S) $("app").innerHTML = ""; fail(m.text); }
  });
  send({do: "ready"});
})();
</script></body></html>"""


# ---------------------------------------------------------------------------------------------------
# The plugin
# ---------------------------------------------------------------------------------------------------

# The tab's icon: two spools at an angle. Orca draws it 20 pixels high on a bar that is dark in both themes,
# or green when the tab is open.
ICON = """<svg xmlns="http://www.w3.org/2000/svg" width="28" height="20" viewBox="0 0 28 20">
<ellipse cx="23.2" cy="10" rx="3.4" ry="7.6" fill="#D5D8DA"/>
<path d="M16.6,4.1H22.7A2.7,5.9,0,0,1,22.7,15.9H16.6Z" fill="#4DB5FF"/>
<ellipse cx="16.6" cy="10" rx="3.4" ry="7.6" fill="#FFFFFF" stroke="#2D2D30" stroke-width="0.6"/>
<ellipse cx="16.6" cy="10" rx="1.2" ry="2.7" fill="#A9B0B4"/>
<ellipse cx="10.8" cy="10" rx="3.4" ry="7.6" fill="#D5D8DA"/>
<path d="M4.2,4.1H10.3A2.7,5.9,0,0,1,10.3,15.9H4.2Z" fill="#FF8A1F"/>
<ellipse cx="4.2" cy="10" rx="3.4" ry="7.6" fill="#FFFFFF" stroke="#2D2D30" stroke-width="0.6"/>
<ellipse cx="4.2" cy="10" rx="1.2" ry="2.7" fill="#A9B0B4"/>
</svg>
"""


class SpoolLedger(orca.pages.PagesPluginCapabilityBase):
    def __init__(self):
        super().__init__()
        self._ledger = None
        self._open_lock = threading.Lock()
        self._folders = set()     # project temp folders seen in slicing events
        self._used = set()        # job files already read
        self._sending = {}        # job key -> filament use, between Started and Finished
        self._sliced = None       # use of the newest exported plate, until SlicingJobComplete
        self._plan = []           # use of the last sliced plate, for the page
        self._project = ([], [])  # filaments of the open project, and every preset name
        self._ams = [], ""        # filaments the printer last reported, or why there are none
        self._log_seen = None     # the log as it was then
        self._seen = ""           # the last thing that proved tracking works
        self._problem = ""        # why the last slice or print could not be read

    def get_name(self):
        return "Spools"

    def get_icon(self):
        """Orca takes the icon as a file, so it is written next to the ledger."""
        try:
            path = os.path.join(orca.host.plugin.storage(), ICON_FILE)
            with open(path, "w", encoding="utf-8") as file:
                file.write(ICON)
            return path
        except OSError:
            return ""      # the tab works without one

    def get_ui(self):
        try:
            theme = self.ledger.data["theme"]      # set from the start, so the other theme never flashes up
        except (OSError, UserError):               # the page asks again and shows why
            theme = "system"
        return PAGE.replace('data-theme="system"', f'data-theme="{theme}"', 1)

    @property
    def ledger(self):
        with self._open_lock:
            if self._ledger is None:
                self._ledger = Ledger(orca.host.plugin.storage())
            return self._ledger

    # -- page -----------------------------------------------------------------------------------

    def on_message(self, data):
        try:
            self._handle(data if isinstance(data, dict) else {})
        except UserError as error:
            self.post_message({"type": "error", "text": str(error)})
        except Exception as error:
            self.post_message({"type": "error", "text": f"Spool Ledger could not do that: {error}"})
            raise

    def _handle(self, msg):
        action, item, ledger = msg.get("do"), msg.get("id"), self.ledger
        if action == "import_preview":
            rows = parse_inventory_export(msg.get("text") or "")
            for row, known in zip(rows, ledger.matched(rows)):
                row["exists"] = known["spool"] is not None
            self.post_message({"type": "preview", "rows": rows})
            return
        if action == "add_spool":
            ledger.add_spools(msg.get("spools") or [])
        elif action == "edit_spool":
            ledger.edit_spool(item, msg["values"])
        elif action == "use":
            ledger.use(item)
        elif action == "from_stock":
            tray = next((t for t in self._ams[0] if t["slot"] == msg.get("slot") and t["type"]), None)
            if not tray:
                raise UserError("That slot has changed. Try again.")
            ledger.load(item, tray)
        elif action == "retire":
            ledger.retire(item, msg.get("value"))
        elif action == "delete_spool":
            ledger.delete_spool(item)
        elif action == "fraction":
            ledger.set_fraction(item, msg.get("value"))
        elif action == "stop":
            ledger.stop_by_hand(item, msg.get("layer"), msg.get("percent"))
        elif action == "assign":
            ledger.assign(item, msg.get("line"), msg.get("spool"))
        elif action == "track_line":
            ledger.track_line(item, msg.get("line"), msg.get("remaining"))
        elif action == "ignore":
            ledger.ignore(item, msg.get("line"))
        elif action == "log":
            ledger.log_manual(item, msg.get("grams"), msg.get("note"))
        elif action == "low":
            ledger.set_low(msg.get("grams"))
        elif action == "theme":
            ledger.set_theme(msg.get("value"))
        elif action not in ("ready", "refresh", "poll"):
            return
        before = self._project, self._ams
        self._look()
        if action == "poll" and before == (self._project, self._ams):
            return
        self._push(done=action not in ("ready", "refresh", "poll"))

    def _look(self):
        """Read the open project and the AMS. UI thread only: the preset API is not safe elsewhere."""
        self._project = self._read_project()
        storage = orca.host.plugin.storage()
        try:
            seen = [(path, os.stat(path).st_size) for path in orca_logs(storage)]
        except OSError:
            seen = None
        if seen is None or seen != self._log_seen:
            self._log_seen = seen
            self._ams = read_ams(storage)

    def _push(self, done=False):
        ledger = self.ledger
        with ledger.lock:
            state = {"type": "state", "done": done, **ledger.view(), "plan": ledger.matched(self._plan)}
            state["project"], state["presets"] = self._project
            state["ams"] = self._trays()
            state["ams_why"] = self._ams[1]
            loaded = {tray["spool"]: tray["slot"] for tray in state["ams"] if tray["spool"]}
            for spool in state["spools"]:      # None: the AMS is not known, so neither is what is on the shelf
                spool["stock"] = spool["id"] not in loaded if state["ams"] and not spool["retired"] else None
            for tray in state["ams"]:
                tray["stock"] = [s["id"] for s in state["spools"]
                                 if s["stock"] and not tray["spool"] and is_type(s, tray["type"])]
            for ask in state["waiting"]:
                ask["suggest"] = ledger.suggest(ask["job"], ask["line"], loaded)
                ask["slot"] = loaded.get(ask["suggest"], "")
            asked = {(norm_preset(w["preset"]), w["color"]) for w in state["waiting"]}
            state["untracked"] = [] if self._ams[0] else [
                line for line in ledger.matched(self._project[0])
                if not line["spool"] and (norm_preset(line["preset"]), line["color"]) not in asked]
            state["status"] = self._status(state)
        self.post_message(state)

    def _trays(self):
        """The filaments in the AMS, each with the spool it belongs to."""
        trays = self._ams[0]
        return [{**tray, "name": spool_name(tray), "spool": spool} for tray, spool in zip(trays, self.ledger.place(trays))]

    def _status(self, state):
        def say(ok, title, text):
            return {"ok": ok, "title": title, "text": text}

        if self._problem:
            return say(False, "The last job was not tracked", self._problem)
        if state["waiting"]:
            return say(False, "One thing to do", "Say below which spool a filament came from. You are asked once per filament.")
        if not any(not s["retired"] for s in state["spools"]):
            return say(False, "Not tracking yet", "Track a filament below to start." if state["ams"] or state["untracked"]
                       else "Add your first spool to start.")
        return say(True, "Tracking is on", self._seen or "Slice something to check it, or just print. "
                   "The weight comes off when you send a print.")

    @staticmethod
    def _read_project():
        try:
            bundle = orca.host.preset_bundle()
            names = list(bundle.current_filament_preset_names())
            colors = split_config_strings(str(bundle.full_config_value("filament_colour") or ""))
            project = [{"slot": i + 1, "preset": name, "color": norm_color(colors[i]) if i < len(colors) else ""}
                       for i, name in enumerate(names)]
            unique = {(p["preset"], p["color"]): p for p in reversed(project)}
            return list(unique.values())[::-1], sorted(set(names) | {n for n in bundle.filaments.preset_names() if n})
        except Exception as error:       # only used for suggestions
            print(f"Spool Ledger: could not read the project's filaments: {error}")
            return [], []

    # -- Orca events ----------------------------------------------------------------------------

    def on_lifecycle_event(self, event, ctx):
        kind = orca.LifecycleEvent
        if event == kind.GCodeExportFinished:
            self._on_gcode(ctx)
        elif event == kind.SlicingJobComplete:
            self._on_sliced(ctx)
        elif event in (kind.PrintJobStarted, kind.SendJobStarted):
            self._on_started(ctx)
        elif event == kind.PrintJobFinished:
            self._on_finished(ctx, printing=True)
        elif event == kind.SendJobFinished:
            self._on_finished(ctx, printing=False)
        elif event == kind.PrintStateChanged:
            self._on_printer_state(ctx)

    def _on_gcode(self, ctx):
        # Slicing thread: read only. Calling the UI from here can deadlock Orca.
        self._sliced = None
        if ctx.code != orca.LifecycleEvtCode.Ok:
            return
        roots = [os.path.realpath(root) + os.sep for root in temp_roots()]
        if not any(os.path.realpath(ctx.msg).startswith(root) for root in roots):
            return
        self._folders.add(os.path.dirname(ctx.msg))
        try:
            self._sliced = usage_from_gcode(ctx.msg)
        except OSError as error:
            print(f"Spool Ledger: could not read the sliced plate: {error}")

    def _on_sliced(self, ctx):
        usage, self._sliced = self._sliced, None
        if ctx.code != orca.LifecycleEvtCode.Ok:
            return
        self._look()
        self._plan = usage or []
        if usage:
            self._problem = ""
            self._seen = f"Read your last slice: {show(sum(line['grams'] for line in usage))}. " \
                         "It comes off when you send the print."
        for spool, needed, left in self.ledger.shortages(self._plan):
            self._notify("WarningNotificationLevel",
                         f"{spool['name']} is too low for this print: it needs {show(needed)} and "
                         f"{show(max(left, 0))} is left.")
        self._push()

    @staticmethod
    def _key(ctx):
        return ctx.source, ctx.device_id, ctx.job_id, ctx.name

    def _on_started(self, ctx):
        usage, profile = [], None
        found = find_job_file(self._folders, self._used, time.time())
        if found:
            self._used.add(found)
            try:
                usage = usage_from_3mf(found[0])
            except (OSError, ValueError, KeyError, ET.ParseError, zipfile.BadZipFile) as error:
                print(f"Spool Ledger: could not read the job file: {error}")
            try:
                profile = profile_from_3mf(found[0])
            except (OSError, ValueError, KeyError, TypeError, ET.ParseError, zipfile.BadZipFile, zlib.error) as error:
                print(f"Spool Ledger: a stopped print can't be charged by layer: {error}")
        self._sending[self._key(ctx)] = usage, profile

    def _on_finished(self, ctx, printing):
        usage, profile = self._sending.pop(self._key(ctx), ([], None))
        code = orca.LifecycleEvtCode
        if ctx.code == code.Error or (ctx.code == code.Warn and not usage):
            return
        ledger = self.ledger
        # A send cancelled at the last moment may still have started, so it stays listed, undeducted.
        cancelled = ctx.code == code.Warn
        deduct = printing and not cancelled
        job = ledger.add_job(ctx.name, usage, kind="print" if printing else "stored",
                             fraction=1.0 if deduct else 0.0,
                             outcome="cancelled" if cancelled else "sent" if printing else "stored",
                             device=device_tag(ctx.device_id), profile=profile)
        if deduct:
            self._plan = []       # that slice is now a print
            self._report(job)
        self._push()

    def _report(self, job):
        ledger = self.ledger
        if not job["lines"]:
            self._problem = f"Orca gave no weight for \"{job['name']}\". Enter it under Settings and tools, Log use."
            self._notify("WarningNotificationLevel", f"Spool Ledger: {self._problem}")
            return
        self._problem = ""
        self._seen = f"Read your last print, \"{job['name']}\": {show(sum(line['grams'] for line in job['lines']))}."
        with ledger.lock:
            parts, open_lines, below, asks = [], 0, [], []
            loaded = {tray["spool"] for tray in self._trays() if tray["spool"]}
            for index, line in enumerate(job["lines"]):
                if not line["spool"]:
                    guess = ledger.suggest(job["id"], index, loaded)
                    if guess:
                        asks.append((index, guess, f"Did the {show(line['grams'])} of {spool_name(line)} in "
                                     f"\"{job['name']}\" come from {ledger.spool(guess)['name']}?"))
                    else:
                        open_lines += 1
                    continue
                spool = ledger.spool(line["spool"])
                left = ledger.remaining(spool)
                parts.append(f"{show(line['grams'])} from {spool['name']} ({show(left)} left)")
                if left < 0 and spool["name"] not in below:
                    below.append(spool["name"])
        if parts:
            self._notify("RegularNotificationLevel", "Deducted " + ", ".join(parts) + ".",
                         "Undo", lambda: self._undo(job["id"]))
        for index, guess, question in asks:
            self._notify("WarningNotificationLevel", question + " If not, choose the spool in the Spools tab.",
                         "Yes, use it", lambda index=index, guess=guess: self._confirm(job["id"], index, guess))
        if open_lines:
            self._notify("WarningNotificationLevel",
                         f"\"{job['name']}\" used filament that has no spool yet. Open the Spools tab to track it.")
        if below:
            self._notify("WarningNotificationLevel",
                         f"{', '.join(below)}: should have run out by now. Correct its weight in the Spools tab.")

    def _confirm(self, job_id, index, spool_id):
        if not self.ledger.job(job_id)["lines"][index].get("spool"):       # else answered in the tab meanwhile
            self.ledger.assign(job_id, index, spool_id)
            self._push()
        return True

    def _undo(self, job_id):
        self.ledger.set_fraction(job_id, 0)
        self._push()
        return True

    def _on_printer_state(self, ctx):
        ledger = self.ledger
        job = ledger.printer_state(device_tag(ctx.name), ctx.msg)
        if job:
            if ledger.set_stop(job["id"], *read_stop(orca.host.plugin.storage(), ctx.name)):
                with ledger.lock:
                    stop = job["stop"]
                    where = f"layer {stop['at']} of {stop['of']}" if "at" in stop else f"{stop['percent']}%"
                    used = ", ".join(f"{show(ledger.used(job, line))} of "
                                     f"{ledger.spool(line['spool'])['name'] if line['spool'] else spool_name(line)}"
                                     for line in job["lines"])
                self._notify("RegularNotificationLevel",
                             f"\"{job['name']}\" stopped at {where}. Deducted only what it had used: {used}. "
                             "If that is not right, change it in the Spools tab.",
                             "Undo all of it", lambda: self._undo(job["id"]))
            else:
                self._notify("WarningNotificationLevel",
                             f"\"{job['name']}\" failed or was stopped. All of its filament is still deducted, because "
                             "the printer did not say where it stopped. Enter the layer in the Spools tab.",
                             "Undo all of it", lambda: self._undo(job["id"]))
        self._push()

    @staticmethod
    def _notify(level, text, link="", on_click=None):
        try:
            ui = orca.host.ui
            ui.push_notification(getattr(ui.NotificationLevel, level), text, link, on_click)
        except RuntimeError as error:    # Orca is closing
            print(f"Spool Ledger: {error}")


@orca.plugin
class SpoolLedgerPackage(orca.base):
    def register_capabilities(self):
        # The only access asked for: reading the job files Orca writes to its own temp folder. Orca lets every
        # plugin read its data folder, where the log used by read_ams() is.
        orca.request_permissions(fs_read=[os.path.join(root, "*") for root in temp_roots()])
        orca.register_capability(SpoolLedger)
