# /// script
# requires-python = ">=3.12"
#
# [tool.orcaslicer.plugin]
# name = "Spool Ledger"
# description = "Tracks how much filament is left on each spool. Deducts the sliced weight when a print is sent, with undo."
# author = "cooper645"
# version = "0.1.0"
# ///
"""Spool Ledger: per-spool filament tracking for OrcaSlicer 2.5 and later.

How a print is measured
    Just before Orca sends a print it writes the job as a .3mf in its temp folder. That file lists the
    grams, colour and preset of every filament on the plate, purge included. The plugin reads it on
    PrintJobStarted and deducts on PrintJobFinished, which means "sent", not "print completed".

What Orca does not expose
    The AMS slot picked in the send dialog. Filaments are matched to spools by preset and colour, and
    anything ambiguous is left for the user to assign instead of being guessed.

Locking rule: never call orca.host.ui while holding Ledger.lock. A worker thread that waits for the UI
thread while the UI thread waits for the lock would hang the app.
"""
import hashlib
import json
import os
import re
import threading
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile

import orca

DATA_FILE = "spool_ledger.json"
SCHEMA = 1
SLOTS = ("A1", "A2", "A3", "A4", "EXT")
FRESH_SECONDS = 600          # a job file older than this belongs to some earlier print
FAILED_WINDOW = 3 * 86400    # how long a sent print may still be reported as failed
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
        return {"schema": SCHEMA, "spools": [], "jobs": [], "links": {}, "low_g": 100}

    @staticmethod
    def _read(path):
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict) or not isinstance(data.get("spools"), list) \
                or not isinstance(data.get("jobs"), list):
            raise ValueError("not a spool ledger")
        if data.get("schema", 0) > SCHEMA:
            raise UserError("The saved spools come from a newer Spool Ledger. Update the plugin to open them.")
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

    def remaining(self, spool):
        used = sum(line["grams"] * job["fraction"]
                   for job in self.data["jobs"] for line in job["lines"]
                   if line.get("spool") == spool["id"] and self.counts(job, line, spool))
        return round(spool["base_g"] - used, 2)

    # -- matching -------------------------------------------------------------------------------

    @staticmethod
    def link_key(line):
        return f"{norm_preset(line['preset'])}|{line['color']}"

    def match(self, line, chosen=None):
        """The spool id for a filament, or None when the user has to say."""
        active = {s["id"]: s for s in self.data["spools"] if not s["retired"]}
        picked = (chosen or {}).get((line["slot"], self.link_key(line)))
        if picked in active:
            return picked
        same = [s for s in active.values()
                if line["color"] and s["color"] == line["color"]
                and norm_preset(s["preset"]) == norm_preset(line["preset"])]
        loaded = [s for s in same if s["slot"]]
        if len(loaded) == 1:
            return loaded[0]["id"]
        if len(same) == 1:
            return same[0]["id"]
        if not same:
            linked = self.data["links"].get(self.link_key(line))
            if linked in active:
                return linked
        return None

    def matched(self, usage, chosen=None):
        return [{**line, "spool": self.match(line, chosen)} for line in usage]

    # -- prints ---------------------------------------------------------------------------------

    def add_job(self, name, usage, kind="print", fraction=1.0, outcome="sent", device="", chosen=None):
        with self.lock:
            job = {"id": new_id(), "at": time.time(), "kind": kind, "name": name or "Untitled print",
                   "fraction": fraction, "outcome": outcome, "device": device,
                   "lines": self.matched(usage, chosen)}
            self.data["jobs"].append(job)
            self.save()
            return job

    def shortages(self, usage, chosen=None):
        """[(spool, needed, remaining)] for the spools that cannot cover `usage`."""
        with self.lock:
            needed = {}
            for line in self.matched(usage, chosen):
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

    def _spool_fields(self, values):
        name = str(values.get("name") or "").strip()[:80]
        if not name:
            raise UserError("Give the spool a name.")
        slot = values.get("slot") or ""
        if slot and slot not in SLOTS:
            raise UserError("Unknown AMS slot.")
        return {"name": name, "preset": str(values.get("preset") or "").strip()[:200],
                "color": norm_color(values.get("color")), "slot": slot,
                "full_g": to_grams(values.get("full_g") or 1000, "Full weight"),
                "tare_g": to_grams(values.get("tare_g") or 0, "Empty spool weight")}

    def _free_slot(self, slot, keep=None):
        for spool in self.data["spools"]:
            if slot and spool["slot"] == slot and spool["id"] != keep:
                spool["slot"] = ""

    def add_spool(self, values):
        with self.lock:
            fields = self._spool_fields(values)
            left = values.get("remaining")
            base = fields["full_g"] if left in (None, "") else to_grams(left, "Weight left")
            self._free_slot(fields["slot"])
            now = time.time()
            spool = {"id": new_id(), **fields, "base_g": base, "base_at": now, "created_at": now, "retired": False}
            self.data["spools"].append(spool)
            self.save()
            return spool

    def edit_spool(self, spool_id, values):
        with self.lock:
            spool = self.spool(spool_id)
            fields = self._spool_fields(values)
            self._free_slot(fields["slot"], keep=spool_id)
            spool.update(fields)
            self.save()

    def load_slot(self, slot, spool_id):
        with self.lock:
            if slot not in SLOTS:
                raise UserError("Unknown AMS slot.")
            spool = self.spool(spool_id) if spool_id else None
            self._free_slot(slot)
            if spool:
                spool["slot"] = slot
            self.save()

    def set_remaining(self, spool_id, grams):
        with self.lock:
            spool = self.spool(spool_id)
            spool["base_g"], spool["base_at"] = to_grams(grams, "Weight left"), time.time()
            self.save()

    def retire(self, spool_id, retired):
        with self.lock:
            spool = self.spool(spool_id)
            spool["retired"] = bool(retired)
            if retired:
                spool["slot"] = ""
            self.save()

    def delete_spool(self, spool_id):
        with self.lock:
            spool = self.spool(spool_id)
            if any(line.get("spool") == spool_id for job in self.data["jobs"] for line in job["lines"]):
                raise UserError("Prints are charged to this spool, so it can only be retired.")
            self.data["spools"].remove(spool)
            self.save()

    def set_fraction(self, job_id, fraction):
        with self.lock:
            job = self.job(job_id)
            try:
                job["fraction"] = min(1.0, max(0.0, float(fraction)))
            except (TypeError, ValueError):
                raise UserError("Enter a percentage from 0 to 100.") from None
            self.save()

    def assign(self, job_id, index, spool_id):
        with self.lock:
            job = self.job(job_id)
            try:
                line = job["lines"][int(index)]
            except (IndexError, TypeError, ValueError):
                raise UserError("That print has changed. Try again.") from None
            line["spool"] = self.spool(spool_id)["id"] if spool_id else None
            line["assigned_at"] = time.time()
            if spool_id and line["preset"]:
                self.data["links"][self.link_key(line)] = spool_id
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

    def import_rows(self, rows):
        with self.lock:
            for row in rows:
                left = to_grams(row.get("remaining"), "Weight left")
                self.add_spool({"name": row.get("name"), "preset": row.get("preset"), "color": row.get("color"),
                                "full_g": max(1000, left), "remaining": left})
            return len(rows)

    def set_low(self, grams):
        with self.lock:
            self.data["low_g"] = to_grams(grams, "Low warning")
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
                    lines.append({**line, "settled": bool(spool) and not self.counts(job, line, spool)})
                jobs.append({k: job[k] for k in ("id", "at", "kind", "name", "fraction", "outcome")} | {"lines": lines})
            return {"spools": [{**s, "remaining": self.remaining(s)} for s in self.data["spools"]],
                    "jobs": jobs, "low_g": self.data["low_g"], "path": self.path, "notice": self.notice}


# ---------------------------------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------------------------------

PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Spool Ledger</title>
<style>
  * { box-sizing: border-box; }
  body { margin: 0; padding: 22px 26px 60px; font-size: 13px; line-height: 1.45; }
  main { max-width: 1080px; margin: 0 auto; }
  h1 { font-size: 19px; margin: 0; } h2 { font-size: 14px; margin: 30px 0 10px; }
  header, .bar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  header h1 { flex: 1; } .grow { flex: 1; min-width: 0; }
  .muted { color: var(--orca-muted); } .num { font-variant-numeric: tabular-nums; white-space: nowrap; }
  button.quiet { background: transparent; color: var(--orca-fg); border-color: var(--orca-border); }
  button.link { background: none; border: 0; padding: 2px 4px; color: var(--orca-fg); text-decoration: underline; }
  button:focus-visible, select:focus-visible, input:focus-visible { outline: 2px solid var(--orca-accent); outline-offset: 1px; }
  select, input { max-width: 100%; }
  .ams { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 10px; margin-top: 18px; }
  .slot { border: 1px solid var(--orca-border); border-radius: 8px; padding: 10px; min-width: 0; }
  .slot .top { display: flex; justify-content: space-between; margin-bottom: 8px; font-weight: 600; }
  .slot select { width: 100%; margin-top: 8px; }
  .gauge { height: 8px; border-radius: 4px; background: var(--orca-border); overflow: hidden; }
  .gauge i { display: block; height: 100%; border-radius: 4px; box-shadow: inset 0 0 0 1px rgba(128,128,128,.55); }
  .dot { display: inline-block; flex: none; width: 14px; height: 14px; border-radius: 50%; border: 1px solid rgba(128,128,128,.7); vertical-align: -2px; }
  .dot.none { background: repeating-linear-gradient(45deg, transparent 0 3px, rgba(128,128,128,.6) 3px 4px); }
  .row { display: grid; grid-template-columns: 14px minmax(0, 2fr) minmax(80px, 1fr) 84px auto; gap: 12px; align-items: center; padding: 10px 0; border-bottom: 1px solid var(--orca-border); }
  .name { font-weight: 600; overflow-wrap: anywhere; } .sub { font-size: 12px; overflow-wrap: anywhere; }
  .right { text-align: right; }
  .flag { color: #d9480f; color: color-mix(in srgb, #e8590c 72%, var(--orca-fg)); font-weight: 600; }
  .job { padding: 12px 0; border-bottom: 1px solid var(--orca-border); }
  .line { display: flex; align-items: center; gap: 8px; margin-top: 6px; flex-wrap: wrap; }
  .line .num { width: 72px; text-align: right; } .off .line .num { text-decoration: line-through; opacity: .6; }
  .note { border: 1px solid var(--orca-border); border-left: 4px solid var(--orca-accent); border-radius: 6px; padding: 10px 12px; margin-top: 14px; }
  .note.warn { border-left-color: #ea580c; } .empty { padding: 18px 0; }
  .veil { position: fixed; inset: 0; background: rgba(0,0,0,.45); display: flex; align-items: flex-start; justify-content: center; padding: 6vh 16px; overflow: auto; }
  .sheet { background: var(--orca-bg); color: var(--orca-fg); border: 1px solid var(--orca-border); border-radius: 10px; padding: 18px 20px; width: 460px; max-width: 100%; }
  .sheet h2 { margin: 0 0 12px; } .sheet label { display: block; margin: 10px 0 3px; font-size: 12px; color: var(--orca-muted); }
  .sheet input:not([type=color]):not([type=checkbox]):not([type=file]), .sheet select, .sheet textarea { width: 100%; }
  .sheet input[type=color] { width: 52px; height: 30px; padding: 2px; }
  .two { display: grid; grid-template-columns: 1fr 1fr; gap: 0 12px; } .sheet .bar { margin-top: 18px; justify-content: flex-end; }
  .sheet label.pick { display: flex; gap: 8px; align-items: center; margin: 0; padding: 9px 0; font-size: 13px; border-bottom: 1px solid var(--orca-border); }
  @media (max-width: 720px) { .ams { grid-template-columns: repeat(2, minmax(0, 1fr)); } .row { grid-template-columns: 14px minmax(0, 1fr) 84px; } .row .gauge { display: none; } .row .bar { grid-column: 2 / -1; } }
</style></head><body><main>
<header><h1>Spool Ledger</h1>
  <button class="quiet" data-act="log">Log use</button>
  <button class="quiet" data-act="import">Import</button>
  <button data-act="add">Add spool</button></header>
<div id="error" role="alert"></div><div id="app"><p class="muted empty">Loading your spools…</p></div>
</main><div id="modal"></div>
<script>
(function () {
  "use strict";
  var S = null, retired = false, sheet = null;
  var SLOT = {A1: "AMS 1", A2: "AMS 2", A3: "AMS 3", A4: "AMS 4", EXT: "External"};
  var $ = function (id) { return document.getElementById(id); };
  function esc(v) { return String(v == null ? "" : v).replace(/[&<>"']/g, function (c) { return "&#" + c.charCodeAt(0) + ";"; }); }
  function g(v) { return (Math.round(v * 100) / 100).toLocaleString(undefined, {maximumFractionDigits: 2}) + " g"; }
  function send(m) { orca.postMessage(m); }
  function dot(c) { return '<span class="dot' + (c ? '" style="background:' + esc(c) : ' none') + '"></span>'; }
  function spool(id) { return S.spools.find(function (s) { return s.id === id; }); }
  function active() { return S.spools.filter(function (s) { return !s.retired; }); }
  function gauge(s) {
    var p = Math.max(0, Math.min(100, 100 * s.remaining / (s.full_g || 1000)));
    return '<div class="gauge" aria-hidden="true"><i style="width:' + p + '%;background:' + esc(s.color || "#888888") + '"></i></div>';
  }
  function options(sel, blank) {
    var list = active(), cur = sel && spool(sel);
    if (cur && cur.retired) list = list.concat([cur]);
    return '<option value="">' + esc(blank) + '</option>' + list.map(function (s) {
      return '<option value="' + s.id + '"' + (s.id === sel ? " selected" : "") + '>' + esc(s.name + " (" + g(s.remaining) + ")" + (s.slot ? ", " + SLOT[s.slot] : "")) + '</option>';
    }).join("");
  }
  function left(s) {
    if (s.remaining < 0) return '<span class="flag num">' + g(s.remaining) + '</span><div class="sub flag">Check weight</div>';
    return '<span class="num' + (s.remaining < S.low_g ? ' flag">' : '">') + g(s.remaining) + '</span>' + (s.remaining < S.low_g ? '<div class="sub flag">Low</div>' : '');
  }
  function amsHtml() {
    return '<section class="ams" aria-label="Loaded spools">' + Object.keys(SLOT).map(function (k) {
      var s = active().find(function (x) { return x.slot === k; });
      return '<div class="slot"><div class="top"><span>' + SLOT[k] + '</span><span class="num">' + (s ? g(s.remaining) : "") + '</span></div>' +
        (s ? gauge(s) : '<div class="gauge"></div>') +
        '<select data-slot="' + k + '" aria-label="Spool in ' + SLOT[k] + '">' + options(s && s.id, "Empty") + '</select></div>';
    }).join("") + '</section>';
  }
  function planHtml() {
    if (!S.plan || !S.plan.length || !active().length) return "";
    var need = {};
    S.plan.forEach(function (l) { if (l.spool) need[l.spool] = (need[l.spool] || 0) + l.grams; });
    return '<h2>Last sliced plate</h2>' + S.plan.map(function (l, i) {
      var s = l.spool && spool(l.spool), after = s ? s.remaining - need[l.spool] : 0;
      return '<div class="line"><span class="num">' + g(l.grams) + '</span>' + dot(l.color) + '<span>' + esc(l.preset || l.type) + '</span>' +
        '<select data-plan="' + i + '" aria-label="Spool for this filament">' + options(l.spool, "Choose a spool") + '</select>' +
        (s ? (after < 0 ? '<span class="flag">Short by ' + g(-after) + '</span>' : '<span class="muted">leaves ' + g(after) + '</span>') : '') + '</div>';
    }).join("");
  }
  function spoolsHtml() {
    var list = active(), old = S.spools.filter(function (s) { return s.retired; });
    if (!S.spools.length) return '<h2>Spools</h2><p class="muted empty">No spools yet. Add one, or import your balances from Filament Inventory.</p>';
    var html = '<h2>Spools</h2>' + list.map(function (s) {
      return '<div class="row">' + dot(s.color) + '<div><div class="name">' + esc(s.name) + '</div><div class="sub muted">' +
        esc([s.preset || "No preset set, so prints can't match it", !s.color && "No colour set, so prints can't match it", s.slot && SLOT[s.slot]].filter(Boolean).join(" · ")) + '</div></div>' +
        gauge(s) + '<div class="right">' + left(s) + '</div><div class="bar"><button class="quiet" data-act="weigh" data-id="' + s.id + '">Set weight</button>' +
        '<button class="quiet" data-act="edit" data-id="' + s.id + '">Edit</button></div></div>';
    }).join("");
    if (old.length) {
      html += '<p><button class="link" data-act="toggle">' + (retired ? "Hide" : "Show") + ' retired spools (' + old.length + ')</button></p>';
      if (retired) html += old.map(function (s) {
        return '<div class="line">' + dot(s.color) + '<span class="grow">' + esc(s.name) + '</span><button class="quiet" data-act="restore" data-id="' + s.id + '">Bring back</button></div>';
      }).join("");
    }
    return html;
  }
  var OUT = {sent: "Sent", printing: "Printing", finished: "Finished", failed: "Print failed", cancelled: "Cancelled while sending", stored: "Saved to the printer, not printed from Orca", manual: "Logged by hand"};
  function jobHtml(j) {
    var pct = Math.round(j.fraction * 100), when = new Date(j.at * 1000).toLocaleString(undefined, {dateStyle: "medium", timeStyle: "short"});
    var status = !j.lines.length ? "Orca gave no weight, so nothing was deducted. Use Log use." : pct === 0 ? "Not deducted" : j.lines.some(function (l) { return !l.spool; }) ? "Choose a spool to finish deducting" : pct < 100 ? pct + "% deducted" : "Deducted";
    var btn = !j.lines.length ? "" : (pct > 0 ? '<button class="quiet" data-act="undo" data-id="' + j.id + '">Undo</button>' : '<button class="quiet" data-act="redo" data-id="' + j.id + '">Deduct</button>') +
      '<button class="quiet" data-act="part" data-id="' + j.id + '">Part used</button>';
    return '<div class="job' + (pct === 0 ? " off" : "") + '"><div class="bar"><div class="grow"><div class="name">' + esc(j.name) + '</div><div class="sub muted">' +
      esc([when, OUT[j.outcome] || j.outcome, status].join(" · ")) + '</div></div>' + btn + '</div>' + j.lines.map(function (l, i) {
      return '<div class="line"><span class="num">' + g(l.grams * (j.fraction || 1)) + '</span>' + dot(l.color) + '<select data-job="' + j.id + '" data-line="' + i + '" aria-label="Spool charged">' +
        options(l.spool, "Choose a spool") + '</select>' + (l.spool ? "" : '<span class="flag">Not deducted yet: ' + esc(l.preset || l.type || "unknown filament") + '</span>') +
        (l.settled ? '<span class="muted">before the last weight you set</span>' : '') + '</div>';
    }).join("") + '</div>';
  }
  function render() {
    if (!S) return;
    var y = window.scrollY;
    $("app").innerHTML = (S.notice ? '<div class="note">' + esc(S.notice) + '</div>' : '') + (active().length ? amsHtml() : '') + planHtml() + spoolsHtml() +
      '<h2>Prints</h2>' + (S.jobs.length ? S.jobs.map(jobHtml).join("") : '<p class="muted empty">Prints appear here when you send them from Orca.</p>') +
      '<h2>Settings</h2><div class="line"><label for="low">Mark a spool as low under</label><input id="low" type="number" min="0" style="width:80px" value="' + S.low_g + '"> g</div>' +
      '<p class="sub muted">Saved on this computer only: ' + esc(S.path) + '</p>';
    window.scrollTo(0, y);
  }
  function close() { sheet = null; $("modal").innerHTML = ""; }
  function open(title, body, ok, submit) {
    sheet = submit;
    $("modal").innerHTML = '<div class="veil"><form class="sheet" role="dialog" aria-modal="true" aria-label="' + esc(title) + '"><h2>' + esc(title) + '</h2>' + body +
      '<div id="sheet-error" class="flag" role="alert"></div><div class="bar"><button type="button" class="quiet" data-act="close">Cancel</button><button type="submit">' + esc(ok) + '</button></div></form></div>';
    var first = $("modal").querySelector("input:not([type=color]):not([type=checkbox]),select,textarea"); if (first) first.focus();
  }
  function colorSet() { delete $("f-color").dataset.unset; if ($("f-nocolor")) $("f-nocolor").remove(); }
  function val(id) { var e = $(id); return e ? e.value : ""; }
  function spoolSheet(s) {
    var isNew = !s; s = s || {name: "", preset: "", color: "", slot: "", full_g: 1000, tare_g: 0};
    var from = isNew && S.project.length ? '<label for="f-from">Copy from the open project</label><select id="f-from"><option value="">Choose a filament</option>' + S.project.map(function (p, i) {
      return '<option value="' + i + '">' + esc(p.slot + ": " + p.preset + " " + p.color) + '</option>'; }).join("") + '</select>' : '';
    open(isNew ? "Add spool" : "Edit spool", from +
      '<label for="f-name">Name</label><input id="f-name" maxlength="80" value="' + esc(s.name) + '" placeholder="SUNLU PETG black #1">' +
      '<label for="f-preset">Filament preset, exactly as in Orca</label><input id="f-preset" list="presets" value="' + esc(s.preset) + '"><datalist id="presets">' + S.presets.map(function (p) { return '<option value="' + esc(p) + '">'; }).join("") + '</datalist>' +
      '<div class="two"><div><label for="f-color">Colour, as in Orca</label><input type="color" id="f-color"' + (s.color ? "" : " data-unset") + ' value="' + esc((s.color || "#808080").toLowerCase()) + '">' + (s.color ? "" : ' <span id="f-nocolor" class="sub muted">Not set yet</span>') + '</div>' +
      '<div><label for="f-slot">Loaded in</label><select id="f-slot"><option value="">Not loaded</option>' + Object.keys(SLOT).map(function (k) { return '<option value="' + k + '"' + (k === s.slot ? " selected" : "") + '>' + SLOT[k] + '</option>'; }).join("") + '</select></div>' +
      '<div><label for="f-full">Filament when full (g)</label><input id="f-full" inputmode="decimal" value="' + s.full_g + '"></div>' +
      (isNew ? '<div><label for="f-left">Filament left now (g)</label><input id="f-left" inputmode="decimal" placeholder="Same as full"></div>' : '') +
      '<div><label for="f-tare">Empty spool weight (g), optional</label><input id="f-tare" inputmode="decimal" value="' + (s.tare_g || "") + '"></div></div>' +
      (isNew ? '' : '<p><button type="button" class="link" data-act="retire" data-id="' + s.id + '">Retire this spool</button> <button type="button" class="link" data-act="delete" data-id="' + s.id + '">Delete</button></p>'),
      isNew ? "Add spool" : "Save", function () {
        send({do: isNew ? "add_spool" : "edit_spool", id: s.id, values: {name: val("f-name"), preset: val("f-preset"), color: "unset" in $("f-color").dataset ? "" : val("f-color"), slot: val("f-slot"), full_g: val("f-full"), tare_g: val("f-tare"), remaining: val("f-left")}});
      });
  }
  function weighSheet(s) {
    open("Set weight: " + s.name, '<p class="muted">Now ' + g(s.remaining) + '. Fill in one of these.</p><label for="w-net">Filament left (g)</label><input id="w-net" inputmode="decimal">' +
      '<label for="w-gross">Or weight on the scale, spool included (g)</label><input id="w-gross" inputmode="decimal">' +
      '<p class="sub muted">' + (s.tare_g ? "The empty spool counts as " + g(s.tare_g) + "." : "To use a scale reading, first set the empty spool weight under Edit.") + '</p>', "Set weight", function () {
        var net = val("w-net").trim(), gross = val("w-gross").trim();
        if (!net && gross) { if (!s.tare_g) return fail("Set the empty spool weight under Edit first."); net = parseFloat(gross.replace(",", ".")) - s.tare_g; if (!(net >= 0)) return fail("That is less than the empty spool."); }
        send({do: "set_remaining", id: s.id, grams: net});
      });
  }
  function logSheet() {
    if (!active().length) return fail("Add a spool first.");
    open("Log use", '<label for="l-spool">Spool</label><select id="l-spool">' + options("", "Choose a spool") + '</select><label for="l-g">Used (g)</label><input id="l-g" inputmode="decimal"><label for="l-note">What for, optional</label><input id="l-note" maxlength="120">', "Deduct", function () {
      send({do: "log", id: val("l-spool"), grams: val("l-g"), note: val("l-note")}); });
  }
  function partSheet(j) {
    open("Part used: " + j.name, '<label for="p-pct">How much of the print was used (%)</label><input id="p-pct" type="number" min="0" max="100" value="' + Math.round(j.fraction * 100) + '">', "Save", function () {
      send({do: "fraction", id: j.id, value: (val("p-pct") === "" ? NaN : +val("p-pct")) / 100}); });
  }
  function importSheet() {
    open("Import from Filament Inventory", '<label for="i-file">Choose its JSON export</label><input id="i-file" type="file" accept=".json,application/json"><label for="i-text">Or paste the contents</label><textarea id="i-text" rows="6"></textarea>', "Continue", function () { send({do: "import_preview", text: val("i-text")}); });
  }
  function previewSheet(rows) {
    open("Import spools", '<p class="muted">Each balance becomes one spool. If a balance covered several spools, set each weight afterwards.</p>' + rows.map(function (r, i) {
      return '<label class="pick"><input type="checkbox" data-pick="' + i + '"' + (r.exists ? "" : " checked") + '>' + dot(r.color) + '<span class="grow" style="color:var(--orca-fg)">' + esc(r.preset) + (r.exists ? ' <span class="muted">(already added)</span>' : r.color ? "" : ' <span class="muted">(no colour saved)</span>') + '</span><span class="num">' + g(r.remaining) + '</span></label>'; }).join(""), "Import", function () {
      var picked = rows.filter(function (r, i) { return $("modal").querySelector('[data-pick="' + i + '"]').checked; });
      if (!picked.length) return fail("Tick at least one spool.");
      send({do: "import", rows: picked}); });
  }
  function fail(text) { var e = $("sheet-error"); if (sheet && e) e.textContent = text; else $("error").innerHTML = text ? '<div class="note warn">' + esc(text) + '</div>' : ""; }
  document.addEventListener("click", function (ev) {
    var b = ev.target.closest("[data-act]"); if (!b || !S) return;
    var id = b.dataset.id, a = b.dataset.act; if (!sheet) fail("");
    if (a === "add") spoolSheet(); else if (a === "edit") spoolSheet(spool(id)); else if (a === "weigh") weighSheet(spool(id));
    else if (a === "log") logSheet(); else if (a === "import") importSheet(); else if (a === "close") close();
    else if (a === "toggle") { retired = !retired; render(); }
    else if (a === "undo") send({do: "fraction", id: id, value: 0}); else if (a === "redo") send({do: "fraction", id: id, value: 1});
    else if (a === "part") partSheet(S.jobs.find(function (j) { return j.id === id; }));
    else if (a === "retire" || a === "restore") send({do: "retire", id: id, value: a === "retire"}); else if (a === "delete") send({do: "delete_spool", id: id});
  });
  document.addEventListener("submit", function (ev) { ev.preventDefault(); if (sheet) { fail(""); sheet(); } });
  document.addEventListener("keydown", function (ev) { if (ev.key === "Escape" && sheet) close(); });
  document.addEventListener("change", function (ev) {
    var t = ev.target, d = t.dataset;
    if (d.slot) send({do: "load_slot", slot: d.slot, id: t.value});
    else if (d.job) send({do: "assign", id: d.job, line: +d.line, spool: t.value});
    else if (d.plan) send({do: "plan", line: +d.plan, spool: t.value});
    else if (t.id === "f-color") colorSet();
    else if (t.id === "low") send({do: "low", grams: t.value});
    else if (t.id === "f-from" && t.value) { var p = S.project[+t.value]; $("f-preset").value = p.preset; if (p.color) { $("f-color").value = p.color.toLowerCase(); colorSet(); } if (!val("f-name")) $("f-name").value = p.preset.split(" @")[0]; }
    else if (t.id === "i-file" && t.files[0]) { var r = new FileReader(); r.onload = function () { $("i-text").value = r.result; send({do: "import_preview", text: r.result}); }; r.onerror = function () { fail("That file could not be read. Paste its contents instead."); }; r.readAsText(t.files[0]); }
  });
  orca.onMessage(function (m) {
    if (m.type === "state") { S = m; if (m.done) { close(); fail(""); } render(); }
    else if (m.type === "preview") previewSheet(m.rows);
    else if (m.type === "error") { if (!S) $("app").innerHTML = ""; fail(m.text); if (S) render(); }
  });
  send({do: "ready"});
})();
</script></body></html>"""


# ---------------------------------------------------------------------------------------------------
# The plugin
# ---------------------------------------------------------------------------------------------------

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
        self._chosen = {}         # spools picked for that plate

    def get_name(self):
        return "Spools"

    def get_ui(self):
        return PAGE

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
            with ledger.lock:
                have = {(norm_preset(s["preset"]), s["color"]) for s in ledger.data["spools"]}
            for row in rows:
                row["exists"] = (norm_preset(row["preset"]), row["color"]) in have
            self.post_message({"type": "preview", "rows": rows})
            return
        if action == "add_spool":
            ledger.add_spool(msg["values"])
        elif action == "edit_spool":
            ledger.edit_spool(item, msg["values"])
        elif action == "set_remaining":
            ledger.set_remaining(item, msg.get("grams"))
        elif action == "retire":
            ledger.retire(item, msg.get("value"))
        elif action == "delete_spool":
            ledger.delete_spool(item)
        elif action == "load_slot":
            ledger.load_slot(msg.get("slot"), item)
        elif action == "fraction":
            ledger.set_fraction(item, msg.get("value"))
        elif action == "assign":
            ledger.assign(item, msg.get("line"), msg.get("spool"))
        elif action == "plan":
            line = self._plan[msg["line"]]
            self._chosen[(line["slot"], ledger.link_key(line))] = msg.get("spool")
        elif action == "log":
            ledger.log_manual(item, msg.get("grams"), msg.get("note"))
        elif action == "import":
            ledger.import_rows(msg.get("rows") or [])
        elif action == "low":
            ledger.set_low(msg.get("grams"))
        elif action != "ready":
            return
        self._push(done=True, project=True)

    def _push(self, done=False, project=False):
        ledger = self.ledger
        state = {"type": "state", "done": done, **ledger.view()}
        with ledger.lock:
            state["plan"] = ledger.matched(self._plan, self._chosen)
        if project:      # the preset API is only safe on the UI thread, where page messages arrive
            self._project = self._read_project()
        state["project"], state["presets"] = getattr(self, "_project", ([], []))
        self.post_message(state)

    @staticmethod
    def _read_project():
        try:
            bundle = orca.host.preset_bundle()
            names = list(bundle.current_filament_preset_names())
            colors = split_config_strings(str(bundle.full_config_value("filament_colour") or ""))
            project = [{"slot": i + 1, "preset": name, "color": norm_color(colors[i]) if i < len(colors) else ""}
                       for i, name in enumerate(names)]
            return project, sorted(set(names) | {n for n in bundle.filaments.preset_names() if n})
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
        self._sliced = usage_from_gcode(ctx.msg)

    def _on_sliced(self, ctx):
        usage, self._sliced = self._sliced, None
        if ctx.code != orca.LifecycleEvtCode.Ok or not usage:
            return
        self._plan, self._chosen = usage, {}
        for spool, needed, left in self.ledger.shortages(usage):
            self._notify("WarningNotificationLevel",
                         f"{spool['name']} is too low for this print: it needs {show(needed)} and "
                         f"{show(max(left, 0))} is left.")
        self._push()

    @staticmethod
    def _key(ctx):
        return ctx.source, ctx.device_id, ctx.job_id, ctx.name

    def _on_started(self, ctx):
        usage = []
        found = find_job_file(self._folders, self._used, time.time())
        if found:
            self._used.add(found)
            try:
                usage = usage_from_3mf(found[0])
            except (OSError, ValueError, KeyError, ET.ParseError, zipfile.BadZipFile) as error:
                print(f"Spool Ledger: could not read the job file: {error}")
        self._sending[self._key(ctx)] = usage

    def _on_finished(self, ctx, printing):
        usage = self._sending.pop(self._key(ctx), [])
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
                             device=device_tag(ctx.device_id), chosen=self._chosen)
        if deduct:
            self._report(job)
        self._push()

    def _report(self, job):
        ledger = self.ledger
        if not job["lines"]:
            self._notify("WarningNotificationLevel",
                         f"Spool Ledger could not read the weight of \"{job['name']}\". Use Log use in the Spools tab.")
            return
        with ledger.lock:
            if not ledger.data["spools"]:
                return
            parts, open_lines, below = [], 0, []
            for line in job["lines"]:
                if not line["spool"]:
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
        if open_lines:
            self._notify("WarningNotificationLevel",
                         f"{open_lines} filament(s) in \"{job['name']}\" match no single spool. "
                         "Choose the spool in the Spools tab.")
        if below:
            self._notify("WarningNotificationLevel",
                         f"{', '.join(below)}: the ledger says it has run out. Set its weight in the Spools tab.")

    def _undo(self, job_id):
        self.ledger.set_fraction(job_id, 0)
        self._push()
        return True

    def _on_printer_state(self, ctx):
        job = self.ledger.printer_state(device_tag(ctx.name), ctx.msg)
        if job:
            self._notify("WarningNotificationLevel",
                         f"\"{job['name']}\" failed or was stopped. Its filament is still deducted. "
                         "For a part-finished print, use Part used in the Spools tab.",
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
        # The only access asked for: reading the job files Orca writes to its own temp folder.
        orca.request_permissions(fs_read=[os.path.join(root, "*") for root in temp_roots()])
        orca.register_capability(SpoolLedger)
