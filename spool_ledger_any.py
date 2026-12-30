# /// script
# requires-python = ">=3.12"
#
# [tool.orcaslicer.plugin]
# name = "Spool Ledger"
# description = "Tracks how much filament is left on each spool. Deducts the sliced weight when a print is sent, with undo."
# author = "cooper645"
# version = "1.3.0"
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

How an update is found
    Orca asks Orca Cloud for the user's plugins when it starts and logs the answer, change notes included. Updates
    reads that, so the plugin itself never goes online for it. Orca has no call to install an update, so the page
    says where to press.

What leaves this computer
    Nothing, unless the user connects Home Assistant. Then the spools, and no prints, go straight to the MQTT
    broker the user entered. See the class HomeAssistant.

Locking rule: never call orca.host.ui while holding Ledger.lock. A worker thread that waits for the UI
thread while the UI thread waits for the lock would hang the app.
"""
import colorsys
import hashlib
import http.client
import json
import math
import os
import re
import struct
import subprocess
import sys
import threading
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone

import orca

VERSION = "1.3.0"            # the same as in the header above
PLUGIN_ID = "328e10b4-36ea-4b25-bd7b-baf0992a6126"      # on Orca Cloud, and the name of this copy's data folder if it came from there
DATA_FILE = "spool_ledger.json"
ICON_FILE = "spools_tab.svg"
SCHEMA = 1
SORTS = ("name", "color", "type", "left")      # the orders of the stock list
FRESH_SECONDS = 600          # a job file older than this belongs to some earlier print
FAILED_WINDOW = 3 * 86400    # how long a sent print may still be reported as failed
NEAR_COLOR = 48              # RGB distance at which two colours still count as the same filament
LOG_TAILS = (1 << 20, 1 << 24)  # how much of the end of Orca's log to search, then to retry with
PROFILES_KEPT = 10           # how many of the newest prints can still be charged by layer
GCODE_CHUNK = 1 << 23
HA_FILE = "home_assistant.json"
HA_TOPICS = ("homeassistant/sensor/spool_ledger/+/config", "spool_ledger/+")
HA_TIMEOUT = 2               # seconds Orca may wait for Home Assistant
HA_PAUSE = 600               # seconds until the next try when it does not answer
LOG_TOO_LOW = "Your AMS can't be shown yet because Orca's log level is too low. In Orca, open Help > " \
              "Troubleshoot Center and set Log level to info. The list appears here within a few seconds."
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


MATERIAL = re.compile(r"(?<![A-Z])(PLA|PETG|ABS|ASA|TPU|PCTG|PC|PA\d*|PVA|HIPS|PET|PP)(-[CG]F)?(?![A-Z])")


def preset_type(preset):
    """The material named in a preset, such as 'PETG' for 'SUNLU PETG @BBL P1S', or ''."""
    match = MATERIAL.search(preset.upper())
    return match.group(0) if match else ""


def family(kind):
    """'PLA' for 'PLA-S' and 'PLA-CF', and 'PA' for 'PA6-CF'."""
    return re.match(r"[A-Z]*", kind.upper()).group(0)


def fits_preset(kind, preset):
    """False if the preset names a material and it is another one than `kind`. 'PLA-S' does fit 'Support For PLA'."""
    named = {family(match.group(0)) for match in MATERIAL.finditer(preset.split(" @")[0].upper())}
    return not named or not kind or family(kind) in named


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
    if 50 <= hue * 360 < 90 and light < 0.4:
        return "Olive"
    if 64 <= hue * 360 < 80 and light >= 0.4 and strength > 0.8:
        return "Neon yellow"      # fluorescent yellow leans to green, but nobody calls it that
    for limit, name in ((15, "Red"), (42, "Orange"), (70, "Yellow"), (165, "Green"), (195, "Cyan"),
                        (255, "Blue"), (290, "Purple"), (345, "Pink"), (361, "Red")):
        if hue * 360 < limit:
            return name


def color_order(color):
    """A number that puts colours in rainbow order, then white to black, then spools without one."""
    if not color:
        return 1000.0
    hue, light, strength = colorsys.rgb_to_hls(*(int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)))
    if color_name(color) in ("White", "Grey", "Black"):
        return round(500 + 100 * (1 - light), 2)
    return (hue * 360 + 15) % 360 // 15 * 15 + round(10 * (1 - light), 2)      # reds lie on both ends of the scale


def to_count(value, what):
    try:
        count = int(str(value or 1).strip())
    except ValueError:
        count = 0
    if not 1 <= count <= 50:
        raise UserError(f"{what} must be a number from 1 to 50.")
    return count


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


def show_whole(grams):
    """Whole grams, for an overview. Small amounts keep a decimal, so that they never read as 0 g."""
    return show(round(grams, 1 if abs(grams) < 10 else None))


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


GCODE_MARK = re.compile(rb"^[ \t]*(?:T(\d+)|M73 L(\d+)|M73 P(\d+)|; (V?FLUSH_START|V?FLUSH_END))", re.MULTILINE)
GCODE_EXTRUDE = re.compile(rb"^[ \t]*G[0-3] [^;\nE]*[XYIJ][^;\nE]*E(\.?\d[\d.]*)", re.MULTILINE)
GCODE_FEED = re.compile(rb"^[ \t]*G[01] E(\.?\d[\d.]*)", re.MULTILINE)
GCODE_FEED_BY_PRINTER = re.compile(rb"^[ \t]*;VG1 E(\.?\d[\d.]*)", re.MULTILINE)      # newer printers flush on their own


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
    flushing, by_layer = None, True      # flushing: the pattern of the moves that flush right now

    def feed(text, start, end):
        nonlocal left
        length = sum(map(float, GCODE_EXTRUDE.findall(text, start, end)))
        if flushing:
            for value in flushing.findall(text, start, end):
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
                flushing = {b"FLUSH_START": GCODE_FEED, b"VFLUSH_START": GCODE_FEED_BY_PRINTER}.get(flush)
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
            return [], LOG_TOO_LOW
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
# Updates of this plugin
# ---------------------------------------------------------------------------------------------------

def version_key(version):
    """(1, 2, 0) for '1.2.0', and None for anything else, pre-releases included."""
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", str(version).strip())
    return tuple(map(int, match.groups())) if match else None


class Updates:
    """What Orca Cloud last told the running Orca about this plugin, taken from Orca's log."""

    LINE = re.compile(rb"^\[info\][^\n{]*(\{[^\n]*" + PLUGIN_ID.encode() + rb"[^\n]*)$", re.MULTILINE)

    def __init__(self):
        self.read = {}        # log file -> how far it has been searched
        self.latest = None    # {version, news}

    def look(self, storage):
        """Search what was added to the log since the last look."""
        if os.path.basename(os.path.normpath(storage)) != PLUGIN_ID:
            return      # installed from a file, so Orca does not update this copy
        try:
            for path in reversed(orca_logs(storage)):
                with open(path, "rb") as handle:
                    if handle.seek(0, os.SEEK_END) < self.read.get(path, 0):
                        self.read[path] = 0
                    handle.seek(self.read.get(path, 0))
                    rest = b""
                    while chunk := handle.read(GCODE_CHUNK):
                        lines, newline, rest = (rest + chunk).rpartition(b"\n")
                        self.read[path] = self.read.get(path, 0) + len(lines) + len(newline)
                        if PLUGIN_ID.encode() in lines:
                            for match in self.LINE.finditer(lines):
                                self.latest = self._parse(match.group(1)) or self.latest
        except OSError as error:
            print(f"Spool Ledger: could not look for updates: {error}")

    @staticmethod
    def _parse(text):
        try:
            plugins = json.loads(text.decode("utf-8", "replace"))["data"]
            mine = next(p for p in plugins if PLUGIN_ID in (p.get("uuid"), p.get("id")) and version_key(p.get("version")))
            notes = [n for n in mine.get("changelog") or [] if version_key(n.get("version"))]
            return {"version": mine["version"], "news": [{"version": n["version"], "text": str(n.get("changelog") or "")} for n in notes]}
        except (ValueError, KeyError, TypeError, AttributeError, StopIteration):
            return None      # another line that names the plugin, such as a download

    def view(self):
        """The update the user can get, with the notes of every version since this one, or None."""
        mine, latest = version_key(VERSION), self.latest and version_key(self.latest["version"])
        if not latest or latest <= mine:
            return None
        news = [n for n in self.latest["news"] if mine < version_key(n["version"]) <= latest]
        return {"version": self.latest["version"], "news": sorted(news, key=lambda n: version_key(n["version"]), reverse=True)}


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
        self.replaced = None      # what a restored backup took the place of, until Orca closes
        self.trays = []           # the slots as the printer last reported them
        self.data = self._load()
        self.newer = self._find_newer_copy()      # (path, when it last changed, what is in it), until the user decides

    # -- storage --------------------------------------------------------------------------------

    @staticmethod
    def _empty():
        return {"schema": SCHEMA, "spools": [], "jobs": [], "links": {}, "slots": {}, "low_g": 100, "theme": "system", "sort": "name",
                "numbered": False}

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
        if data.get("numbered", True):
            Ledger._drop_numbers(data["spools"])
        Ledger._correct_types(data["spools"], data["jobs"])
        return {**Ledger._empty(), **data, "numbered": False}

    @staticmethod
    def _correct_types(spools, jobs):
        """Until 1.1.0 a spool could keep the material it had before its preset was changed. The preset is right."""
        printed = {(norm_preset(line.get("preset")), family(line.get("type") or "")) for job in jobs for line in job.get("lines", [])}
        for spool in spools:
            # Orca itself may have said that a preset is of another material than its name suggests.
            if not fits_preset(spool["type"], spool["preset"]) and (norm_preset(spool["preset"]), family(spool["type"])) not in printed:
                spool["type"] = preset_type(spool["preset"])

    @staticmethod
    def _drop_numbers(spools):
        """Until 0.8 further rolls got a number in their name, such as 'Black PETG 2'. The page numbers them now."""
        names = {}
        for spool in spools:
            base, number = re.fullmatch(r"(.*?)(?: (\d{1,2}))?", spool["name"], re.DOTALL).groups()
            alike = [s for s in spools if s["color"] == spool["color"] and Ledger._same(s, spool)]
            if number and int(number) > 1 and len(alike) > 1 and spool["name"] != spool_name(spool) \
                    and not any(s["name"] == f"{base} 1" for s in alike):      # then the user is counting
                names[spool["id"]] = base
        for spool in spools:
            spool["name"] = names.get(spool["id"], spool["name"])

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

    @staticmethod
    def _last_change(data):
        return max([job["at"] for job in data["jobs"]] + [max(s["base_at"], s["created_at"]) for s in data["spools"]], default=0)

    def _find_newer_copy(self):
        """Orca keeps the data of a removed plugin. So a copy that is installed again finds its own old spools, while the
        ones in use are with the other copy. Only the user knows which are right."""
        path = self._find_other_copy()
        try:
            data = self._read(path) if path else None
            if data and data["spools"] and self._last_change(data) > self._last_change(self.data) + 1:
                return path, self._last_change(data), contents(data)
        except (OSError, ValueError, KeyError, TypeError, UserError):
            pass
        return None

    def take_newer(self, take):
        with self.lock:
            if not self.newer:
                raise UserError("There is no other copy to choose from.")
            if take:
                data = self._read(self.newer[0])
                self._replace(data, self.data)
                self.notice = f"The spools from the other copy are here now: {contents(data)}. Keep only one copy active, or prints are tracked twice."
            self.newer = None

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

    # -- backup ---------------------------------------------------------------------------------

    def backup(self):
        with self.lock:
            return json.dumps({"backup": "Spool Ledger", "saved_at": time.time(), **self.data}, indent=1, ensure_ascii=False)

    def restore(self, text):
        """Replace everything with a backup. Nothing changes unless the whole backup is readable."""
        data = read_backup(text)[0]
        with self.lock:
            with open(self.path + ".before-restore", "w", encoding="utf-8") as handle:
                json.dump(self.data, handle, ensure_ascii=False)
            self._replace(data, self.data)
            self.notice = f"Your backup is restored: {contents(data)}."

    def undo_restore(self):
        with self.lock:
            if not self.replaced:
                raise UserError("There is no restored backup to undo.")
            self._replace(self.replaced, None)
            self.notice = "The spools you had before are back."

    def _replace(self, data, replaced):
        old, self.data = self.data, data
        try:
            self.save()
        except OSError:
            self.data = old
            raise
        self.replaced = replaced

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

    @staticmethod
    def _other_color(line, spool):
        """Whether a filament was sliced in clearly another colour than its spool, so a wrong match stays visible."""
        return bool(line["color"] and spool["color"]) and color_gap(line["color"], spool["color"]) > NEAR_COLOR \
            and color_name(line["color"]) != color_name(spool["color"])

    @staticmethod
    def swapped(line, spool):
        """Whether a spool is clearly another filament than the one sliced, so only the user knows if later prints use it too.

        The page has the same rule, see swapped() there. Without a preset there is nothing to remember the answer by.
        """
        return bool(line["preset"]) and (bool(spool["preset"]) and norm_preset(line["preset"]) != norm_preset(spool["preset"])
                                         or bool(line["color"] and spool["color"]) and color_gap(line["color"], spool["color"]) > NEAR_COLOR)

    def entries(self, job):
        """[[line number, ...]]: the lines of a print as the user sees them, one entry per spool.

        A job has a line for each filament of the Orca project, and several of those can be printed from one spool.
        They stay separate in the data, because a stopped print is charged by project filament. Lines from before
        and after a newly entered weight stay apart too, as Undo only changes the later ones.
        """
        spools, groups = {s["id"]: s for s in self.data["spools"]}, {}
        for index, line in enumerate(job["lines"]):
            spool = spools.get(line.get("spool"))
            key = (spool["id"], self.counts(job, line, spool)) if spool else \
                (self.link_key(line), line.get("type"), line.get("ignored", False))
            groups.setdefault(key, []).append(index)
        return list(groups.values())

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
        alike = [t for t in self.trays if t["type"] and line["color"] == t["color"] and is_type(line, t["type"])]
        alike = [t for t in alike if not t["slot"].startswith("External")] or alike
        return (len(alike) == 1 and self._chosen(alike[0])[1]) or self._find(line)

    def _find(self, line):
        """match() without the slots the user filled by hand."""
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
            other = spool["type"] and line.get("type") and family(spool["type"]) != family(line["type"])
            for key in ("color",) if other else ("preset", "color", "type"):      # sliced as another material: not its preset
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
                kind = str(values.get("type") or "")[:40]
                if not values.get("sliced") and not fits_preset(kind, fields["preset"]):      # the preset was changed after picking a slot
                    kind = preset_type(fields["preset"])
                left = values.get("remaining")
                base = fields["full_g"] if left in (None, "") else to_grams(left, "Weight left")
                fields["full_g"] = max(fields["full_g"], base)
                spools.append({"id": new_id(), **fields, "type": kind,
                               "base_g": base, "base_at": now, "created_at": now, "retired": False, "in_use": False})
            self.data["spools"].extend(spools)
            for spool, values in zip(spools, rows):
                if values.get("in_use"):
                    self._put_in_use(spool)
                if any(tray["slot"] == values.get("slot") for tray in self.trays):
                    self.put(spool["id"], values["slot"])
            self.save()
            return spools

    def add_many(self, rows, project):
        """The rows of the page's list for several spools: a filament, a colour, the weight and how many of them."""
        spools = []
        for row in rows:
            name, color, kind = " ".join(str(row.get("name") or "").split())[:60], norm_color(row.get("color")), str(row.get("type") or "")
            if not name:
                raise UserError("Type a filament in each row, such as SUNLU PETG.")
            if not color:
                raise UserError(f'Choose a colour for "{name}".')
            kind = kind or preset_type(name)
            if not kind:
                raise UserError(f'Add the material to "{name}", such as PLA, PETG, ABS or TPU. Prints are matched by it.')
            count = to_count(row.get("count"), f'How many of "{name}"')
            left = to_grams(row.get("remaining"), f'The weight of "{name}"')
            preset = next((p["preset"] for p in project if spool_name(p).casefold() == name.casefold()), "")
            shade = str(row.get("shade") or "")[:20] or color_name(color)      # so that six colours of one filament get six names
            if not row.get("type") and shade.casefold() not in name.casefold():
                name = f"{name} {shade}"
            name = self._free_name(name, color, spools)
            spools += [{"name": name, "preset": preset, "type": kind, "color": color, "remaining": left} for _ in range(count)]
        if not spools:
            raise UserError("Fill in at least one row.")
        return self.add_spools(spools)

    def _free_name(self, name, color, new):
        """The name itself, or with a number when a spool of another colour has it already: 'SUNLU PETG Green 2'."""
        taken = {s["name"].casefold() for s in [*self.data["spools"], *new] if s["color"] != color}
        return next(n for n in [name, *(f"{name} {i}" for i in range(2, len(taken) + 3))] if n.casefold() not in taken)

    def add_roll(self, spool_id, grams, slot, count):
        """More rolls of a filament that is tracked already: spares in stock, the first one in `slot` if given."""
        with self.lock:
            spool = self.spool(spool_id)
            roll = {**{k: spool[k] for k in ("name", "preset", "type", "color", "full_g", "tare_g")}, "remaining": grams}
            return self.add_spools([{**roll, "slot": slot, "in_use": bool(slot)}] + [roll] * (to_count(count, "How many rolls") - 1))

    def edit_spool(self, spool_id, values):
        with self.lock:
            spool = self.spool(spool_id)
            fields = self._spool_fields(values)
            if values.get("remaining") not in (None, ""):
                fields.update(base_g=to_grams(values["remaining"], "Weight left"), base_at=time.time())
            if norm_preset(fields["preset"]) != norm_preset(spool["preset"]):
                fields["type"] = preset_type(fields["preset"]) or spool["type"]
            before = self.place(self.trays)
            spool.update(fields)
            for tray, was, now in zip(self.trays, before, self.place(self.trays)):
                if was == spool_id != now:      # a correction does not take the spool out of its slot
                    self.data["slots"][tray["slot"]] = {"spool": spool_id, "told": [tray["type"], tray["color"]]}
            self.save()

    def _twins(self, spool):
        return [s for s in self.data["spools"] if not s["retired"] and spool["color"]
                and s["color"] == spool["color"] and self._same(s, spool)]

    def _spare(self, spool):
        """The roll that takes over from an empty one, or None."""
        full = [s for s in self._twins(spool) if self.remaining(s) > 0] if self.remaining(spool) <= 0 else []
        loaded = {pick["spool"] for pick in self.data["slots"].values()}
        return next((s["id"] for s in full if s["id"] not in loaded), None)

    def _put_in_use(self, spool):
        for twin in self._twins(spool):
            twin["in_use"] = False
        spool["in_use"] = True

    def use(self, spool_id):
        with self.lock:
            spool = self.spool(spool_id)
            self._forget_choices([s["id"] for s in self._twins(spool)])
            self._put_in_use(spool)
            self.save()

    # -- slots ----------------------------------------------------------------------------------
    #
    # A slot shows the spool that fits what the printer reports for it, unless the user moved a spool there
    # or away. That choice is kept in data["slots"] as {"spool": id or None, "told": [type, color]}, where
    # "told" is what the printer reported at the time. It ends when the printer reports another filament
    # that does not fit the spool, so a real swap is still noticed.

    def _tray(self, slot):
        tray = next((t for t in self.trays if t["slot"] == slot), None)
        if not tray:
            raise UserError("That slot has changed. Try again.")
        return tray

    def _fits(self, spool, kind, color):
        """Whether the filament the printer reports can be this spool."""
        line = {"preset": "", "type": kind, "color": color}
        return bool(kind) and (self._same(spool, line) or not (spool["type"] or spool["preset"])) \
            and (not spool["color"] or color_gap(spool["color"], color) <= NEAR_COLOR
                 or self.data["links"].get(self.link_key(line)) == spool["id"])

    def _chosen(self, tray):
        """(whether the user's choice decides what is in this tray, the spool id or None)."""
        pick = self.data["slots"].get(tray["slot"])
        if not pick:
            return False, None
        if pick["told"] != [tray["type"], tray["color"]] and self._fits(self.spool(pick["spool"]), *pick["told"]):
            return False, None      # taken out for now: the printer had recognised it and now reports an empty slot
        return True, pick["spool"]

    def _forget_choices(self, spool_ids):
        slots = self.data["slots"]
        for slot in [slot for slot, pick in slots.items() if pick["spool"] in spool_ids]:
            del slots[slot]

    def _drop_old_choices(self):
        slots = self.data["slots"]
        active = {s["id"]: s for s in self.data["spools"] if not s["retired"]}
        before = json.dumps(slots)
        for tray in self.trays:
            pick, told = slots.get(tray["slot"]), [tray["type"], tray["color"]]
            if not pick:
                continue
            spool = active.get(pick["spool"])
            if pick["spool"] and not spool or pick["told"] != told and not (spool and (not tray["type"] or self._fits(spool, *told))):
                del slots[tray["slot"]]
            elif tray["type"]:
                pick["told"] = told
            if spool and slots.get(tray["slot"]) is pick and self._spare(spool):
                pick["spool"] = self._spare(spool)
        if json.dumps(slots) != before:
            self.save()

    def put(self, spool_id, slot):
        """The user moved a spool into a slot. Whatever was there goes to stock."""
        with self.lock:
            tray, spool, slots = self._tray(slot), self.spool(spool_id), self.data["slots"]
            if spool["retired"]:
                raise UserError("That spool is marked as finished.")
            if self.remaining(spool) <= 0 and any(self.remaining(s) > 0 for s in self._twins(spool)):
                raise UserError(f'"{spool["name"]}" is empty. Press Edit and enter its weight first, or use the other roll.')
            seen = {**tray, "preset": ""}
            emptied = slot in slots and not slots[slot]["spool"]
            if tray["type"] and not emptied and not self._find(seen) \
                    and (self._same(spool, seen) or not (spool["type"] or spool["preset"])):
                # Nothing else explains this filament, so it is this spool under a slightly different colour.
                if spool["preset"] and spool["color"] and spool["color"] != tray["color"]:
                    self.data["links"][self.link_key(spool)] = spool_id      # prints may still use the old colour
                spool["type"], spool["color"] = tray["type"], tray["color"] or spool["color"]
            self._forget_choices([spool_id])
            slots[slot] = {"spool": spool_id, "told": [tray["type"], tray["color"]]}
            self._put_in_use(spool)
            self.save()

    def take_out(self, slot):
        """The user moved the spool in a slot to stock."""
        with self.lock:
            tray = self._tray(slot)
            spool_id = dict(zip((t["slot"] for t in self.trays), self.place(self.trays)))[slot]
            if spool_id:
                self.spool(spool_id)["in_use"] = False
            self.data["slots"].pop(slot, None)
            if tray["type"]:
                self.data["slots"][slot] = {"spool": None, "told": [tray["type"], tray["color"]]}
            self.save()

    def place(self, trays):
        """The spool in each tray, or None: [spool id]. Two trays never share a spool."""
        with self.lock:
            self.trays = trays
            self._drop_old_choices()
            chosen = [self._chosen(tray) for tray in trays]
            placed, taken = [spool for _by_user, spool in chosen], {spool for _by_user, spool in chosen if spool}
            # The external holder keeps its last filament set when it is empty, so the AMS slots go first.
            for index in sorted(range(len(trays)), key=lambda i: trays[i]["slot"].startswith("External")):
                if chosen[index][0] or not trays[index]["type"]:
                    continue
                found = self._find({**trays[index], "preset": ""})
                if found and found in taken:
                    twins = [s for s in self._twins(self.spool(found)) if s["id"] not in taken]
                    found = self._current(twins) if twins else None
                placed[index] = found
                taken.add(found)
            return placed

    def slot_note(self, tray, spool_id):
        """What the printer says about a slot, when the user's choice says otherwise."""
        by_user = self._chosen(tray)[0]
        if not by_user or spool_id and self._fits(self.spool(spool_id), tray["type"], tray["color"]):
            return ""
        return spool_name(tray) if tray["type"] else "empty"

    def retire(self, spool_id, retired):
        with self.lock:
            spool = self.spool(spool_id)
            spool["retired"] = bool(retired)
            if retired:
                spool["in_use"] = False
                self._forget_choices([spool_id])
            self.save()

    def delete_spool(self, spool_id):
        with self.lock:
            spool = self.spool(spool_id)
            if any(line.get("spool") == spool_id for job in self.data["jobs"] for line in job["lines"]):
                raise UserError("Prints are charged to this spool, so it can't be deleted. Mark it as finished instead.")
            self.data["spools"].remove(spool)
            self._forget_choices([spool_id])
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

    def _lines(self, job_id, indexes):
        """The lines for one line number, or for the several of a combined entry."""
        return [self._line(job_id, index) for index in (indexes if isinstance(indexes, list) and indexes else [indexes])]

    def _alike(self, line):
        """The line itself, plus every other one that waits for the same filament."""
        key = self.link_key(line)
        return [line] + [other for _job, _index, other in self._waiting_lines()
                         if other is not line and self.link_key(other) == key]

    def assign(self, job_id, index, spool_id, once=False):
        """Say which spool printed a line. Later prints of that filament use it too, unless it was just this `once`."""
        with self.lock:
            lines, spool = self._lines(job_id, index), self.spool(spool_id)
            if once:
                links, same = self.data["links"], {spool_id, *(twin["id"] for twin in self._twins(spool))}
                for line in lines:
                    line["spool"], line["assigned_at"] = spool_id, time.time()
                    if links.get(self.link_key(line)) in same:      # remembered earlier, and now taken back
                        del links[self.link_key(line)]
                self.save()
                return
            for item in [item for line in lines for item in self._alike(line)]:
                item["spool"], item["assigned_at"] = spool_id, time.time()
            for line in lines:
                self._learn(line)
                if line["preset"]:
                    self.data["links"][self.link_key(line)] = spool_id
            if len(self._twins(spool)) > 1:
                self._put_in_use(spool)
            self.save()

    def track_line(self, job_id, index, grams):
        """Start a spool from a print that is already sent. `grams` is what it held before that."""
        with self.lock:
            line, *more = self._lines(job_id, index)
            if any(item.get("spool") for item in [line, *more]):
                raise UserError("That print already has a spool.")
            spool = self.add_spools([{"name": spool_name(line), "preset": line["preset"], "color": line["color"],
                                      "type": line["type"], "remaining": grams, "sliced": True}])[0]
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

    def set_sort(self, order):
        if order not in SORTS:
            raise UserError("Choose one of the listed orders.")
        with self.lock:
            self.data["sort"] = order
            self.save()

    # -- what the page shows --------------------------------------------------------------------

    def _rolls(self):
        """{spool id: its number} for spools that share their name and colour with another one.

        Finished ones keep counting, so that a number never moves to another roll. The last roll left needs no number.
        """
        rolls, numbers = {}, {}
        for spool in self.data["spools"]:
            rolls.setdefault((spool["name"].casefold(), spool["color"]), []).append(spool)
        for same in rolls.values():
            left = sum(not s["retired"] for s in same)
            for number, spool in enumerate(same, 1):
                if len(same) > 1 and (spool["retired"] or left > 1):
                    numbers[spool["id"]] = number
        return numbers

    def view(self):
        with self.lock:
            by_id = {s["id"]: s for s in self.data["spools"]}
            jobs = []
            for job in reversed(self.data["jobs"][-150:]):
                lines = []
                for indexes in self.entries(job):
                    parts = [job["lines"][index] for index in indexes]
                    line, spool = parts[0], by_id.get(parts[0].get("spool"))
                    lines.append({**line, "grams": round(sum(part["grams"] for part in parts), 2),
                                  "used": round(sum(self.used(job, part) for part in parts), 2),
                                  "settled": bool(spool) and not self.counts(job, line, spool),
                                  "parts": [{key: part[key] for key in ("slot", "preset", "type", "color", "grams")} | {
                                      "line": index, "used": round(self.used(job, part), 2),
                                      "kept": bool(spool) and self.data["links"].get(self.link_key(part)) == spool["id"],
                                      "other": color_name(part["color"]) if spool and len(parts) > 1 and self._other_color(part, spool) else ""} for index, part in zip(indexes, parts)]})
                jobs.append({k: job[k] for k in ("id", "at", "kind", "name", "fraction", "outcome")} | {
                    "lines": lines, "stop": job.get("stop"), "layers": len((self._shares(job, "layers") or [[0]])[0]) - 1})
            spools, rolls = [], self._rolls()
            for spool in self.data["spools"]:
                twins = [] if spool["retired"] else self._twins(spool)
                spools.append({**spool, "remaining": self.remaining(spool), "group": (twins or [spool])[0]["id"], "twin": len(twins) > 1,
                               "roll": rolls.get(spool["id"], 0), "kind": (spool["type"] or preset_type(spool["preset"])).upper(),
                               "shade": color_name(spool["color"]), "tone": color_order(spool["color"]),
                               "current": len(twins) > 1 and self._current(twins) == spool["id"]})
            return {"spools": spools, "waiting": self.waiting(),
                    "jobs": jobs, "low_g": self.data["low_g"], "theme": self.data["theme"], "sort": self.data["sort"], "path": self.path, "notice": self.notice,
                    "replaced": bool(self.replaced), "newer": self.newer and {"at": self.newer[1], "holds": self.newer[2]}}


# ---------------------------------------------------------------------------------------------------
# Backups
# ---------------------------------------------------------------------------------------------------

def contents(data):
    def count(items, word):
        return f"{len(items)} {word}" + ("" if len(items) == 1 else "s")
    return f"{count(data['spools'], 'spool')} and {count(data['jobs'], 'print')}"


def read_backup(text):
    """(ledger data, when it was saved). Takes over known fields only, each checked, since the file may be damaged."""
    try:
        raw = json.loads(text)
    except ValueError:
        raw = None
    if not isinstance(raw, dict) or raw.get("backup") != "Spool Ledger":
        raise UserError("That is not a Spool Ledger backup. Choose a file you made with Save a backup.")
    try:
        if raw["schema"] > SCHEMA:
            raise UserError("That backup comes from a newer Spool Ledger. Update the plugin first.")
        data = {**Ledger._empty(), "low_g": to_grams(raw["low_g"]),
                "theme": raw["theme"] if raw["theme"] in ("light", "dark") else "system",
                "sort": raw["sort"] if raw.get("sort") in SORTS else "name",
                "spools": [_backup_spool(spool) for spool in raw["spools"]], "jobs": [_backup_job(job) for job in raw["jobs"]]}
        if raw.get("numbered", True):
            Ledger._drop_numbers(data["spools"])
        Ledger._correct_types(data["spools"], data["jobs"])
        known = {spool["id"] for spool in data["spools"]}
        if len(known) != len(data["spools"]) or len({job["id"] for job in data["jobs"]}) != len(data["jobs"]) \
                or any(line["spool"] not in known | {None} for job in data["jobs"] for line in job["lines"]):
            raise ValueError("the spools and prints don't belong together")
        data["links"] = {str(key): spool for key, spool in raw["links"].items() if spool in known}
        return data, _number(raw["saved_at"])
    except (KeyError, TypeError, ValueError, AttributeError, IndexError):
        raise UserError("That backup is damaged, so nothing was changed.") from None


def _number(value, low=0.0, high=1e11):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise ValueError(f"{value!r} is out of range")
    return value


def _key(value):
    if not re.fullmatch(r"[0-9a-f]{12}", value):
        raise ValueError("not an id")
    return value


def _backup_spool(raw):
    return {"id": _key(raw["id"]), "name": str(raw["name"])[:80], "preset": str(raw["preset"])[:200], "type": str(raw["type"])[:40],
            "color": norm_color(raw["color"]), **{key: _number(raw[key]) for key in ("full_g", "tare_g", "base_g", "base_at", "created_at")},
            "retired": raw["retired"] is True, "in_use": raw["in_use"] is True}


def _backup_job(raw):
    job = {"id": _key(raw["id"]), "at": _number(raw["at"]), "name": str(raw["name"]), "device": str(raw["device"]),
           "kind": str(raw["kind"]), "outcome": str(raw["outcome"]), "fraction": _number(raw["fraction"], 0, 1), "lines": []}
    for item in raw["lines"]:
        line = {"slot": int(item["slot"]), "type": str(item["type"]), "preset": str(item["preset"]), "color": norm_color(item["color"]),
                "grams": _number(item["grams"]), "spool": item["spool"] and _key(item["spool"])}
        if "assigned_at" in item:
            line["assigned_at"] = _number(item["assigned_at"])
        if "share" in item:
            line["share"] = _number(item["share"], 0, 1)
        if item.get("ignored") is True:
            line["ignored"] = True
        job["lines"].append(line)
    if raw.get("stop"):
        job["stop"] = {key: int(raw["stop"][key]) for key in (("at", "of") if "at" in raw["stop"] else ("percent",))}
    if "profile" in raw:
        profile = json.loads(raw["profile"])
        for shares in (shares for kind in profile.values() for shares in kind.values()):
            for share in shares:
                _number(share, 0, 1.001)
        job["profile"] = raw["profile"]
    return job


# ---------------------------------------------------------------------------------------------------
# Home Assistant
# ---------------------------------------------------------------------------------------------------

def _mqtt_text(value):
    data = value.encode()
    return struct.pack("!H", len(data)) + data


def _mqtt_packet(kind, body):
    size, length = len(body), b""
    while True:
        size, digit = size >> 7, size & 127
        length += bytes([digit | 128 if size else digit])
        if not size:
            return bytes([kind]) + length + body


def _mqtt_read(stream):
    """(kind, body) of the next packet from the broker."""
    head = stream.read(1)
    size = shift = 0
    while head:
        digit = stream.read(1)
        if not digit:
            break
        size |= (digit[0] & 127) << shift
        shift += 7
        if digit[0] < 128:
            body = stream.read(size)
            if len(body) == size:
                return head[0] & 0xF0, body
            break
        if shift > 21:
            break
    raise ConnectionError("the connection was closed")


def mqtt_publish(host, port, user, password, messages, only=()):
    """Hand {topic: text} to an MQTT 3.1.1 broker, which keeps them. Returns once it has confirmed every one.

    `only` lists patterns of topics. Whatever the broker still keeps under them that is not in `messages` is removed.
    """
    # Orca asks the user about every way out. An HTTPConnection is one question that names the host, also for a host
    # name, where a plain socket is several. Only its connection is used.
    link = http.client.HTTPConnection(host, port, timeout=HA_TIMEOUT)
    try:
        link.connect()
        stream = link.sock.makefile("rb")
        flags = 2 | (0x80 if user else 0) | (0x40 if user and password else 0)
        link.sock.sendall(_mqtt_packet(0x10, _mqtt_text("MQTT") + bytes([4, flags]) + struct.pack("!H", 60)
                                       + _mqtt_text("spool-ledger-" + new_id()[:8])
                                       + (_mqtt_text(user) if user else b"") + (_mqtt_text(password) if user and password else b"")))
        kind, body = _mqtt_read(stream)
        if kind != 0x20 or len(body) != 2:
            raise ConnectionError("it did not answer like an MQTT broker")
        if body[1]:
            raise UserError("Home Assistant did not accept that username and password." if body[1] in (4, 5)
                            else f"The MQTT broker refused the connection (code {body[1]}).")
        if only:
            link.sock.sendall(_mqtt_packet(0x82, b"\0\1" + b"".join(_mqtt_text(topic) + b"\0" for topic in only)) + _mqtt_packet(0xC0, b""))
            kept = []
            while kind != 0xD0:      # the answer to the ping comes after what the broker keeps
                kind, body = _mqtt_read(stream)
                if kind == 0x30:
                    kept.append(body[2:2 + int.from_bytes(body[:2], "big")].decode())
            link.sock.sendall(_mqtt_packet(0xA2, b"\0\2" + b"".join(map(_mqtt_text, only))))
            messages = {**{topic: "" for topic in _settings_first(kept) if topic not in messages}, **messages}
        waiting = set()
        for number, (topic, text) in enumerate(messages.items(), 1):
            link.sock.sendall(_mqtt_packet(0x33, _mqtt_text(topic) + struct.pack("!H", number) + text.encode()))      # confirmed and kept
            waiting.add(struct.pack("!H", number))
        while waiting:
            kind, body = _mqtt_read(stream)
            if kind == 0x40:
                waiting.discard(body[:2])
        link.sock.sendall(_mqtt_packet(0xE0, b""))
    finally:
        link.close()


def _settings_first(topics):
    """An empty text removes a sensor. Its settings go before its figures, so that it never shows as unknown."""
    return sorted(topics, key=lambda topic: not topic.endswith("/config"))


def ha_messages(spools, low_g, slots, now):
    """{topic: text} that makes Home Assistant show the spools. `slots` is {spool id: slot}, or None if not known."""
    messages, rows, low = {}, [], []

    def sensor(key, name, topic, template, **more):
        messages[f"homeassistant/sensor/spool_ledger/{key}/config"] = json.dumps({
            "name": name, "unique_id": f"spool_ledger_{key}", "state_topic": topic, "value_template": template,
            "device": {"identifiers": ["spool_ledger"], "name": "Spool Ledger", "manufacturer": "cooper645", "model": "OrcaSlicer plugin"},
            "origin": {"name": "Spool Ledger", "sw_version": VERSION}, **more}, ensure_ascii=False)

    for spool in sorted((s for s in spools if not s["retired"]), key=lambda s: (s["name"].casefold(), s["roll"])):
        left, slot = spool["remaining"], slots.get(spool["id"], "")
        name = spool["name"] + (f" (spool {spool['roll']})" if spool["roll"] else "")
        status = "Check weight" if left < 0 else "Running low" if left < low_g else "OK"
        if status != "OK":
            low.append(name)
        row = {"name": name, "left": left, "place": slot or "In stock", "material": spool["kind"], "color": spool["color"], "shade": spool["shade"]}
        rows.append(row)
        topic = f"spool_ledger/{spool['id']}"
        sensor(spool["id"], name, topic, "{{ value_json.left }}", json_attributes_topic=topic,
               json_attributes_template="{{ {'place': value_json.place, 'material': value_json.material, 'color': value_json.color, "
                                        "'shade': value_json.shade, 'full': value_json.full, 'status': value_json.status} | tojson }}",
               unit_of_measurement="g", device_class="weight", state_class="measurement", suggested_display_precision=0, icon="mdi:printer-3d-nozzle")
        messages[topic] = json.dumps({**row, "full": spool["full_g"], "status": status}, ensure_ascii=False)
    every, only = "spool_ledger/all", "{{ {'%s': value_json.%s} | tojson }}"
    sensor("total", "Filament left", every, "{{ value_json.total }}", json_attributes_topic=every, json_attributes_template=only % ("spools", "spools"),
           unit_of_measurement="g", device_class="weight", state_class="measurement", suggested_display_precision=0, icon="mdi:weight-gram")
    sensor("low", "Running low", every, "{{ value_json.low | count }}", json_attributes_topic=every, json_attributes_template=only % ("spools", "low"),
           state_class="measurement", icon="mdi:alert-circle-outline")
    sensor("changed", "Last change", "spool_ledger/changed", "{{ value }}", device_class="timestamp", entity_category="diagnostic")
    messages[every] = json.dumps({"total": round(sum(max(0, row["left"]) for row in rows), 2), "low": low, "spools": rows}, ensure_ascii=False)
    messages["spool_ledger/changed"] = datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds")
    return messages


class HomeAssistant:
    """Optional: sends the spools to the user's own Home Assistant, through its MQTT broker.

    The broker keeps the last figures, so they are there with this computer off and after Home Assistant restarts.
    The login has a file of its own, which is never part of a backup and never sent to the page.

    It sends on the thread that changed something, because Orca would ask the user once more for a thread. It only connects
    when a figure changed, gives up after HA_TIMEOUT seconds and then waits HA_PAUSE seconds before it tries again.
    """

    def __init__(self, folder):
        self.path = os.path.join(folder, HA_FILE)
        self.busy = threading.Lock()      # Orca's question lets other events in on the same thread
        self.problem = ""
        self.paused_until = 0.0
        self.saved = None                 # {host, port, user, password, sent: {topic: digest}, slots, at}
        try:
            with open(self.path, encoding="utf-8") as handle:
                saved = json.load(handle)
            if isinstance(saved, dict) and all(key in saved for key in ("host", "port", "user", "password", "sent", "slots", "at")):
                self.saved = saved
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as error:
            print(f"Spool Ledger: could not read the Home Assistant settings: {error}")

    def view(self):
        """What the page may know. Whether there is a password, but not which."""
        saved = self.saved
        return {"on": bool(saved), "problem": self.problem,
                **({"host": saved["host"], "port": saved["port"], "user": saved["user"], "password": bool(saved["password"]), "at": saved["at"]} if saved else {})}

    def _save(self, saved):
        temp = self.path + ".tmp"
        with open(temp, "w", encoding="utf-8") as handle:
            os.chmod(temp, 0o600)      # before the password is in it
            json.dump(saved, handle, ensure_ascii=False)
        os.replace(temp, self.path)
        self.saved = saved

    def connect(self, values, spools, low_g, slots):
        """Try what the user entered, and keep it only if everything arrived."""
        host = re.sub(r"^\w+://", "", str(values.get("host") or "").strip()).split("/")[0]
        if host.count(":") == 1:      # people copy it from the browser, but 8123 is the port of the web page
            host = host.split(":")[0]
        if not re.fullmatch(r"[\w.:-]+", host):
            raise UserError("Enter the address of your Home Assistant, such as 192.168.1.20.")
        port = str(values.get("port") or "").strip() or "1883"
        if not port.isdigit() or not 0 < int(port) < 65536:
            raise UserError("The port must be a number. It is usually 1883.")
        user, password, old = str(values.get("user") or "").strip(), str(values.get("password") or ""), self.saved
        if not password and old and (old["host"], old["port"], old["user"]) == (host, int(port), user):
            password = old["password"]      # left empty: no change
        same = old and old["host"] == host
        saved = {"host": host, "port": int(port), "user": user, "password": password,
                 "sent": old["sent"] if same else {}, "slots": old["slots"] if old else {}, "at": 0}
        paused = self.paused_until
        with self._alone():
            try:
                self._send(saved, spools, low_g, slots, everything=True)
            except UserError:
                self.paused_until = paused      # a typo here says nothing about the connection in use
                raise

    @contextmanager
    def _alone(self):
        if not self.busy.acquire(blocking=False):      # waiting could hang Orca, see above
            raise UserError("Spool Ledger is still talking to Home Assistant. Try again in a moment.")
        try:
            yield
        finally:
            self.busy.release()

    def due(self):
        """Whether an update that failed can be tried again."""
        return bool(self.problem) and time.time() >= self.paused_until

    def update(self, spools, low_g, slots):
        """Send what changed, if anything did. A failure is kept for the page and never gets in the way of tracking."""
        if not self.saved or time.time() < self.paused_until or not self.busy.acquire(blocking=False):
            return
        try:
            self._send(self.saved, spools, low_g, slots)
        except UserError as error:
            self.problem = str(error)
        finally:
            self.busy.release()

    def _send(self, saved, spools, low_g, slots, everything=False):
        now = time.time()
        if slots is None:      # Orca has not heard from the printer yet
            slots = saved["slots"]
        wanted = ha_messages(spools, low_g, slots, now)
        digests = {topic: hashlib.sha256(text.encode()).hexdigest()[:16] for topic, text in wanted.items()}
        changed = {topic: text for topic, text in wanted.items() if everything or saved["sent"].get(topic) != digests[topic]}
        gone = [topic for topic in saved["sent"] if topic not in wanted]
        if not gone and set(changed) <= {"spool_ledger/changed"}:
            return
        # When connecting, clear out spools that another copy of the plugin, or an earlier connection, left behind.
        self._publish(saved, {**{topic: "" for topic in _settings_first(gone)}, **changed}, HA_TOPICS if everything else ())
        self._save({**saved, "sent": digests, "slots": slots, "at": now})

    def _publish(self, saved, messages, only=()):
        try:
            mqtt_publish(saved["host"], saved["port"], saved["user"], saved["password"], messages, only)
        except PermissionError:
            self.paused_until = math.inf      # until the user presses a button: never ask over and over
            raise UserError("Orca did not allow the connection. Try again and choose Yes when it asks.") from None
        except UserError:
            self.paused_until = time.time() + HA_PAUSE
            raise
        except (OSError, http.client.HTTPException, UnicodeError) as error:
            self.paused_until = time.time() + HA_PAUSE
            raise UserError(f"No answer from {saved['host']} on port {saved['port']} ({getattr(error, 'strerror', None) or error}). Check the address, and that the MQTT "
                            "broker is running in Home Assistant.") from None
        self.problem, self.paused_until = "", 0.0

    def disconnect(self):
        """Take the sensors away and forget the login. Returns what to tell the user."""
        with self._alone():
            saved, text = self.saved, "Home Assistant is disconnected and the spools are gone from it."
            if not saved:
                return ""
            try:
                self._publish(saved, {topic: "" for topic in _settings_first(saved["sent"])})
            except UserError:
                text = "Home Assistant is disconnected. It could not be reached, so it still shows the last figures. To remove " \
                       "them, connect again and then press Disconnect."
            os.remove(self.path)
            self.saved, self.problem, self.paused_until = None, "", 0.0
            return text


# ---------------------------------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------------------------------

PAGE = r"""<!DOCTYPE html>
<html lang="en" data-theme="system"><head><meta charset="utf-8"><title>Spool Ledger</title>
<style>
  * { box-sizing: border-box; } [hidden] { display: none !important; }
  body { margin: 0; padding: 22px 26px 64px; font-size: 13px; line-height: 1.45; }
  main { max-width: 820px; margin: 0 auto; }
  h1 { font-size: 19px; margin: 0; } h2 { font-size: 15px; margin: 0; }
  header { padding-bottom: 14px; border-bottom: 2px solid var(--sl-line); } header svg { width: 39px; height: 28px; flex: none; margin-right: 2px; }
  .area { margin-top: 18px; padding: 0 18px; background: var(--sl-panel); border: 1px solid var(--sl-soft); border-radius: 12px; }
  .top { display: flex; align-items: center; gap: 12px; min-height: 48px; border-bottom: 1px solid var(--sl-line); } .top h2 { flex: 1; }
  .area > .row:last-child, .area > .fold:last-child, #shelf > :last-child, .area > .body:last-child, .area > .set:last-child, .area > .ask:last-child { border-bottom: 0; }
  header, .bar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  header h1, .grow { flex: 1; min-width: 0; }
  .muted { color: var(--sl-muted); } .num { font-variant-numeric: tabular-nums; white-space: nowrap; }
  .name { font-weight: 600; overflow-wrap: anywhere; } .sub { font-size: 12px; overflow-wrap: anywhere; }
  button.quiet { background: transparent; color: var(--orca-fg); border: 1px solid var(--sl-outline); }
  button.link { background: none; border: 0; padding: 2px 4px; color: var(--orca-fg); text-decoration: underline; }
  button:focus-visible, select:focus-visible, input:focus-visible, summary:focus-visible { outline: 2px solid var(--orca-accent); outline-offset: 1px; }
  select, input, textarea { max-width: 100%; border-color: var(--sl-outline); }
  /* --sl-line is the accent, softened: it marks the areas and their headings. --sl-soft separates rows, --sl-outline draws buttons. */
  html { --sl-muted: #5f696c; --sl-panel: #f6f9f9; --sl-line: #8fcac3; --sl-soft: #d6e6e4; --sl-outline: #93aeab; --sl-flange: #dfe4e4; --sl-track: #c3cbcc; --sl-edge: rgba(20,30,32,.55); --sl-low-bg: #fde8d8; --sl-low: #9a3412; }
  html[data-orca-theme=dark]:not([data-theme=light]), html[data-theme=dark] { --sl-muted: #b0b0b4; --sl-panel: #343437; --sl-line: #2f7f75; --sl-soft: #46524f; --sl-outline: #6f8d88; --sl-flange: #d8d5cb; --sl-track: #8f8d86; --sl-edge: rgba(255,255,255,.65); --sl-low-bg: #5b2c12; --sl-low: #ffd2b0; }
  /* Orca sets these for its own theme. They are only replaced when the user picked the other one here. */
  html[data-theme=light] { color-scheme: light; --orca-bg: #ffffff; --orca-fg: #262e30; --orca-border: #dbdbdb; --orca-accent: #009688; }
  html[data-theme=dark] { color-scheme: dark; --orca-bg: #2d2d31; --orca-fg: #efeff0; --orca-border: #4a4a51; --orca-accent: #00675b; }
  .update { display: flex; align-items: center; gap: 6px 10px; flex-wrap: wrap; margin-top: 14px; padding: 9px 9px 9px 16px; border: 1px solid var(--sl-line); border-radius: 8px; background: var(--sl-panel); } .update .grow { min-width: 200px; }
  .news { max-height: 38vh; overflow: auto; padding: 2px 14px 12px; border: 1px solid var(--sl-soft); border-radius: 8px; background: var(--sl-panel); overflow-wrap: anywhere; } .news p { margin: 6px 0; } .news h3:first-child { margin-top: 10px; }
  .status { margin-top: 18px; padding: 14px 16px; border: 1px solid var(--orca-border); border-left: 5px solid #ea580c; border-radius: 8px; }
  .status b { display: block; font-size: 15px; }
  .on { margin: 14px 0 0; color: var(--sl-muted); } .on b { color: var(--orca-fg); } .on i { display: inline-block; width: 9px; height: 9px; border-radius: 50%; background: #16a34a; margin-right: 8px; }
  .warn { display: flex; gap: 6px 22px; align-items: center; flex-wrap: wrap; margin-top: 14px; padding: 10px 16px; background: var(--sl-low-bg); color: var(--sl-low); border-radius: 7px; } .warn b { margin-right: auto; } .warn .dot { margin-right: 7px; }
  .low { display: inline-block; background: var(--sl-low-bg); color: var(--sl-low); border-radius: 4px; padding: 1px 8px; font-size: 12px; font-weight: 600; }
  .note { margin-top: 12px; padding: 12px 16px; border: 1px solid var(--sl-soft); border-radius: 8px; }
  .status.ok { border-left-color: #16a34a; } .status b { display: block; font-size: 15px; }
  .ask { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; padding: 12px 0; border-bottom: 1px solid var(--sl-soft); }
  .ask .grow { min-width: 200px; } .ask input { width: 74px; text-align: right; }
  .dot { display: inline-block; flex: none; width: 14px; height: 14px; border-radius: 50%; border: 1.5px solid var(--sl-edge); vertical-align: -2px; }
  .dot.none { background: repeating-linear-gradient(45deg, transparent 0 3px, rgba(128,128,128,.6) 3px 4px); }
  .ams { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); margin: 0 -18px; padding: 16px 0; }
  .bay { text-align: center; padding: 0 8px; min-width: 0; } .bay + .bay { border-left: 1px solid var(--sl-soft); } .bay .name { min-height: 19px; } .long .bay .name { min-height: 38px; }
  .bay .at { color: var(--sl-muted); font-weight: 600; margin-bottom: 6px; } .bay .sub { min-height: 24px; padding-top: 2px; } .bay input { width: 66px; text-align: right; } .bay .weight { font-size: 19px; font-weight: 700; font-variant-numeric: tabular-nums; line-height: 1.35; }
  .bay .acts { display: flex; flex-wrap: wrap; justify-content: center; align-items: center; gap: 4px; margin-top: 6px; } .bay label { display: block; margin-top: 4px; }
  .ring { display: block; width: 128px; max-width: 100%; margin: 0 auto 8px; } .ring .flange { fill: var(--sl-flange); } .ring .track { fill: var(--sl-track); } .ring .fil { stroke: rgba(20,30,32,.5); } .ring .hub { fill: var(--sl-panel); } .ring text { fill: var(--orca-fg); font-size: 15px; font-weight: 700; text-anchor: middle; }
  .ring.none .flange { fill: none; stroke: var(--sl-track); stroke-width: 2; stroke-dasharray: 5 5; }
  .units { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; } .units { padding: 16px 0; } .ams + .units { border-top: 1px solid var(--sl-soft); } .unit { border: 1px solid var(--sl-soft); border-radius: 10px; padding: 10px 0; min-width: 0; } .unit h3 { font-size: 13px; margin: 0 14px 8px; }
  .unit:last-child:nth-child(odd) { grid-column: 1 / -1; justify-self: center; width: calc(50% - 6px); } .unit.many { width: 100% !important; }
  .unit.single .ams { grid-template-columns: repeat(auto-fit, minmax(84px, 100px)); justify-content: center; }
  .unit .ams { margin: 0; padding: 0; } .unit .bay { padding: 0 4px; } .unit .bay .name { font-size: 12px; line-height: 1.3; min-height: 31px; display: flex; align-items: center; justify-content: center; } .unit .weight { font-size: 14px; } .unit .ring { width: 66px; margin-bottom: 5px; } .unit .ring text { font-size: 21px; } .unit .ring .full { font-size: 17px; } .unit .bay .at { margin-bottom: 3px; font-size: 12px; } .unit .low { padding: 1px 5px; font-size: 11px; } .unit button { padding: 3px 8px; font-size: 12px; } .unit .acts { margin-top: 2px; }
  .right { text-align: right; } .top label { white-space: nowrap; } .top #find { width: 170px; } .kind { margin: 0; padding: 14px 0 6px; font-size: 13px; border-bottom: 1px solid var(--sl-soft); }
  .row { display: grid; grid-template-columns: 12px 14px minmax(0, 1fr) 150px 40px 76px 82px; gap: 11px; align-items: center; min-height: 50px; padding: 5px 0; border-bottom: 1px solid var(--sl-soft); }
  .row .num, .fold .num { font-weight: 600; text-align: right; } .row .muted.num { font-weight: 400; } .row > :last-child { text-align: right; } .row.kid { padding-left: 38px; } .row.kid .name { font-weight: 400; } .row .low { margin-left: 6px; }
  .row.put { grid-template-columns: 12px 14px minmax(0, 1fr) 110px 40px 70px 182px; } .row.put > :last-child { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 6px; }
  .tiles { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; margin-top: 6px; } .tile { display: flex; flex-direction: column; align-items: center; gap: 5px; padding: 10px 4px; min-width: 0; } .tile .sub { max-width: 100%; overflow-wrap: anywhere; line-height: 1.25; }
  .gauge { height: 12px; border-radius: 6px; border: 1.5px solid var(--sl-edge); background: var(--sl-track); overflow: hidden; } .gauge i { display: block; height: 100%; box-shadow: 1.5px 0 0 var(--sl-edge); }
  button.fold { width: 100%; background: none; border: 0; border-bottom: 1px solid var(--sl-soft); border-radius: 0; color: var(--orca-fg); text-align: left; } button.fold.row { padding: 5px 0; }
  .chev { width: 12px; height: 12px; display: block; } [aria-expanded=true] > .chev { transform: rotate(90deg); }
  .fold.job { display: grid; grid-template-columns: 12px minmax(0, 1fr) auto 76px 130px; gap: 11px; align-items: center; min-height: 44px; padding: 5px 0; } .fold.job[aria-expanded=true] { border-bottom-color: transparent; }
  .job .muted, .job .flag { margin-left: 8px; } .dots { display: flex; } .dots .dot + .dot { margin-left: -4px; } .when { color: var(--sl-muted); text-align: right; }
  .body { padding: 0 0 14px 23px; border-bottom: 1px solid var(--sl-soft); } .body .act { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; margin-top: 8px; }
  .flag { color: #d9480f; color: color-mix(in srgb, #e8590c 72%, var(--orca-fg)); font-weight: 600; }
  .line { display: flex; align-items: center; gap: 8px; margin-top: 5px; flex-wrap: wrap; } .line .num { min-width: 64px; text-align: right; font-weight: 600; }
  summary { cursor: pointer; font-weight: 600; } #more > summary { display: flex; align-items: center; gap: 11px; min-height: 48px; list-style: none; } #more > summary::-webkit-details-marker { display: none; } #more[open] > summary { border-bottom: 1px solid var(--sl-line); } #more[open] .chev { transform: rotate(90deg); }
  .set { display: flex; align-items: center; justify-content: space-between; gap: 8px 20px; flex-wrap: wrap; padding: 11px 0; border-bottom: 1px solid var(--sl-soft); } .set > :first-child { flex: 1; min-width: 200px; } .set input { width: 74px; text-align: right; }
  .seg { display: flex; border: 1px solid var(--sl-outline); border-radius: 6px; overflow: hidden; } .seg button, .seg button.quiet { border: 0; border-radius: 0; padding: 6px 15px; } .seg button + button, .seg button.quiet + button { border-left: 1px solid var(--sl-outline); } .seg button:focus-visible { outline-offset: -3px; }
  .empty { padding: 10px 0; margin: 0; } .note button { margin-left: 8px; } .note .bar button { margin: 8px 0 0; } .note.ok { border-left: 5px solid #16a34a; }
  .steps { list-style: none; margin: 0; padding: 0; } .steps li { display: flex; gap: 14px; padding: 13px 0; border-bottom: 1px solid var(--sl-soft); } .steps div > b { display: block; font-size: 14px; } .steps i { flex: none; width: 26px; height: 26px; border-radius: 50%; border: 1.5px solid var(--sl-outline); display: grid; place-items: center; font-style: normal; font-weight: 700; }
  .steps .done div > b { font-weight: 400; color: var(--sl-muted); } .steps .now i { background: var(--orca-accent); border-color: var(--orca-accent); color: #fff; } .steps .done i { background: #16a34a; border-color: #16a34a; color: #fff; } .area .foot { margin: 0; padding: 11px 0; }
  .swap { display: flex; align-items: center; gap: 12px; margin: 0 0 14px; padding: 10px 12px; border: 1px solid var(--sl-soft); border-radius: 8px; background: var(--sl-panel); }
  details + .swap { margin: 14px 0 0; }
  footer { position: fixed; left: 0; right: 0; bottom: 0; padding: 0 26px; background: var(--orca-bg); border-top: 1px solid var(--sl-line); font-size: 12px; } footer > div { display: flex; align-items: center; gap: 2px 14px; max-width: 820px; min-height: 36px; margin: 0 auto; }
  footer button.link { display: flex; align-items: center; gap: 6px; text-decoration: none; color: var(--sl-muted); font-size: 12px; } footer button.link:hover { color: var(--orca-fg); text-decoration: underline; } .cup { width: 17px; height: 17px; }
  .qr { display: block; width: 168px; margin: 0 auto 6px; background: #fff; border-radius: 8px; } #a-done { min-height: 20px; margin-top: 6px; }
  .veil { z-index: 1; position: fixed; inset: 0; background: rgba(0,0,0,.45); display: flex; align-items: flex-start; justify-content: center; padding: 6vh 16px; overflow: auto; }
  .sheet { background: var(--orca-bg); color: var(--orca-fg); border: 1px solid var(--orca-border); border-radius: 10px; padding: 18px 20px; width: 440px; max-width: 100%; }
  .sheet h2 { margin: 0 0 14px; padding-bottom: 11px; border-bottom: 1px solid var(--sl-line); } .sheet label { display: block; margin: 10px 0 3px; font-size: 12px; color: var(--sl-muted); }
  .sheet input:not([type=color]):not([type=checkbox]):not([type=radio]):not([type=file]), .sheet select, .sheet textarea { width: 100%; }
  .sheet input[type=color] { width: 52px; height: 30px; padding: 2px; } .sheet details { margin-top: 16px; }
  .sheet .bar { margin-top: 18px; justify-content: flex-end; }
  .sheet label.pick { display: flex; gap: 8px; align-items: center; margin: 14px 0 0; font-size: 13px; color: var(--orca-fg); }
  .keep:empty { display: none; } .keep { margin-top: 14px; padding: 10px 12px; border: 1px solid var(--sl-soft); border-radius: 8px; background: var(--sl-panel); } .sheet .keep label.pick { margin-top: 8px; } .keep input { margin: 0; accent-color: var(--orca-accent); }
  .sheet.wide { width: 620px; } .sheet h3 { font-size: 13px; margin: 16px 0 4px; } .sheet ul, .sheet ol { margin: 0; padding-left: 20px; } .sheet li { margin: 4px 0; }
  .chooser { position: relative; } .field, .list [role=option] { display: flex; align-items: center; gap: 9px; min-height: 34px; padding: 5px 10px; cursor: default; user-select: none; -webkit-user-select: none; }
  .field { border: 1px solid var(--sl-outline); border-radius: 6px; } .field::after { content: ""; flex: none; width: 6px; height: 6px; margin: -3px 2px 0 2px; border: solid currentColor; border-width: 0 1.6px 1.6px 0; transform: rotate(45deg); } .field:focus-visible { outline: 2px solid var(--orca-accent); outline-offset: 1px; }
  .list { position: absolute; z-index: 2; left: 0; right: 0; top: 100%; margin-top: 4px; padding: 4px; overflow: auto; background: var(--orca-bg); border: 1px solid var(--sl-outline); border-radius: 8px; box-shadow: 0 8px 24px rgba(0,0,0,.28); } .list.up { top: auto; bottom: 100%; margin: 0 0 4px; }
  .list [role=option] { border-radius: 5px; } .list .at { background: var(--sl-soft); } .list [aria-selected=true] .grow { font-weight: 600; } .chooser .grow { overflow-wrap: anywhere; } .dot.blank { visibility: hidden; } .dot.rainbow { background: conic-gradient(#e53935, #fdd835, #43a047, #1e88e5, #8e24aa, #e53935); }
  .list.grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); width: 390px; max-width: 80vw; right: auto; }
  .many { display: grid; grid-template-columns: 138px minmax(0, 1fr) 72px 72px 24px; gap: 8px; align-items: center; margin-bottom: 8px; } .many.head { margin-bottom: 4px; font-size: 12px; color: var(--sl-muted); } .many input { min-height: 34px; } .many input:not([type=color]):not(:first-of-type) { text-align: right; }
  .many button.link { text-decoration: none; padding: 4px; } .tray { display: flex; align-items: center; gap: 9px; padding: 0 10px; } .shade { position: relative; } .sheet .shade > input { position: absolute; left: 7px; top: 6px; width: 24px; height: 22px; min-height: 0; padding: 0; } .off { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
  @media (max-width: 700px) { .units { grid-template-columns: minmax(0, 1fr); } .unit { width: 100% !important; } }
  @media (max-width: 620px) { .top:has(#sort) { flex-wrap: wrap; padding: 10px 0; } .top:has(#sort) h2 { flex: 1 0 100%; } .top #find { flex: 1; min-width: 0; } .many { grid-template-columns: minmax(0, 1fr) 72px 60px 24px; margin-bottom: 16px; } .many.head { display: none; } .many > [id$=-name] { grid-column: 1 / -1; grid-row: 1; } .big { grid-template-columns: repeat(2, minmax(0, 1fr)); row-gap: 18px; } .big .bay:nth-child(3) { border-left: 0; }
    .row { grid-template-columns: 12px 14px minmax(0, 1fr) 40px 70px 82px; } .row.put { grid-template-columns: 12px 14px minmax(0, 1fr) 40px 62px; } .row.put > :last-child { grid-column: 3 / -1; } .fold.put > :last-child { display: none; } .row .gauge { display: none; } .row.kid { padding-left: 20px; } .fold.job { grid-template-columns: 12px minmax(0, 1fr) auto 70px; } .fold.job .when { display: none; } }
</style></head><body><main>
<header>%ICON%<h1>Spool Ledger</h1><button class="quiet" data-act="help">How it works</button><button data-act="add">Add spool</button></header>
<div id="error" role="alert"></div><div id="app"><p class="muted empty">Loading your spools…</p></div>
</main><footer><div><span class="grow muted">Spool Ledger %VERSION%</span><button class="link" data-act="report">Report a problem</button><button class="link" data-act="coffee">%CUP%Buy me a coffee</button></div></footer><div id="modal"></div>
<script>
(function () {
  "use strict";
  var S = null, find = "", all = false, more = false, sheet = null, unfolded = {}, saved = "", later = "";
  var $ = function (id) { return document.getElementById(id); };
  function esc(v) { return String(v == null ? "" : v).replace(/[&<>"']/g, function (c) { return "&#" + c.charCodeAt(0) + ";"; }); }
  function g(v) { return (Math.round(v * 100) / 100).toLocaleString(undefined, {maximumFractionDigits: 2}) + " g"; }
  function g0(v) { return Math.abs(v) < 10 ? (Math.round(v * 10) / 10).toLocaleString() + " g" : Math.round(v).toLocaleString() + " g"; }      // whole grams for the overview
  function area(title, aside, html) { return '<section class="area"><div class="top"><h2>' + title + '</h2>' + (aside || "") + '</div>' + html + '</section>'; }
  function send(m) { orca.postMessage(m); }
  function dot(c) { return '<span class="dot' + (c ? '" style="background:' + esc(c) : ' none') + '"></span>'; }
  function spool(id) { return S.spools.find(function (s) { return s.id === id; }); }
  function nth(s) { return s.roll ? ' <span class="muted">spool ' + s.roll + '</span>' : ""; }      // tells rolls with the same name apart
  function called(s) { return s.name + (s.roll ? " (spool " + s.roll + ")" : ""); }
  function active() { return S.spools.filter(function (s) { return !s.retired; }); }
  function short(p) { return (p || "").split(" @")[0]; }
  function btn(act, id, text, cls) { return '<button class="' + (cls || "quiet") + '" data-act="' + act + '" data-id="' + esc(id) + '">' + text + '</button>'; }
  // A list to choose a spool from. The system's own lists cannot show a coloured circle. The choice is kept in a hidden field called `id`.
  function chooser(id, label, list, sel, extra) {
    list = list.slice().sort(function (a, b) { var x = slotOf(a) || "~", y = slotOf(b) || "~"; return x < y ? -1 : x > y ? 1 : byName([a], [b]) || a.roll - b.roll; });      // the loaded ones first
    var rows = list.map(function (s) {
      var at = slotOf(s), html = dot(s.color) + '<span class="grow">' + esc(s.name) + nth(s) + (at || s.retired ? ' <span class="muted">' + (at ? "in " + esc(at) : "finished") + '</span>' : "") + '</span><span class="num">' + g0(s.remaining) + ' left</span>';
      return {id: s.id, html: html, text: s.name}; }).concat(extra ? [{id: "new", html: '<span class="dot blank"></span><span class="grow">' + esc(extra) + '</span>', text: extra}] : []);
    return '<label id="' + id + '-l">' + label + '</label>' + picker(id, rows, sel, "Choose a spool");
  }
  function picker(id, rows, sel, blank, columns) {
    var now = '<span class="grow muted">' + blank + '</span>';
    rows.forEach(function (r) { if (r.id === sel) now = r.html; });
    return '<div class="chooser"><input type="hidden" id="' + id + '" value="' + esc(sel) + '">' +
      '<div id="' + id + '-box" class="field" role="combobox" tabindex="0" aria-haspopup="listbox" aria-expanded="false" aria-controls="' + id + '-list" aria-labelledby="' + id + '-l ' + id + '-box">' + now + '</div>' +
      '<div id="' + id + '-list" class="list' + (columns ? " grid" : "") + '" data-columns="' + (columns || 1) + '" role="listbox" aria-labelledby="' + id + '-l" hidden>' + rows.map(function (r, i) {
        return '<div id="' + id + '-' + i + '" role="option" data-value="' + esc(r.id) + '" data-text="' + esc(r.text.toLowerCase()) + '" aria-selected="' + (r.id === sel) + '">' + r.html + '</div>'; }).join("") + '</div></div>';
  }
  function choices(box) { return [].slice.call(box.nextSibling.children); }
  function light(box, row) {      // the row the keyboard is on
    choices(box).forEach(function (r) { r.classList.toggle("at", r === row); });
    if (!row) return box.removeAttribute("aria-activedescendant");
    box.setAttribute("aria-activedescendant", row.id); row.scrollIntoView({block: "nearest"});
  }
  function unroll(box, show) {
    var list = box.nextSibling, at = box.getBoundingClientRect(), below = window.innerHeight - at.bottom - 12, up = below < 200 && at.top > below;
    list.hidden = !show; box.setAttribute("aria-expanded", show); list.classList.toggle("up", up); list.style.maxHeight = Math.max(120, Math.min(340, up ? at.top - 12 : below)) + "px";
    light(box, show ? choices(box).find(function (r) { return r.getAttribute("aria-selected") === "true"; }) || choices(box)[0] : null);
  }
  function choose(box, row) {
    var field = box.previousSibling; choices(box).forEach(function (r) { r.setAttribute("aria-selected", r === row); });
    box.innerHTML = row.innerHTML; field.value = row.dataset.value; unroll(box, false); field.dispatchEvent(new Event("change", {bubbles: true}));
  }
  function rolled() { return document.querySelector(".field[aria-expanded=true]"); }
  function chooserKey(ev, box) {      // the same keys as a system list
    var rows = choices(box), shown = rolled() === box, i = rows.findIndex(function (r) { return r.classList.contains("at"); }), wide = +box.nextSibling.dataset.columns;
    var to = {ArrowDown: i + wide, ArrowUp: i - wide, ArrowRight: wide > 1 ? i + 1 : undefined, ArrowLeft: wide > 1 ? i - 1 : undefined, Home: 0, End: rows.length - 1}[ev.key];
    if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
    if (ev.key === "Tab") { if (shown) unroll(box, false); return; }
    if (ev.key.length === 1 && ev.key !== " ") {      // typing a letter goes to the next spool that starts with it
      if (!shown) { unroll(box, true); i = -1; }
      var hit = rows.slice(i + 1).concat(rows.slice(0, i + 1)).find(function (r) { return r.dataset.text.indexOf(ev.key.toLowerCase()) === 0; }); if (hit) light(box, hit);
    } else if (ev.key === "Enter" || ev.key === " ") { if (shown) choose(box, rows[i]); else unroll(box, true); }
    else if (to === undefined) return;
    else if (!shown) unroll(box, true);
    else light(box, rows[Math.max(0, Math.min(rows.length - 1, to))]);
    ev.preventDefault();
  }
  function share(left, full) { return Math.max(0, Math.min(1, left / (full || 1000))); }
  function low(s) { return s.remaining < 0 ? "Check weight" : s.remaining < S.low_g ? "Running low" : ""; }
  function pill(s) { return low(s) ? '<span class="low">' + low(s) + '</span>' : ""; }
  function slotOf(s) { var t = S.ams.find(function (t) { return t.spool === s.id; }); return t && t.slot; }
  function free(t) { return !t.spool && !t.empty; }      // the printer reports a filament that has no spool yet
  function units() {      // Orca names the slots A1 to A4 in the first AMS, B1 to B4 in the second, and HT-A for an AMS HT, which holds one spool.
    var by = {}, single = [];
    S.ams.forEach(function (t) { var unit = /^([A-Z])\d$/.exec(t.slot); if (unit) (by[unit[1]] = by[unit[1]] || []).push(t); else single.push(t); });
    return {ams: Object.keys(by).sort().map(function (k) { return {title: "AMS " + (k.charCodeAt(0) - 64), trays: by[k]}; }), single: single,
      other: single.every(function (t) { return t.slot.indexOf("External") === 0; }) ? "External spool" : "One-spool holders"};
  }
  function names(list) { return list.length > 1 ? list.slice(0, -1).join(", ") + " and " + list[list.length - 1] : list[0]; }
  var REPORT = "%REPORT%", WORKS = "%WORKS%", COFFEE = "%COFFEE%";
  var CHEVRON = '<svg class="chev" viewBox="0 0 12 12" aria-hidden="true"><path d="M4 2l4 4-4 4" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  function fold(key, cls, html, first) {      // a line that opens to show more; `first` is whether it starts open
    var open = key in unfolded ? unfolded[key] : !!first;
    return '<button id="x-' + esc(key) + '" class="fold ' + cls + '" data-act="fold" data-id="' + esc(key) + '" aria-expanded="' + open + '">' + CHEVRON + html + '</button>';
  }
  function isOpen(key, first) { return key in unfolded ? unfolded[key] : !!first; }
  function planText() {
    var need = {}, open = 0, total = 0, short = [];
    S.plan.forEach(function (l) { total += l.grams; if (l.spool) need[l.spool] = (need[l.spool] || 0) + l.grams; else open += 1; });
    Object.keys(need).forEach(function (id) { var s = spool(id); if (s.remaining < need[id]) short.push(called(s) + " by " + g0(need[id] - s.remaining)); });
    return {short: short, text: "Your last slice needs " + g0(total) + (short.length ? "." : open ? ". You are asked which spool it uses once you print." : ", and " + (Object.keys(need).length > 1 ? "every spool has enough." : "there is enough."))};
  }
  function planHtml() {
    var open = isOpen("plan");
    return btn("fold", "plan", open ? "Hide" : "Show each colour", "link").replace("<button", '<button id="x-plan" aria-expanded="' + open + '"') + (open ? S.plan.map(function (l) {
      var s = l.spool && spool(l.spool);
      return '<div class="line"><span class="num">' + g(l.grams) + '</span>' + lineDot(l) + '<span>' + (s ? esc(s.name) + nth(s) : esc(short(l.preset) || l.type)) + '</span><span>' + (s ? "has " + g(s.remaining) : "no spool matches yet") + '</span></div>'; }).join("") : "");
  }
  function noticeHtml() {
    return (S.newer ? '<div class="note"><b>Another copy of Spool Ledger on this computer has newer spools.</b><br>It holds ' + esc(S.newer.holds) + ', last changed: ' + esc(when(S.newer.at)) + '. If you use them, you can undo it until you close Orca.<div class="bar">' +
      btn("newer", "yes", "Use the newer spools") + btn("newer", "no", "Keep these") + '</div></div>' : "") + (S.notice ? '<div class="note">' + esc(S.notice) + (S.replaced ? btn("undo-restore", "", "Undo") : "") + '</div>' : "") + (saved ? '<div class="note ok" role="status">' + esc(saved) + '</div>' : "");
  }
  function updateHtml() {
    var u = S.update; if (!u || later === u.version) return "";
    return '<div class="update" role="status"><span class="grow"><b>Spool Ledger ' + esc(u.version) + ' is available.</b> <span class="muted">You have %VERSION%.</span></span>' + btn("later", "", "Later", "link") + btn("update", "", "See what\'s new", "main") + '</div>';
  }
  function notes(text) {      // release notes are Markdown: lists, bold and links are enough
    var list = false, html = "";
    text.split(/\r?\n/).forEach(function (line) {
      var item = /^\s*[-*] +(.*)$/.exec(line), body = esc(item ? item[1] : line.replace(/^#+ +/, "").trim()).replace(/!?\[([^\]]*)\]\([^)]*\)/g, "$1").replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/`([^`]+)`/g, "$1");
      if (!!item !== list) { html += item ? "<ul>" : "</ul>"; list = !!item; }
      if (body) html += item ? "<li>" + body + "</li>" : "<p>" + body + "</p>";
    });
    return html + (list ? "</ul>" : "");
  }
  function updateSheet() {
    var u = S.update; if (!u) return;
    open("What\'s new in Spool Ledger", '<div class="news" tabindex="0" aria-label="Changes">' + (u.news.map(function (n) { return '<h3>' + esc(n.version) + '</h3>' + (notes(n.text) || '<p class="muted">No notes for this version.</p>'); }).join("") || '<p class="muted">No notes for this version.</p>') + '</div>' +
      '<h3>To update</h3><ol><li>In Orca\'s menu, open <b>File > Plugins</b> and select <b>Spool Ledger</b>.</li><li>Press <b>Update</b>, next to <b>Latest Version</b>.</li><li>If <b>Activate</b> is not ticked afterwards, tick it. Orca may ask for permission again.</li></ol>' +
      '<p class="sub muted">Your spools and prints stay as they are. Orca doesn\'t let a plugin update itself, so this takes a few presses there.</p>', "Close", close);
    $("modal").querySelector("[data-act=close]").remove(); $("modal").querySelector(".sheet").classList.add("wide"); $("modal").querySelector("[type=submit]").focus();
  }
  function isNew() { return !S.spools.length && !S.jobs.length; }
  function guideHtml() {      // the first start: what is still missing, one step at a time
    var at = S.ams.length ? 2 : S.log_low ? 0 : 1;
    var steps = [["Let Orca share your AMS", "In Orca, open <b>Help > Troubleshoot Center</b> and set <b>Log level</b> to <b>info</b>."],
      ["Connect your printer", "Open Orca's <b>Device</b> page, select your printer and wait until it is online. Then come back here."],
      ["Track your spools", S.ams.length ? "Your filament is listed below. Type how many grams are left, or keep 1000 for a full spool. A guess is fine. Then press <b>" + (S.ams.filter(function (t) { return t.type; }).length > 1 ? "Track all" : "Track it") + "</b>." : "Your filament is listed here, ready to track."]];
    return noticeHtml() + area("Three steps to start", "", '<ol class="steps">' + steps.map(function (s, i) {
      return '<li class="' + (i < at ? "done" : i === at ? "now" : "") + '"' + (i === at ? ' aria-current="step"' : "") + '><i aria-hidden="true">' + (i < at ? "✓" : i + 1) + '</i><div><b>' + s[0] + '</b>' + (i < at ? "" : '<span class="muted step">' + s[1] + '</span>') + '</div></li>'; }).join("") + '</ol>' +
      '<div class="set"><div><b>Have more spools?</b><div class="sub muted">Add everything you own on one page, with or without an AMS.</div></div>' + btn("many", "", "Add several spools") + '</div>' +
      '<p class="muted foot">Moving from another computer? ' + btn("restore-file", "", "Restore a backup", "link") + '</p>');
  }
  function statusHtml() {
    var s = S.status, plan = S.plan.length ? planText() : null, lows = active().filter(low).sort(function (a, b) { return !slotOf(a) - !slotOf(b) || a.remaining - b.remaining; });
    var html = s.ok ? '<div class="on" role="status"><i></i><b>' + esc(s.title) + '.</b> ' + esc(plan ? plan.text : s.text) + (plan ? " " + planHtml() : "") + '</div>' :
      '<div class="status" role="status"><b>' + esc(s.title) + '</b>' + esc(s.text) + '</div>';
    html += noticeHtml();
    if (plan && plan.short.length) html += '<div class="warn" role="status"><b>Not enough for your last slice</b><span>Short: ' + esc(names(plan.short)) + '</span></div>';
    if (lows.length) html += '<div class="warn"><b>' + (lows.length > 1 ? lows.length + " spools are running low" : "1 spool is running low") + '</b>' + lows.slice(0, 3).map(function (s) {
      return '<span>' + dot(s.color) + esc(called(s) + (slotOf(s) ? " in " + slotOf(s) : s.stock ? " in stock" : "") + ", " + g0(s.remaining)) + '</span>'; }).join("") + (lows.length > 3 ? '<span>and ' + (lows.length - 3) + ' more</span>' : "") + '</div>';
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
    if (!S.ams.length) return '<div class="note">' + esc(S.ams_why) + ' ' + btn("refresh", "", "Check again", "link") + '</div>' + (S.untracked.length ? area("In your open project, not tracked yet", "", S.untracked.map(function (p) {
        return '<div class="ask">' + dot(p.color) + '<div class="grow name">' + esc(short(p.preset)) + '</div>' + weigh("u-" + p.slot, "Left now") + btn("track", p.slot, "Track it", "main") + '</div>'; }).join("")) : "");
    var open = S.ams.filter(free), all = units(), big = all.ams.length === 1, small = big ? [] : all.ams.map(function (u) { return panel(u.title, u.trays); });
    var single = all.single.filter(function (t) { return !t.empty || t.slot.indexOf("External") !== 0; });
    if (single.length) small.push(panel(all.other, single, " single" + (single.length > 4 ? " many" : "")));
    return area(all.ams.length ? "In your AMS" : "On your printer", open.length > 1 ? btn("track-all", "", "Track all " + open.length, "main") : "",
      (big ? '<div class="ams big' + (all.ams[0].trays.some(function (t) { return (t.spool ? called(spool(t.spool)) : t.name).length > 22; }) ? " long" : "") + '">' + all.ams[0].trays.map(function (t) { return bay(t, true); }).join("") + '</div>' : "") + (small.length ? '<div class="units">' + small.join("") + '</div>' : ""));
  }
  function panel(title, trays, cls) {
    return '<section class="unit' + (cls || "") + '"><h3>' + esc(title) + '</h3><div class="ams">' + trays.map(function (t) { return bay(t, false); }).join("") + '</div></section>';
  }
  function bay(t, big) {
    var s = t.spool && spool(t.spool), at = '<div class="at">' + esc(t.slot) + '</div>';
    var says = t.says ? '<div class="sub muted">Printer says ' + esc(t.says) + '</div>' : "";
    if (t.empty) return '<div class="bay">' + at + ring(null, null) + '<div class="name muted">Empty</div>' + (says || (big ? '<div class="sub muted">or its filament is not set on the Device page</div>' : "")) + (t.stock.length ? '<div class="acts">' + btn("stock", t.slot, big ? "Pick from stock" : "From stock", "link") + '</div>' : "") + '</div>';
    if (!s) return '<div class="bay">' + at + ring(t.color, null) + '<div class="name">' + esc(t.name) + '</div>' + (big ? weigh("a-" + t.slot, "Left") : "") + '<div class="acts">' + btn(big ? "track-ams" : "swap", t.slot, "Track it", big && S.ams.filter(free).length > 1 ? "quiet" : "main") + (t.stock.length ? btn("stock", t.slot, big ? "It was in stock" : "In stock", "link") : "") + '</div></div>';
    return '<div class="bay">' + at + ring(s.color, share(s.remaining, s.full_g)) + '<div class="name"><span>' + esc(s.name) + nth(s) + '</span></div><div class="weight">' + g0(s.remaining) + '</div>' + (pill(s) || !says ? '<div class="sub">' + pill(s) + '</div>' : "") + says + '<div class="acts">' + btn("edit", s.id, "Edit").replace("<button", '<button aria-label="Edit ' + esc(called(s)) + ' in ' + esc(t.slot) + '"') +
      btn("take-out", t.slot, big ? "Move to stock" : "To stock", "link").replace("<button", '<button aria-label="Move ' + esc(called(s)) + ' in ' + esc(t.slot) + ' to stock"') + '</div></div>';
  }
  function askHtml() {
    return S.waiting.length && area("Which spool was this?", "", S.waiting.map(function (w) {
      var at = '" data-id="' + w.job + '" data-line="' + w.line + '">';
      var s = w.suggest && spool(w.suggest), used = 'Used ' + g(w.grams) + ' in ' + (w.prints > 1 ? w.prints + " prints" : esc(w.name));
      var name = esc(short(w.preset) || w.type || "Unknown filament"), ignore = '<button class="link" data-act="ignore' + at + 'Ignore</button></div>';
      if (s) return '<div class="ask">' + dot(w.color) + '<div class="grow"><div class="name">Was this ' + name + ' your ' + esc(called(s)) + '?</div><div class="sub muted">' + used + '. ' + (w.slot ? 'Closest colour in your AMS, slot ' + esc(w.slot) + '.' : 'Closest colour you track.') + '</div></div>' +
        '<button data-spool="' + s.id + '" data-act="confirm' + at + dot(s.color) + ' Yes, use it</button><button class="quiet" data-act="move' + at + 'No, another</button>' + ignore;
      return '<div class="ask">' + dot(w.color) + '<div class="grow"><div class="name">' + name + ' has no spool yet</div><div class="sub muted">' + used + '</div></div>' +
        weigh("w-" + w.job + "-" + w.line, "Spool had") + '<button data-act="track-line' + at + 'Track it</button>' +
        (active().length ? '<button class="quiet" data-act="move' + at + 'Pick a spool</button>' : '') + ignore;
    }).join("")) || "";
  }
  function gauge(color, part) { return '<span class="gauge" aria-hidden="true"><i style="width:' + part * 100 + '%;background:' + esc(color || "#888888") + '"></i></span><span class="muted right num">' + Math.round(part * 100) + '%</span>'; }
  function spoolRow(s, name) {
    var note = !s.preset && !s.type ? '<div class="sub muted">No filament preset set, so prints can\'t find it</div>' : "";
    var use = !s.twin || S.ams.length ? "" : s.current ? ' <span class="sub muted">Used next</span>' : " " + btn("use", s.id, "Use this one", "link");
    return '<div class="row' + (name ? " kid" : "") + (S.ams.length ? " put" : "") + '"><span></span>' + dot(s.color) + '<div><span class="name">' + esc(name || s.name) + '</span>' + (name && name !== s.name ? "" : nth(s)) + pill(s) + use + note + '</div>' + gauge(s.color, share(s.remaining, s.full_g)) +
      '<span class="num">' + g0(s.remaining) + '</span><span>' + (S.ams.length ? btn("where", s.id, units().ams.length ? "Move to AMS" : "Load") : "") + (s.remaining <= 0 ? btn("retire", s.id, "Finished") : btn("edit", s.id, "Edit")) + '</span></div>';
  }
  var SORTS = {name: "Name", color: "Colour", type: "Type", left: "Least left"}, MANY = 8;      // from this many filaments on, there is a search field
  function left(of) { return of.reduce(function (t, s) { return t + Math.max(0, s.remaining); }, 0); }
  function byName(a, b) { return a[0].name.localeCompare(b[0].name, undefined, {numeric: true, sensitivity: "base"}) || a[0].tone - b[0].tone; }
  function shelf() {      // what is not in the AMS: one entry for each filament and colour, with its rolls
    var groups = {};
    active().forEach(function (s) { if (!S.ams.length || s.stock) (groups[s.group] = groups[s.group] || []).push(s); });
    return Object.keys(groups).map(function (k) { return groups[k]; }).sort(function (a, b) {
      return (S.sort === "color" ? a[0].tone - b[0].tone : S.sort === "left" ? left(a) - left(b) : S.sort === "type" ? !a[0].kind - !b[0].kind || a[0].kind.localeCompare(b[0].kind) : 0) || byName(a, b); });
  }
  function gap(one, two) { return Math.sqrt([1, 3, 5].reduce(function (t, i) { return t + Math.pow(parseInt(one.substr(i, 2), 16) - parseInt(two.substr(i, 2), 16), 2); }, 0)); }
  function near(color) {      // the everyday name of a colour, so that "olive" finds #6B7339
    return color ? COLORS.reduce(function (a, b) { return gap(b[1], color) < gap(a[1], color) ? b : a; })[0] : "";
  }
  function found(s) {
    var text = [s.name, s.preset, s.kind, s.shade, near(s.color), s.color].join(" ").toLowerCase();
    return find.toLowerCase().replace(/gray/g, "grey").split(/\s+/).every(function (word) { return text.indexOf(word) >= 0; });
  }
  function shelfHtml() {
    var list = shelf().filter(function (of) { return of.some(found); }), kind = null, loaded = find ? active().filter(function (s) { return slotOf(s) && found(s); }) : [];
    return (loaded.length ? '<p class="muted empty">' + esc("Loaded now: " + names(loaded.map(function (s) { return s.name + " in " + slotOf(s); }))) + '</p>' : "") +
      (list.length ? "" : '<p class="muted empty">Nothing ' + (S.ams.length ? "in stock " : "") + 'matches "' + esc(find) + '". ' + btn("find-all", "", "Show all", "link") + '</p>') + list.map(function (of) {
      var s = of[0], key = "g-" + s.group, same = of.every(function (x) { return x.name === s.name; }), bad = of.find(low), head = S.sort === "type" && s.kind !== kind ? '<h3 class="kind">' + esc(s.kind || "No material set") + '</h3>' : "";
      kind = s.kind;
      if (of.length === 1) return head + spoolRow(s);
      return head + fold(key, S.ams.length ? "row put" : "row", dot(s.color) + '<span><span class="name">' + esc(s.name) + '</span> <span class="sub muted">' + of.length + ' spools</span>' + (bad ? pill(bad) : "") + '</span>' + gauge(s.color, share(left(of), of.reduce(function (t, x) { return t + (x.full_g || 1000); }, 0))) + '<span class="num">' + g0(left(of)) + '</span><span></span>') +
        (isOpen(key) ? of.map(function (x) { return spoolRow(x, same && x.roll ? "Spool " + x.roll : x.name); }).join("") : "");
    }).join("");
  }
  function spoolsHtml() {
    var list = shelf(); if (list.length < MANY) find = "";
    if (!list.length) return "";
    return area(S.ams.length ? "In stock" : "Spools", (list.length < MANY ? "" : '<input type="text" id="find" aria-label="Find a spool" placeholder="Find a spool" value="' + esc(find) + '">') +
      (list.length < 3 ? "" : '<label class="muted">Sort by <select id="sort">' + Object.keys(SORTS).map(function (k) { return '<option value="' + k + '"' + (S.sort === k ? " selected" : "") + '>' + SORTS[k] + '</option>'; }).join("") + '</select></label>') +
      '<span class="muted num">' + g0(left([].concat.apply([], list))) + ' in all</span>', '<div id="shelf">' + shelfHtml() + '</div>');
  }
  function when(at) {
    var d = new Date(at * 1000), now = new Date(), days = Math.round((new Date(now.getFullYear(), now.getMonth(), now.getDate()) - new Date(d.getFullYear(), d.getMonth(), d.getDate())) / 864e5);
    return (days === 0 ? "Today" : days === 1 ? "Yesterday" : d.toLocaleDateString(undefined, {day: "numeric", month: "short"})) + ", " + d.toLocaleTimeString(undefined, {timeStyle: "short"});
  }
  function lineDot(l) { var s = l.spool && spool(l.spool); return dot(s && s.color || l.color); }      // the spool that was charged, or the sliced colour until there is one
  function jobHtml(j) {
    var part = j.fraction && Math.max(1, Math.round(j.fraction * 100)), ask = j.outcome === "failed" && !j.stop && j.fraction === 1, key = "j-" + j.id;
    var state = !j.lines.length ? "Orca gave no weight" : j.outcome === "stored" && !part ? "Saved to the printer, not deducted" : j.outcome === "cancelled" && !part ? "Cancelled, not deducted" :
      ask ? "Failed. Where did it stop?" : !part ? "Undone" : j.stop ? "Stopped at " + (j.stop.at ? "layer " + j.stop.at + " of " + j.stop.of : j.stop.percent + "%") : part < 100 ? part + "% deducted" : "";
    var total = j.lines.reduce(function (t, l) { return t + l.used; }, 0), head = fold(key, "job", '<span><span class="name">' + esc(j.name) + '</span>' + (state ? '<span class="' + (ask ? "flag" : "muted") + '">' + state + '</span>' : "") + '</span><span class="dots">' +
      j.lines.map(lineDot).join("") + '</span><span class="num">' + g0(total) + '</span><span class="when">' + esc(when(j.at)) + '</span>', ask);
    if (!isOpen(key, ask)) return head;
    var mine = j.lines.filter(function (l) { return l.spool; }), open = mine.filter(function (l) { return !l.settled; });
    var sum = open.reduce(function (t, l) { return t + (part ? l.used : l.grams); }, 0), many = new Set(open.map(function (l) { return l.spool; })).size > 1 ? "spools" : "spool";
    var again = j.outcome === "stored" || j.outcome === "cancelled" ? "Deduct" : "Deduct again";
    function act(button, help) { return '<div class="act">' + button + '<span class="sub muted">' + help + '</span></div>'; }
    var where = btn("part", j.id, ask ? "Where did it stop?" : j.stop ? "Change where it stopped" : "Only part used", ask ? "main" : "quiet");
    return head + '<div class="body">' + (!j.lines.length ? '<span class="muted">Nothing was deducted. Enter the weight under Settings and tools, Log use.</span>' : "") + j.lines.map(function (l) {
      var s = l.spool && spool(l.spool);
      return '<div class="line"><span class="num">' + g(part ? l.used : l.grams) + '</span>' + lineDot(l) + '<span>' + (s ? esc(s.name) + nth(s) : esc(short(l.preset) || l.type)) + '</span>' + (!s || s.retired ? '<span class="muted">' + (s ? "finished" : "no spool") + '</span>' : "") +
        l.parts.filter(function (p) { return p.other; }).map(function (p) { return '<span class="muted">' + g(part ? p.used : p.grams) + ' sliced as ' + p.other.toLowerCase() + '</span>'; }).join("") +
        (l.settled ? '<span class="muted">before the last weight you set</span>' : "") + '<button class="link" data-act="move" data-id="' + j.id + '" data-line="' + l.parts[0].line + '">' + (s ? "Wrong spool?" : "Pick a spool") + '</button></div>';
    }).join("") + (!j.lines.length ? "" : (mine.length && !open.length ? '<p class="sub muted">You set the spool\'s weight after this print, so these buttons no longer change it.</p>' : "") +
      (part ? (ask ? act(where, "The whole print is still deducted, because the printer did not say where it stopped.") : "") + act(btn("undo", j.id, "Undo"), open.length ? "Puts " + g(sum) + " back on your " + many + "." : "") + (ask ? "" : act(where, j.stop ? "If that is not right." : "If it stopped before the end.")) :
        act(btn("redo", j.id, again), open.length ? "Takes " + g(sum) + " off your " + many + "." : ""))) + '</div>';
  }
  function haHtml(set) {
    var h = S.ha; if (!h.on) return set("Home Assistant", "See your spools on your phone, also when you are out. Optional.", btn("ha", "", "Connect"));
    return set("Home Assistant", h.problem ? '<span class="flag" role="status">Not up to date.</span> ' + esc(h.problem) : "Connected to " + esc(h.host) + ". Last sent: " + esc(when(h.at)) + ".",
      '<span class="bar">' + (h.problem ? btn("ha-retry", "", "Try again") : "") + btn("ha", "", "Change") + btn("ha-off", "", "Disconnect") + '</span>');
  }
  function haSheet() {
    var h = S.ha;
    open("Connect Home Assistant", '<p>Your spools show up in Home Assistant, with the weight, colour and AMS slot of each. You can look at them on your phone, but only change them here.</p>' +
      '<ol><li>In Home Assistant, install the <b>Mosquitto broker</b> app, and add <b>MQTT</b> under Devices & services. Already there? Go on.</li><li>In that app\'s <b>Configuration</b>, add a username and password under <b>Logins</b>, just for Spool Ledger. Restart the app.</li><li>Enter them here.</li></ol>' +
      '<label for="h-host">Address of Home Assistant on your network</label><input id="h-host" autocomplete="off" spellcheck="false" placeholder="Such as 192.168.1.20" value="' + esc(h.host) + '">' +
      '<label for="h-user">Username</label><input id="h-user" autocomplete="off" spellcheck="false" value="' + esc(h.user) + '"><label for="h-pass">Password</label><input id="h-pass" type="password" autocomplete="new-password"' + (h.password ? ' placeholder="Leave empty to keep it"' : "") + '>' +
      '<details' + (h.port && h.port !== 1883 ? " open" : "") + '><summary>Details</summary><label for="h-port">Port</label><input id="h-port" inputmode="numeric" value="' + (h.port || 1883) + '"></details>' +
      '<p class="sub muted">Orca asks if the plugin may connect to that address. Choose Yes. Your spools go straight there and nowhere else, and prints are not sent. The password is kept in a file on this computer and is not part of a backup.</p>', "Connect", function () {
      fail(""); send({do: "ha_on", host: val("h-host"), user: val("h-user"), password: $("h-pass").value, port: val("h-port")}); });
    $("modal").querySelector(".sheet").classList.add("wide");
  }
  function moreHtml() {
    var old = S.spools.filter(function (s) { return s.retired; });
    function set(title, text, control) { return '<div class="set"><div><b>' + title + '</b><div class="sub muted">' + text + '</div></div>' + control + '</div>'; }
    return '<details id="more" class="area"' + (more ? " open" : "") + '><summary>' + CHEVRON + '<h2>Settings and tools</h2></summary>' +
      set("Appearance", "System matches OrcaSlicer" + (/Mac/.test(navigator.platform) ? ", which follows your Mac." : "."), '<div class="seg" role="group" aria-label="Appearance">' + ["system", "light", "dark"].map(function (t) {
        return '<button id="t-' + t + '" class="' + (S.theme === t ? "main" : "quiet") + '" data-act="theme" data-id="' + t + '" aria-pressed="' + (S.theme === t) + '">' + t.charAt(0).toUpperCase() + t.slice(1) + '</button>'; }).join("") + '</div>') +
      set("Running low", "Mark a spool when it has less than this left.", '<label><input id="low" type="number" min="0" aria-label="Running low, in grams" value="' + S.low_g + '"> g</label>') +
      set("Log use by hand", "For prints started on the printer itself.", btn("log", "", "Log use")) +
      set("Backup", "Copies your spools and prints to your Downloads folder. Orca asks you first.", '<span class="bar">' + btn("backup", "", "Save a backup") + btn("restore-file", "", "Restore") + '</span>') +
      haHtml(set) + (old.length ? set("Finished spools", old.length > 1 ? old.length + " spools you marked as finished." : "1 spool you marked as finished.", btn("fold", "old", isOpen("old") ? "Hide" : "Show").replace("<button", '<button id="x-old" aria-expanded="' + isOpen("old") + '"')) +
        (isOpen("old") ? old.map(function (s) { return '<div class="line">' + dot(s.color) + '<span class="grow">' + esc(s.name) + nth(s) + '</span>' + btn("restore", s.id, "Bring back") + '</div>'; }).join("") : "") : "") +
      '<p class="sub muted foot">Saved on this computer: ' + esc(S.path) + '</p></details>';
  }
  function render() {
    if (!S) return;
    document.documentElement.dataset.theme = S.theme;
    var y = window.scrollY, at = document.activeElement, jobs = all ? S.jobs : S.jobs.slice(0, 5), typed = {};
    document.querySelectorAll(".ask input, .bay input").forEach(function (e) { typed[e.id] = e.value; });
    $("app").innerHTML = updateHtml() + (isNew() ? guideHtml() : statusHtml()) + askHtml() + (isNew() && !S.ams.length ? "" : amsHtml()) + spoolsHtml() + (S.jobs.length ? area("Prints", S.jobs.length > 5 ? btn("all", "", all ? "Show fewer" : "Show all " + S.jobs.length, "link") : "", jobs.map(jobHtml).join("")) : "") + moreHtml();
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
    var first = $("modal").querySelector("input:not([type=color]):not([type=checkbox]):not([type=hidden]),select,textarea,.field"); if (first) first.focus();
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
    var isNew = !s, from = isNew ? sources() : [], pick = from.length, src = from.find(function (p) { return p.slot === slot; }) || from[0], used = !isNew && S.jobs.some(function (j) { return j.lines.some(function (l) { return l.spool === s.id; }); }); s = s || {name: "", preset: "", color: "", full_g: 1000, tare_g: 0};
    open(isNew ? (slot ? "New spool in " + slot : "Add spool") : called(s), (!isNew ? '<div class="swap"><span class="grow">Have another roll of this filament?</span><button type="button" class="quiet" data-act="roll" data-id="' + s.id + '">Add a roll</button></div>' : "") + (isNew && !slot ? '<div class="swap"><span class="grow">More than one to add?</span><button type="button" class="quiet" data-act="many">Add several</button></div>' : "") + (pick ? '<label for="f-from">Filament</label><select id="f-from">' + from.map(function (p, i) {
        return '<option value="' + i + '"' + (p === src ? " selected" : "") + '>' + esc(p.label) + '</option>'; }).join("") + '<option value="">Another filament</option></select>' : '') +
      (isNew ? '<label for="f-left">Filament left now (g)</label><input id="f-left" inputmode="decimal" value="1000">' :
        '<label for="f-left">Filament left (g)</label><input id="f-left" inputmode="decimal" value="' + s.remaining + '">' + (s.tare_g ? '<label for="f-gross">Or weight on the scale, spool included (g)</label><input id="f-gross" inputmode="decimal">' : '')) +
      '<input type="hidden" id="f-type"><label for="f-name">Name</label><input id="f-name" maxlength="80" value="' + esc(s.name) + '">' +
      '<details' + (isNew && !pick ? " open" : "") + '><summary>Details</summary><label for="f-preset">Filament preset, as in Orca</label><input id="f-preset" list="presets" value="' + esc(s.preset) + '"><datalist id="presets">' + S.presets.map(function (p) { return '<option value="' + esc(p) + '">'; }).join("") + '</datalist>' +
      '<label for="f-color">Colour, as in Orca</label><input type="color" id="f-color"' + (s.color ? "" : " data-unset") + ' value="' + esc((s.color || "#808080").toLowerCase()) + '">' + (s.color ? "" : ' <span id="f-nocolor" class="sub muted">Taken from the first print</span>') +
      '<label for="f-full">Filament when full (g)</label><input id="f-full" inputmode="decimal" value="' + s.full_g + '">' +
      '<label for="f-tare">Empty spool weight (g), only for weighing on a scale</label><input id="f-tare" inputmode="decimal" value="' + (s.tare_g || "") + '"></details>' +
      (used ? '<div id="f-other" class="swap" hidden><span class="grow">Its past prints will show this change too. Is it another spool?</span><button type="button" class="quiet" data-act="another">Add as another spool</button></div>' : "") +
      (isNew ? '' : '<p><button type="button" class="link" data-act="retire" data-id="' + s.id + '">Spool is finished</button> <button type="button" class="link" data-act="delete" data-id="' + s.id + '">Delete</button></p>'),
      isNew ? "Add spool" : "Save", function (ev, another) {
        var left = val("f-left"), gross = val("f-gross");
        if (gross) { left = parseFloat(gross.replace(",", ".")) - s.tare_g; if (!(left >= 0)) return fail("That is less than the empty spool."); }
        if (!isNew && !another && !gross && left === String(s.remaining)) left = "";
        var values = {name: val("f-name") || short(val("f-preset")), preset: val("f-preset"), type: val("f-type"), color: "unset" in $("f-color").dataset ? "" : val("f-color"), full_g: val("f-full"), tare_g: val("f-tare"), remaining: left, in_use: !!slot, slot: slot || ""};
        if (another) { slot = slotOf(s); values.slot = slot || ""; values.in_use = !!slot; values.type = values.preset === s.preset ? s.type : ""; }
        send(isNew || another ? {do: "add_spool", spools: [values]} : {do: "edit_spool", id: s.id, values: values});
      });
    if (pick) fill(src);
    if (used) $("modal").querySelector("form").addEventListener("input", function () {      // a correction or another spool? Only the user knows
      $("f-other").hidden = val("f-name") === s.name && val("f-preset") === s.preset && ("unset" in $("f-color").dataset || val("f-color").toUpperCase() === s.color); });
  }
  // Common filament colours by name, so that nobody has to read a colour code. They only need to be near: the printer's own colour is taken over later.
  var COLORS = [["Black", "#161616"], ["White", "#FFFFFF"], ["Grey", "#8E9089"], ["Silver", "#C0C5CA"], ["Beige", "#E8D9B5"], ["Brown", "#6B4226"], ["Red", "#D32F2F"], ["Orange", "#FF7A1A"], ["Gold", "#C9A227"], ["Yellow", "#FDD835"], ["Neon yellow", "#E4FF0D"], ["Lime", "#9CCC2E"],
    ["Green", "#3E9B35"], ["Dark green", "#1F5A32"], ["Olive", "#6B7339"], ["Teal", "#0FA3A3"], ["Light blue", "#7CC4F0"], ["Blue", "#0B6CC4"], ["Navy", "#1B2A6B"], ["Purple", "#7B3FBF"], ["Magenta", "#D81B8C"], ["Pink", "#F48FB1"], ["Clear", "#E6EEF0"]];
  var made = 0;
  function manyRow(tray, name, left) {      // `tray` is a loaded filament that has no spool yet: its colour and material are known
    var id = "n" + (made += 1), colors = COLORS.map(function (c) { return {id: c[1], html: dot(c[1]) + '<span class="grow">' + c[0] + '</span>', text: c[0]}; }).concat([{id: "other", html: '<span class="dot rainbow"></span><span class="grow">Another</span>', text: "Another"}]);
    return '<div class="many" data-row="' + id + '"' + (tray ? ' data-type="' + esc(tray.type) + '" data-color="' + esc(tray.color) + '"' : "") + '>' +
      (tray ? '<div class="tray">' + dot(tray.color) + '<span class="grow">In ' + esc(tray.slot) + '</span></div>' : '<div class="shade"><span id="' + id + '-color-l" class="off">Colour</span>' + picker(id + "-color", colors, "", "Choose", 3) + '<input type="color" id="' + id + '-own" aria-label="Your own colour" value="#808080" hidden></div>') +
      '<input id="' + id + '-name" maxlength="60" aria-label="Filament" placeholder="Such as SUNLU PETG"' + (tray ? "" : ' list="kinds"') + ' value="' + esc(name) + '">' +
      '<input id="' + id + '-left" inputmode="decimal" aria-label="Grams left on each" value="' + esc(left) + '">' +
      (tray ? '<span class="right muted">1</span>' : '<input id="' + id + '-count" type="number" min="1" max="50" aria-label="How many" value="1">') +
      '<button type="button" class="link" data-act="many-drop" aria-label="Remove this row" title="Remove this row">✕</button></div>';
  }
  function manyRows() {
    return [].slice.call(document.querySelectorAll(".many[data-row]")).map(function (e) {
      var id = e.dataset.row, color = val(id + "-color"), known = COLORS.find(function (c) { return c[1] === color; });
      return {id: id, typed: "typed" in e.dataset, type: e.dataset.type || "", color: e.dataset.color || (color === "other" ? val(id + "-own") : color), shade: known ? known[0] : "", name: val(id + "-name"), remaining: val(id + "-left"), count: val(id + "-count") || 1};
    });
  }
  function manyUsed() { return manyRows().filter(function (r) { return r.color || r.name && r.typed; }); }      // a new row starts with the name above it, which is not an answer yet
  function manyCount() {
    var n = manyUsed().reduce(function (t, r) { return t + (parseInt(r.count, 10) || 0); }, 0);
    $("modal").querySelector("[type=submit]").textContent = n > 1 ? "Add " + n + " spools" : "Add spool";
  }
  function manyMore() {      // most shelves hold one filament in many colours, so the next row starts with the same one
    var rows = manyRows().filter(function (r) { return !r.type; }), last = rows[rows.length - 1];
    $("many").insertAdjacentHTML("beforeend", manyRow(null, last ? last.name : "", "1000"));
    var id = $("many").lastElementChild.dataset.row; $(id + "-color-box").focus(); $(id + "-color-box").scrollIntoView({block: "nearest"}); manyCount();
  }
  function manySheet() {
    var loaded = S.ams.filter(free), kinds = {}; S.project.map(function (p) { return p.preset; }).concat(S.presets).forEach(function (p) { kinds[short(p)] = 1; });
    open("Add several spools", '<p class="muted">One row for each filament and colour. ' + (loaded.length ? "What is in your AMS is listed already. " : "") + 'A guess of the weight is fine.</p>' +
      '<div class="many head" aria-hidden="true"><span>Colour</span><span>Filament</span><span>Left (g)</span><span>How many</span><span></span></div><div id="many">' +
      loaded.map(function (t) { return manyRow(t, t.name, "1000"); }).join("") + manyRow(null, "", "1000") + '</div>' +
      '<datalist id="kinds">' + Object.keys(kinds).map(function (k) { return '<option value="' + esc(k) + '">'; }).join("") + '</datalist>' +
      '<p><button type="button" class="quiet" data-act="many-more">Add a row</button></p>', "Add spool", function () {
      var rows = manyUsed(), bad = rows.find(function (r) { return !r.color || !r.name; });
      if (!rows.length) return fail("Fill in at least one row.");
      if (bad) { $(bad.id + (bad.color ? "-name" : "-color-box")).focus(); return fail(bad.color ? "Type which filament this is, such as SUNLU PETG." : 'Choose a colour for "' + bad.name + '".'); }
      send({do: "add_many", rows: rows}); });
    $("modal").querySelector(".sheet").classList.add("wide"); manyCount();
    var first = $("many").lastElementChild.dataset.row; $(first + "-color-box").focus();
  }
  function rollCount() {
    var n = parseInt(val("r-count"), 10) || 1; $("modal").querySelector("[type=submit]").textContent = n > 1 ? "Add " + n + " rolls" : "Add roll";
    $("r-each").textContent = n > 1 ? "Filament on each new roll (g)" : "Filament on the new roll (g)"; if ($("r-one")) $("r-one").textContent = n > 1 ? "one" : "it";
  }
  function rollSheet(s) {
    var slot = slotOf(s);
    open("More of " + s.name, '<label for="r-count">How many new rolls</label><input id="r-count" type="number" min="1" max="50" value="1"><label for="r-left" id="r-each"></label><input id="r-left" inputmode="decimal" value="' + (s.full_g || 1000) + '">' +
      (slot ? '<label class="pick"><input type="checkbox" id="r-now"><span>Put <span id="r-one"></span> in ' + esc(slot) + ' now. The one there moves to stock.</span></label>' : "") +
      '<p class="sub muted">Each roll gets its own total. ' + (slot ? "Left in stock, a new roll takes over in " + esc(slot) + " when the one there is empty or finished." : "Prints use a new roll when the one before it is empty or finished.") + '</p>', "Add roll", function () {
      send({do: "add_roll", id: s.id, count: val("r-count"), remaining: val("r-left"), slot: slot && $("r-now").checked ? slot : ""}); });
    rollCount(); $("r-count").select();
  }
  function swapped(p, s) {      // clearly another filament than the one sliced: the same rule as swapped() in the ledger
    function preset(x) { return x.preset.trim().replace(/\s+/g, " ").toLowerCase(); }
    return !!p.preset && (!!s.preset && preset(p) !== preset(s) || !!(p.color && s.color) && gap(p.color, s.color) > %NEAR%);
  }
  var moving = null;      // the line of the open moveSheet
  function movingParts() { return moving.parts.filter(function (p) { return !val("m-part") || String(p.line) === val("m-part"); }); }
  function askKeep() {      // a spool that is not what was sliced: just this time, or from now on?
    var s = spool(val("m-spool")), parts = s ? movingParts().filter(function (p) { return swapped(p, s); }) : [], now = "", seen = {};
    if (parts.length && s.id === moving.spool) now = parts.every(function (p) { return p.kept; }) ? "yes" : "no";      // what holds until now
    $("m-keep").innerHTML = !parts.length ? "" : '<div id="m-keep-l">Next time you print ' + parts.filter(function (p) { var k = p.preset + p.color; return !seen[k] && (seen[k] = true); }).map(function (p) { return dot(p.color) + " " + esc(short(p.preset)); }).join(" or ") + ', use this spool again?</div>' +
      [["no", "No, it was just for this print"], ["yes", "Yes, remember it"]].map(function (o) {
        return '<label class="pick"><input type="radio" name="m-keep" value="' + o[0] + '"' + (now === o[0] ? " checked" : "") + '>' + o[1] + '</label>'; }).join("");
  }
  function moveSheet(job, line, suggest) {      // `line` is a line number in the saved print, which can be anywhere in a combined line
    var j = S.jobs.find(function (x) { return x.id === job; }), l = j && j.lines.find(function (x) { return x.parts.some(function (p) { return p.line === line; }); }); if (!l) return;
    if (!active().length) return fail("Add a spool first.");
    var all = l.parts.map(function (p) { return p.line; }), split = l.spool && all.length > 1;      // several filaments of the project came off this spool: one of them may be wrong
    function sliced(p) { return 'sliced as ' + esc(short(p.preset) || p.type) + ' ' + dot(p.color); }
    open("Which spool did this use?", '<p class="muted">' + esc(j.name) + ', ' + g(l.grams) + (split ? "" : ', ' + sliced(l)) + '</p>' + chooser("m-spool", "Spool", active().concat(l.spool && spool(l.spool).retired ? [spool(l.spool)] : []), l.spool || suggest || "", l.spool ? "" : "A spool that is not listed yet") +
      (split ? '<label id="m-part-l">For which part of the print</label>' + picker("m-part", [{id: "", text: "All of it", html: '<span class="grow">All of it, ' + g(l.grams) + '</span>'}].concat(l.parts.map(function (p) {
        return {id: String(p.line), text: "Filament " + p.slot, html: dot(p.color) + '<span class="grow">Filament ' + p.slot + ' in Orca, ' + esc(short(p.preset) || p.type) + '</span><span class="muted">' + g(p.grams) + '</span>'}; })), "", "") : "") +
      '<div id="m-keep" class="keep" role="radiogroup" aria-labelledby="m-keep-l"></div><div id="m-new" hidden><label for="m-left">Filament it had before this print (g)</label><input id="m-left" inputmode="decimal" value="1000"></div>', "Save", function () {
      if (!val("m-spool")) return fail("Choose a spool.");
      if (val("m-spool") === "new") return send({do: "track_line", id: job, line: all, remaining: val("m-left")});
      var keep = $("m-keep").querySelector(":checked");
      if ($("m-keep").innerHTML && !keep) return fail("Choose if later prints use this spool too.");
      send({do: "assign", id: job, line: val("m-part") ? +val("m-part") : all, spool: val("m-spool"), once: !!keep && keep.value === "no"}); });
    moving = l; askKeep();
  }
  function stockSheet(slot) {
    var t = S.ams.find(function (x) { return x.slot === slot; });
    var fresh = t.empty ? "This only changes Spool Ledger. Set the filament on the Device page too." : "It keeps its weight and takes the colour set on the printer.";
    open("Which spool is in " + slot + "?", chooser("k-spool", "Spool from stock", t.stock.map(spool), t.stock[0]) +
      '<p class="sub muted">' + fresh + '</p>', "Use this spool", function () { send({do: "put", id: val("k-spool"), slot: slot}); });
  }
  function whereSheet(s) {      // one press on a slot is all it takes
    var all = units(), many = all.ams.length + (all.single.length ? 1 : 0) > 1;
    function row(title, trays) {
      return (many ? '<h3>' + esc(title) + '</h3>' : "") + '<div class="tiles">' + trays.map(function (t) {
        var now = t.spool && spool(t.spool), color = now ? now.color : t.empty ? null : t.color, name = now ? now.name : t.empty ? "Empty" : t.name;
        return '<button type="button" class="quiet tile" data-act="put" data-id="' + esc(t.slot) + '" data-spool="' + s.id + '"><b>' + esc(t.slot) + '</b>' + (color === null ? '<span class="dot none"></span>' : dot(color)) + '<span class="sub muted">' + esc(name) + '</span></button>'; }).join("") + '</div>';
    }
    open("Move " + called(s) + " to which slot?", all.ams.map(function (u) { return row(u.title, u.trays); }).join("") + (all.single.length ? row(all.other, all.single) : "") +
      '<p class="sub muted">A spool that is there now moves to stock and keeps its weight. This only changes Spool Ledger. If the filament is different, set it on the Device page too.</p>', "", close);
    $("modal").querySelector("[type=submit]").remove(); $("modal").querySelector(".tile").focus();
  }
  function copy(text) {      // the clipboard API is not available in every web view Orca uses
    var e = document.createElement("textarea"); e.value = text; document.body.appendChild(e); e.select(); var done = false; try { done = document.execCommand("copy"); } catch (error) { /* not allowed */ } e.remove(); return done;
  }
  function linkSheet(page, title, text, address, qr) {      // a plain link would load inside this tab, with no way back
    open(title, '<p>' + text + '</p>' + (qr || "") + '<label for="a-link">' + (qr ? "Or use this address" : "Address") + '</label><input id="a-link" readonly value="' + esc(address) + '"><div id="a-done" class="sub" role="status">The first time, Orca asks if it may open your browser. Choose Yes.</div>', "Open in browser", function () { send({do: "open", page: page}); });
    var bar = $("modal").querySelector(".bar"); bar.firstChild.textContent = "Close"; bar.firstChild.insertAdjacentHTML("afterend", '<button type="button" class="quiet" data-act="copy-link">Copy address</button>');
    $("a-link").select();
  }
  function copyLink() {
    var box = $("a-link"), done = copy(box.value); box.focus(); box.select();
    $("a-done").textContent = done ? "Copied. Now paste it into your browser." : "Orca did not allow copying. The address is selected, so press " + (/Mac/.test(navigator.platform) ? "Cmd" : "Ctrl") + "+C.";
  }
  function helpSheet() {
    open("How it works", '<p>Spool Ledger keeps count of the filament on each spool. When you send a print, it takes the weight Orca worked out, purge included, off the spools you used.</p>' +
      '<h3>Start</h3><ol><li>Open the Device page once, so Orca connects to your printer. Then come back here.</li><li>Your loaded filament is listed. If a spool is not full, type how many grams are left. A guess is fine.</li><li>Press <b>Track it</b>, or <b>Track all</b>. Now just print.</li><li>More spools on a shelf? Press <b>Add spool</b>, then <b>Add several</b>.</li></ol>' +
      '<h3>When you change a spool</h3><ul><li><b>Another filament or colour:</b> load it and set it on the Device page. It shows up here with Track it. The old spool moves to In stock and keeps its weight.</li><li><b>A spool you have in stock:</b> press <b>Move to AMS</b> next to it and choose the slot.</li><li><b>You took a spool out:</b> press <b>Move to stock</b> under its slot.</li>' +
      '<li><b>A new roll of the same filament:</b> press <b>Edit</b>, then <b>Add a roll</b>. It waits in stock as a spare, or goes in the slot right away. Bought a few? Say how many.</li><li><b>Back to an older one of the same filament:</b> press <b>Move to AMS</b> next to it. Without an AMS, press <b>Use this one</b>.</li><li><b>A spool is empty:</b> press <b>Edit</b>, then <b>Spool is finished</b>.</li></ul>' +
      '<h3>When a print goes wrong</h3><ul><li><b>It never started:</b> open it under Prints and press <b>Undo</b>.</li><li><b>It failed or you stopped it:</b> nothing to do. Each colour is charged only what it had used by the layer it stopped on. If the printer did not report the layer, you are asked for it.</li><li><b>That layer is wrong:</b> press <b>Change where it stopped</b>.</li><li><b>It came off the wrong spool:</b> press <b>Wrong spool?</b></li></ul>' +
      '<h3>Good to know</h3><ul><li>The weight comes off when you send the print, not when it finishes.</li><li>If a colour does not clearly match a spool, you are asked once and the answer is remembered. If you used another spool just for one print, say so when it asks.</li>' +
      '<li>Prints started on the printer itself are not seen. Add them under Settings and tools, <b>Log use</b>.</li><li>If a weight looks off, press <b>Edit</b> and enter the right one.</li><li>A new name or colour also shows on past prints with that spool. If it is really another spool, press <b>Add as another spool</b> while you edit.</li><li>Everything stays on this computer, unless you connect Home Assistant. <b>Save a backup</b> under Settings and tools makes a copy.</li></ul>' +
      '<h3>Report a problem</h3><p>Tell us on GitHub, with a free account. ' + btn("report", "", "Report a problem", "link").replace("<button", '<button type="button"') + '</p>' +
      '<p class="sub muted">Spool Ledger is free. ' + btn("coffee", "", "Buy me a coffee", "link").replace("<button", '<button type="button"') + '</p>', "Close", close);
    $("modal").querySelector("[data-act=close]").remove(); $("modal").querySelector(".sheet").classList.add("wide");
  }
  function restoreSheet() {
    open("Restore a backup", '<label for="b-file">Choose your backup file</label><input id="b-file" type="file" accept=".json,application/json"><label for="b-text">Or paste its contents</label><textarea id="b-text" rows="5"></textarea>', "Continue", function () { send({do: "restore_preview", text: val("b-text")}); });
  }
  function confirmSheet(m) {
    open("Restore this backup?", '<p>Saved: ' + esc(when(m.saved_at)) + ', with <b>' + esc(m.holds) + '</b>.</p>' + (m.now ? '<p>It <b>replaces</b> what is here now, ' + esc(m.now) + '. You can undo this until you close Orca.</p>' : ""), m.now ? "Replace with the backup" : "Restore", function () { send({do: "restore", text: m.text}); });
  }
  function logSheet() {
    if (!active().length) return fail("Add a spool first.");
    open("Log use by hand", chooser("l-spool", "Spool", active(), "") + '<label for="l-g">Used (g)</label><input id="l-g" inputmode="decimal"><label for="l-note">What for, optional</label><input id="l-note" maxlength="120">', "Deduct", function () {
      if (!val("l-spool")) return fail("Choose a spool.");
      send({do: "log", id: val("l-spool"), grams: val("l-g"), note: val("l-note")}); });
  }
  function partSheet(j) {
    var at = j.stop || {};
    open("Where did it stop?", '<p class="muted">' + esc(j.name) + '</p>' + (j.layers ? '<label for="p-layer">Layer it stopped on, from 1 to ' + j.layers + '</label><input id="p-layer" inputmode="numeric" value="' + (at.at || "") + '">' : "") +
      '<label for="p-pct">' + (j.layers ? "Or the progress the printer showed (%)" : "How much was printed (%)") + '</label><input id="p-pct" inputmode="numeric" value="' + (at.percent || "") + '">' +
      (j.layers ? '<p class="sub muted">Each colour is charged what it had used by then, purge included.</p>' : ""), "Save", function () {
      send({do: "stop", id: j.id, layer: val("p-layer"), percent: val("p-pct")}); });
  }
  function fail(text) { var e = $("sheet-error"); if (sheet && e) e.textContent = text; else $("error").innerHTML = text ? '<p class="flag">' + esc(text) + '</p>' : ""; }
  document.addEventListener("click", function (ev) {
    var box = ev.target.closest(".field"), row = ev.target.closest("[role=option]"), was = rolled();
    if (row) return choose(was, row); if (was) unroll(was, false); if (box) return unroll(box, box !== was);
    var b = ev.target.closest("[data-act]"); if (!b || !S) return;
    var id = b.dataset.id, a = b.dataset.act, p; if (!sheet) { fail(""); saved = ""; }
    if (a === "report") linkSheet("report", "Report a problem", 'Problems are reported on GitHub, with a free account. The address holds the plugin\'s version, and nothing about your spools or prints.</p><p>No problem at all? ' + btn("works", "", "Tell us it works on your printer", "link").replace("<button", '<button type="button"'), REPORT);
    else if (a === "works") linkSheet("works", "It works on my printer", "Your report helps others with the same printer. It is a short form on GitHub, with a free account, and anyone can read it. The address holds the plugin's version, and nothing about your spools or prints.", WORKS);
    else if (a === "copy-link") copyLink();
    else if (a === "coffee") linkSheet("coffee", "Buy me a coffee", "Spool Ledger is free. If it saves you a failed print, you can buy me a coffee. Scan the code with your phone:", COFFEE, '%QR%'); else if (a === "help") helpSheet(); else if (a === "update") updateSheet(); else if (a === "later") { later = S.update.version; render(); } else if (a === "stock") stockSheet(id); else if (a === "add") spoolSheet(); else if (a === "many") manySheet(); else if (a === "many-more") manyMore(); else if (a === "many-drop") { b.closest(".many").remove(); if (!$("many").children.length) manyMore(); manyCount(); } else if (a === "edit") spoolSheet(spool(id)); else if (a === "close") close();
    else if (a === "ha") haSheet(); else if (a === "ha-off") send({do: "ha_off"}); else if (a === "ha-retry") send({do: "ha_retry"});
    else if (a === "newer") send({do: "newer", value: id === "yes"});
    else if (a === "refresh") send({do: "refresh"}); else if (a === "log") logSheet(); else if (a === "restore-file") restoreSheet(); else if (a === "backup") { saved = ""; send({do: "backup"}); } else if (a === "undo-restore") send({do: "undo_restore"});
    else if (a === "track") { p = S.untracked.find(function (x) { return String(x.slot) === id; }); send({do: "add_spool", spools: [{name: short(p.preset), preset: p.preset, color: p.color, remaining: val("u-" + id)}]}); }
    else if (a === "track-ams" || a === "track-all") send({do: "add_spool", spools: S.ams.filter(function (t) { return a === "track-all" ? free(t) : t.slot === id; }).map(function (t) {
      return {name: t.name, type: t.type, color: t.color, remaining: val("a-" + t.slot)}; })});
    else if (a === "confirm") { p = S.waiting.find(function (w) { return w.job === id && w.line === +b.dataset.line; });
      if (p && swapped(p, spool(b.dataset.spool)) && S.jobs.some(function (j) { return j.id === id; })) moveSheet(id, p.line, b.dataset.spool); else send({do: "assign", id: id, line: +b.dataset.line, spool: b.dataset.spool}); }
    else if (a === "another") { fail(""); sheet(null, true); } else if (a === "roll") rollSheet(spool(id)); else if (a === "swap") spoolSheet(null, id);
    else if (a === "fold") { unfolded[id] = b.getAttribute("aria-expanded") !== "true"; render(); } else if (a === "theme") send({do: "theme", value: id});
    else if (a === "track-line") send({do: "track_line", id: id, line: +b.dataset.line, remaining: val("w-" + id + "-" + b.dataset.line)});
    else if (a === "move") moveSheet(id, +b.dataset.line); else if (a === "ignore") send({do: "ignore", id: id, line: +b.dataset.line});
    else if (a === "where") whereSheet(spool(id)); else if (a === "put") send({do: "put", id: b.dataset.spool, slot: id}); else if (a === "take-out") send({do: "take_out", slot: id});
    else if (a === "find-all") { find = $("find").value = ""; $("shelf").innerHTML = shelfHtml(); $("find").focus(); }
    else if (a === "use") send({do: "use", id: id}); else if (a === "all") { all = !all; render(); }
    else if (a === "undo") send({do: "fraction", id: id, value: 0}); else if (a === "redo") send({do: "fraction", id: id, value: 1});
    else if (a === "part") partSheet(S.jobs.find(function (j) { return j.id === id; }));
    else if (a === "retire" || a === "restore") send({do: "retire", id: id, value: a === "retire"}); else if (a === "delete") send({do: "delete_spool", id: id});
  });
  document.addEventListener("submit", function (ev) { ev.preventDefault(); if (sheet) { fail(""); sheet(); } });
  document.addEventListener("mousedown", function (ev) { if (ev.target.closest("[role=option]")) ev.preventDefault(); });      // the field keeps the keyboard
  document.addEventListener("mousemove", function (ev) { var row = ev.target.closest("[role=option]"); if (row && rolled()) choices(rolled()).forEach(function (r) { r.classList.toggle("at", r === row); }); });
  document.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape") { if (rolled()) unroll(rolled(), false); else if (sheet && !($("many") && manyUsed().some(function (r) { return !r.type; }))) close(); return; }      // Escape does not throw away a list being filled in
    if (ev.target.closest(".field")) chooserKey(ev, ev.target.closest(".field"));
    else if (ev.key === "Enter" && ev.target.matches("#many input:not([type=color])")) { ev.preventDefault(); manyMore(); }
  });
  document.addEventListener("input", function (ev) {
    if (ev.target.id === "find") { find = ev.target.value.trim(); $("shelf").innerHTML = shelfHtml(); }
    if (ev.target.id === "r-count") rollCount();
    if (ev.target.closest("#many")) { if (/-name$/.test(ev.target.id)) ev.target.closest(".many").dataset.typed = ""; manyCount(); }
  });
  document.addEventListener("change", function (ev) {
    var t = ev.target;
    if (t.closest("#many")) {
      if (/-color$/.test(t.id)) { var own = $(t.id.replace(/color$/, "own")); own.hidden = t.value !== "other"; if (!own.hidden) own.click(); else $(t.id.replace(/color$/, "name")).focus(); }
      manyCount();
    } else if (t.id === "f-color") colorSet(); else if (t.id === "m-spool") { $("m-new").hidden = t.value !== "new"; askKeep(); } else if (t.id === "m-part") askKeep(); else if (t.name === "m-keep") fail(""); else if (t.id === "low") send({do: "low", grams: t.value}); else if (t.id === "sort") send({do: "sort", value: t.value});
    else if (t.id === "f-from") { if (t.value) fill(sources()[+t.value]); else { $("f-preset").value = ""; $("f-name").value = ""; $("f-type").value = ""; $("modal").querySelector("details").open = true; $("f-preset").focus(); } }
    else if (t.id === "b-file" && t.files[0]) { var r = new FileReader(); r.onload = function () { $("b-text").value = r.result; send({do: "restore_preview", text: r.result}); }; r.onerror = function () { fail("That file could not be read. Paste its contents instead."); }; r.readAsText(t.files[0]); }
  });
  // Filaments may have changed in Orca while this tab was hidden.
  function refresh() { if (!document.hidden && S && !sheet) send({do: "refresh"}); }
  document.addEventListener("visibilitychange", refresh); window.addEventListener("focus", refresh);
  // Orca does not promise either event when its own tabs are switched, and the printer reports at any time.
  setInterval(function () { if (!document.hidden && S && !sheet) send({do: "poll"}); }, 4000);
  orca.onMessage(function (m) {
    if (m.type === "state") { S = m; if (m.done) { close(); fail(""); } render(); }
    else if (m.type === "ha") { if (S) { S.ha = m.ha; render(); } }
    else if (m.type === "backup") confirmSheet(m);
    else if (m.type === "saved") { saved = m.text; fail(""); render(); window.scrollTo(0, 0); }
    else if (m.type === "opened") { if ($("a-done")) $("a-done").textContent = m.text; }
    else if (m.type === "error") { if (!S) $("app").innerHTML = ""; fail(m.text); }
  });
  send({do: "ready"});
})();
</script></body></html>"""


# ---------------------------------------------------------------------------------------------------
# The plugin
# ---------------------------------------------------------------------------------------------------

PAGES = {"coffee": "https://buymeacoffee.com/cooper645",
         "report": f"https://github.com/cooper645/spool-ledger/issues/new?template=problem.yml&version={VERSION}",
         "works": f"https://github.com/cooper645/spool-ledger/issues/new?template=works.yml&version={VERSION}"}


def open_page(name):
    """Open one of PAGES in the user's own browser and return what to tell them.

    Orca shows the user the exact command, asks yes or no, and remembers a yes for that command only.
    """
    try:
        if sys.platform == "win32":
            os.startfile(PAGES[name])
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", PAGES[name]])
    except (OSError, KeyError):
        return "Your browser was not opened. You can copy the address instead."
    return "Opened in your browser."


# A QR code for PAGES["coffee"], one path of dark squares.
COFFEE_QR = ('<svg class="qr" viewBox="-4 -4 37 37" role="img" aria-label="QR code for buymeacoffee.com/cooper645"><path d="'
             'M0 0h7v1h-7z M8 0h1v1h-1z M10 0h2v1h-2z M15 0h6v1h-6z M22 0h7v1h-7z M0 1h1v1h-1z M6 1h1v1h-1z M8 1h4v1h-4z M14 '
             '1h2v1h-2z M18 1h1v1h-1z M22 1h1v1h-1z M28 1h1v1h-1z M0 2h1v1h-1z M2 2h3v1h-3z M6 2h1v1h-1z M9 2h3v1h-3z M13 '
             '2h3v1h-3z M18 2h1v1h-1z M22 2h1v1h-1z M24 2h3v1h-3z M28 2h1v1h-1z M0 3h1v1h-1z M2 3h3v1h-3z M6 3h1v1h-1z M8 '
             '3h3v1h-3z M12 3h1v1h-1z M17 3h1v1h-1z M22 3h1v1h-1z M24 3h3v1h-3z M28 3h1v1h-1z M0 4h1v1h-1z M2 4h3v1h-3z M6 '
             '4h1v1h-1z M9 4h3v1h-3z M13 4h1v1h-1z M19 4h1v1h-1z M22 4h1v1h-1z M24 4h3v1h-3z M28 4h1v1h-1z M0 5h1v1h-1z M6 '
             '5h1v1h-1z M9 5h1v1h-1z M14 5h1v1h-1z M16 5h1v1h-1z M18 5h2v1h-2z M22 5h1v1h-1z M28 5h1v1h-1z M0 6h7v1h-7z M8 '
             '6h1v1h-1z M10 6h1v1h-1z M12 6h1v1h-1z M14 6h1v1h-1z M16 6h1v1h-1z M18 6h1v1h-1z M20 6h1v1h-1z M22 6h7v1h-7z M8 '
             '7h1v1h-1z M13 7h2v1h-2z M17 7h3v1h-3z M0 8h1v1h-1z M2 8h2v1h-2z M5 8h3v1h-3z M9 8h3v1h-3z M13 8h2v1h-2z M16 '
             '8h2v1h-2z M22 8h1v1h-1z M25 8h1v1h-1z M27 8h2v1h-2z M1 9h1v1h-1z M3 9h1v1h-1z M5 9h1v1h-1z M8 9h2v1h-2z M11 '
             '9h1v1h-1z M15 9h1v1h-1z M17 9h3v1h-3z M21 9h4v1h-4z M28 9h1v1h-1z M1 10h6v1h-6z M10 10h2v1h-2z M14 10h1v1h-1z '
             'M16 10h1v1h-1z M18 10h1v1h-1z M21 10h1v1h-1z M26 10h2v1h-2z M0 11h2v1h-2z M7 11h2v1h-2z M11 11h4v1h-4z M18 '
             '11h7v1h-7z M28 11h1v1h-1z M2 12h2v1h-2z M6 12h2v1h-2z M10 12h1v1h-1z M15 12h3v1h-3z M25 12h2v1h-2z M0 13h2v1h-2z '
             'M3 13h1v1h-1z M5 13h1v1h-1z M7 13h1v1h-1z M9 13h1v1h-1z M13 13h1v1h-1z M15 13h1v1h-1z M17 13h1v1h-1z M19 '
             '13h1v1h-1z M22 13h1v1h-1z M26 13h3v1h-3z M0 14h2v1h-2z M4 14h5v1h-5z M11 14h1v1h-1z M14 14h1v1h-1z M16 '
             '14h2v1h-2z M19 14h2v1h-2z M22 14h2v1h-2z M26 14h3v1h-3z M3 15h1v1h-1z M7 15h2v1h-2z M11 15h1v1h-1z M13 '
             '15h1v1h-1z M15 15h2v1h-2z M20 15h1v1h-1z M27 15h1v1h-1z M1 16h1v1h-1z M3 16h1v1h-1z M5 16h2v1h-2z M8 16h1v1h-1z '
             'M16 16h1v1h-1z M18 16h1v1h-1z M20 16h2v1h-2z M24 16h2v1h-2z M27 16h1v1h-1z M3 17h3v1h-3z M9 17h2v1h-2z M12 '
             '17h2v1h-2z M15 17h3v1h-3z M20 17h1v1h-1z M23 17h1v1h-1z M25 17h3v1h-3z M0 18h1v1h-1z M2 18h5v1h-5z M10 '
             '18h1v1h-1z M12 18h1v1h-1z M15 18h1v1h-1z M17 18h1v1h-1z M21 18h1v1h-1z M23 18h2v1h-2z M26 18h1v1h-1z M3 '
             '19h1v1h-1z M5 19h1v1h-1z M7 19h1v1h-1z M9 19h1v1h-1z M11 19h1v1h-1z M15 19h5v1h-5z M21 19h2v1h-2z M26 19h1v1h-1z '
             'M1 20h1v1h-1z M4 20h4v1h-4z M9 20h5v1h-5z M17 20h10v1h-10z M8 21h1v1h-1z M10 21h1v1h-1z M12 21h3v1h-3z M17 '
             '21h2v1h-2z M20 21h1v1h-1z M24 21h5v1h-5z M0 22h7v1h-7z M8 22h2v1h-2z M11 22h1v1h-1z M13 22h1v1h-1z M18 '
             '22h3v1h-3z M22 22h1v1h-1z M24 22h2v1h-2z M27 22h1v1h-1z M0 23h1v1h-1z M6 23h1v1h-1z M8 23h1v1h-1z M10 23h1v1h-1z '
             'M15 23h2v1h-2z M18 23h1v1h-1z M20 23h1v1h-1z M24 23h2v1h-2z M0 24h1v1h-1z M2 24h3v1h-3z M6 24h1v1h-1z M10 '
             '24h2v1h-2z M14 24h4v1h-4z M20 24h5v1h-5z M26 24h2v1h-2z M0 25h1v1h-1z M2 25h3v1h-3z M6 25h1v1h-1z M8 25h2v1h-2z '
             'M11 25h1v1h-1z M14 25h5v1h-5z M21 25h1v1h-1z M24 25h2v1h-2z M28 25h1v1h-1z M0 26h1v1h-1z M2 26h3v1h-3z M6 '
             '26h1v1h-1z M8 26h3v1h-3z M13 26h2v1h-2z M23 26h1v1h-1z M26 26h1v1h-1z M28 26h1v1h-1z M0 27h1v1h-1z M6 27h1v1h-1z '
             'M10 27h1v1h-1z M12 27h5v1h-5z M18 27h1v1h-1z M20 27h1v1h-1z M22 27h1v1h-1z M25 27h1v1h-1z M27 27h1v1h-1z M0 '
             '28h7v1h-7z M8 28h6v1h-6z M18 28h6v1h-6z M27 28h1v1h-1z '
             '"/></svg>')

# The coffee cup in the footer, and the tab's icon: two spools at an angle. Orca draws it 20 pixels high on a bar that is dark in both themes,
# or green when the tab is open.
CUP = '<svg class="cup" viewBox="0 0 18 18" aria-hidden="true"><path d="M3 7.5h9.5v4.8a3 3 0 0 1-3 3H6a3 3 0 0 1-3-3z" fill="#f2a93b"/>' \
      '<path d="M3 7.5h9.5v4.8a3 3 0 0 1-3 3H6a3 3 0 0 1-3-3zM12.5 8.8h1a2 2 0 0 1 0 4.1h-1.1M6 5.2c-.9-1 .9-1.7 0-2.8M9.5 5.2c-.9-1 .9-1.7 0-2.8" ' \
      'fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg>'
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
        self._ha = None
        self._updates = Updates()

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
        return PAGE.replace('data-theme="system"', f'data-theme="{theme}"', 1).replace("%ICON%", ICON.strip()).replace("%CUP%", CUP).replace("%QR%", COFFEE_QR).replace("%NEAR%", str(NEAR_COLOR)).replace("%REPORT%", PAGES["report"]).replace("%COFFEE%", PAGES["coffee"]).replace("%WORKS%", PAGES["works"]).replace("%VERSION%", VERSION)

    @property
    def ledger(self):
        with self._open_lock:
            if self._ledger is None:
                self._ledger = Ledger(orca.host.plugin.storage())
            return self._ledger

    @property
    def ha(self):
        with self._open_lock:
            if self._ha is None:
                self._ha = HomeAssistant(orca.host.plugin.storage())
            return self._ha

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
        if action == "restore_preview":
            data, saved_at = read_backup(msg.get("text") or "")
            self.post_message({"type": "backup", "text": msg["text"], "holds": contents(data), "saved_at": saved_at,
                               "now": contents(ledger.data) if ledger.data["spools"] or ledger.data["jobs"] else ""})
            return
        if action == "backup":
            self.post_message({"type": "saved", "text": self._save_backup()})
            return
        if action == "open":
            self.post_message({"type": "opened", "text": open_page(msg.get("page"))})
            return
        if action == "ha_off":
            text = self.ha.disconnect()
            self._push(done=True)
            self.post_message({"type": "saved", "text": text})
            return
        if action in ("restore", "undo_restore"):
            if action == "restore":
                ledger.restore(msg.get("text") or "")
            else:
                ledger.undo_restore()
            self._seen = ""
        elif action == "newer":
            ledger.take_newer(msg.get("value") is True)
            self._seen = ""
        elif action == "add_spool":
            ledger.add_spools(msg.get("spools") or [])
        elif action == "add_roll":
            ledger.add_roll(item, msg.get("remaining"), msg.get("slot") or "", msg.get("count"))
        elif action == "add_many":
            ledger.add_many(msg.get("rows") or [], self._project[0])
        elif action == "edit_spool":
            ledger.edit_spool(item, msg["values"])
        elif action == "use":
            ledger.use(item)
        elif action == "put":
            ledger.put(item, msg.get("slot"))
        elif action == "take_out":
            ledger.take_out(msg.get("slot"))
        elif action == "retire":
            ledger.retire(item, msg.get("value"))
        elif action == "delete_spool":
            ledger.delete_spool(item)
        elif action == "fraction":
            ledger.set_fraction(item, msg.get("value"))
        elif action == "stop":
            ledger.stop_by_hand(item, msg.get("layer"), msg.get("percent"))
        elif action == "assign":
            ledger.assign(item, msg.get("line"), msg.get("spool"), msg.get("once") is True)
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
        elif action == "sort":
            ledger.set_sort(msg.get("value"))
        elif action not in ("ready", "refresh", "poll", "ha_on", "ha_retry"):
            return
        before = self._project, self._ams, self._updates.view()
        self._look()
        if action == "ha_on":
            self.ha.connect(msg, *self._figures(self._state()))
        elif action == "ha_retry":
            self.ha.paused_until = 0.0
        if action == "poll" and before == (self._project, self._ams, self._updates.view()) and not self.ha.due():
            return
        self._push(done=action not in ("ready", "refresh", "poll"))

    def _save_backup(self):
        """Orca asks the user before a plugin may write outside its own folder, so this is one plain write."""
        home = os.path.expanduser("~")
        folder = os.path.join(home, "Downloads")
        where = "Downloads" if os.path.isdir(folder) else "home"
        name = f"Spool Ledger backup {datetime.now():%Y-%m-%d %H.%M.%S}.json"
        text = self.ledger.backup()
        try:
            with open(os.path.join(folder if where == "Downloads" else home, name), "x", encoding="utf-8") as handle:
                handle.write(text)
        except OSError:
            raise UserError(f"The backup was not saved, because Orca or your computer did not allow writing to your {where} "
                            "folder. Try again and allow it when asked.") from None
        return f"Backup saved in your {where} folder as \"{name}\"."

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
            self._updates.look(storage)

    def _push(self, done=False):
        state = self._state()
        state["done"], state["ha"], state["update"] = done, self.ha.view(), self._updates.view()
        self.post_message(state)
        self.ha.update(*self._figures(state))      # last, because it can take a moment
        if self.ha.view() != state["ha"]:
            self.post_message({"type": "ha", "ha": self.ha.view()})

    @staticmethod
    def _figures(state):
        """What Home Assistant gets to see: the spools, the limit for running low, and where the spools are."""
        return state["spools"], state["low_g"], {t["spool"]: t["slot"] for t in state["ams"] if t["spool"]} if state["ams"] else None

    def _state(self):
        """Everything the page shows."""
        ledger = self.ledger
        with ledger.lock:
            trays = self._trays()      # first, because it tells the ledger what is loaded
            state = {"type": "state", **ledger.view(), "plan": ledger.matched(self._plan), "ams": trays}
            state["project"], state["presets"] = self._project
            state["ams_why"], state["log_low"] = self._ams[1], self._ams[1] == LOG_TOO_LOW
            loaded = {tray["spool"]: tray["slot"] for tray in state["ams"] if tray["spool"]}
            for spool in state["spools"]:      # None: the AMS is not known, so neither is what is on the shelf
                spool["stock"] = spool["id"] not in loaded if state["ams"] and not spool["retired"] else None
            for tray in state["ams"]:
                tray["stock"] = [s["id"] for s in state["spools"]
                                 if s["stock"] and not tray["spool"] and (tray["empty"] or is_type(s, tray["type"]))]
            for ask in state["waiting"]:
                ask["suggest"] = ledger.suggest(ask["job"], ask["line"], loaded)
                ask["slot"] = loaded.get(ask["suggest"], "")
            asked = {(norm_preset(w["preset"]), w["color"]) for w in state["waiting"]}
            state["untracked"] = [] if self._ams[0] else [
                line for line in ledger.matched(self._project[0])
                if not line["spool"] and (norm_preset(line["preset"]), line["color"]) not in asked]
            state["status"] = self._status(state)
            return state

    def _trays(self):
        """The filaments in the AMS, each with the spool it belongs to."""
        ledger, trays, rows = self.ledger, self._ams[0], []
        for tray, spool in zip(trays, ledger.place(trays)):
            note = ledger.slot_note(tray, spool)
            rows.append({**tray, "name": spool_name(tray), "spool": spool, "says": note, "empty": not spool and bool(note or not tray["type"])})
        return rows

    def _status(self, state):
        def say(ok, title, text):
            return {"ok": ok, "title": title, "text": text}

        if self._problem:
            return say(False, "The last job was not tracked", self._problem)
        if state["waiting"]:
            return say(False, "One thing to do", "Say below which spool a filament came from. Your answer can count for later prints too.")
        if not any(not s["retired"] for s in state["spools"]):
            return say(False, "Not tracking yet", "Track a filament below to start." if state["ams"] or state["untracked"]
                       else "Add your first spool to start.")
        return say(True, "Tracking is on", self._seen or "The weight comes off when you send a print.")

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
            self._seen = f"Last slice needs {show_whole(sum(line['grams'] for line in usage))}. " \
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
        self._seen = f"Last print used {show_whole(sum(line['grams'] for line in job['lines']))}."
        with ledger.lock:
            parts, open_lines, below, asks = [], 0, [], []
            loaded = {tray["spool"] for tray in self._trays() if tray["spool"]}
            for entry in ledger.entries(job):
                line, grams = job["lines"][entry[0]], sum(job["lines"][index]["grams"] for index in entry)
                if not line["spool"]:
                    guess = ledger.suggest(job["id"], entry[0], loaded)
                    if guess:
                        asks.append((entry, guess, f"Did the {show(grams)} of {spool_name(line)} in "
                                     f"\"{job['name']}\" come from {ledger.spool(guess)['name']}?"))
                    else:
                        open_lines += 1
                    continue
                spool = ledger.spool(line["spool"])
                left = ledger.remaining(spool)
                parts.append(f"{show(grams)} from {spool['name']} ({show(left)} left)")
                if left < 0 and spool["name"] not in below:
                    below.append(spool["name"])
        if parts:
            self._notify("RegularNotificationLevel", "Deducted " + ", ".join(parts) + ".",
                         "Undo", lambda: self._undo(job["id"]))
        for entry, guess, question in asks:
            self._notify("WarningNotificationLevel", question + " If not, choose the spool in the Spools tab.",
                         "Yes, use it", lambda entry=entry, guess=guess: self._confirm(job["id"], entry, guess))
        if open_lines:
            self._notify("WarningNotificationLevel",
                         f"\"{job['name']}\" used filament that has no spool yet. Open the Spools tab to track it.")
        if below:
            self._notify("WarningNotificationLevel",
                         f"{', '.join(below)}: should have run out by now. Correct its weight in the Spools tab.")

    def _confirm(self, job_id, entry, spool_id):
        lines = self.ledger.job(job_id)["lines"]
        open_lines = [index for index in entry if not lines[index].get("spool")]       # else answered in the tab meanwhile
        if open_lines:
            with self.ledger.lock:
                line, spool = lines[open_lines[0]], self.ledger.spool(spool_id)
                once, name, sliced = self.ledger.swapped(line, spool), spool["name"], f"{color_name(line['color']).lower()} {spool_name(line)}".strip()
            self.ledger.assign(job_id, open_lines, spool_id, once)
            self._push()
            if once:
                self._notify("RegularNotificationLevel", f"Use {name} for {sliced} in later prints too? If it was just for this print, close this.",
                             "Yes, remember it", lambda: self._remember(job_id, open_lines, spool_id))
        return True

    def _remember(self, job_id, indexes, spool_id):
        lines = self.ledger.job(job_id)["lines"]
        if all(lines[index].get("spool") == spool_id for index in indexes):       # else corrected in the tab meanwhile
            self.ledger.assign(job_id, indexes, spool_id)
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
                    entries = [[job["lines"][index] for index in entry] for entry in ledger.entries(job)]
                    used = ", ".join(f"{show(sum(ledger.used(job, line) for line in lines))} of "
                                     f"{ledger.spool(lines[0]['spool'])['name'] if lines[0]['spool'] else spool_name(lines[0])}"
                                     for lines in entries)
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
