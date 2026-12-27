import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(__file__))
from fake_orca import Host, LifecycleEvtCode  # noqa: E402

SUNLU, GENERIC = "SUNLU PETG @BBL X1C", "Generic PETG"
BLACK, RED = "#161616", "#F72323"


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name)
        old = os.environ.get("TMPDIR")
        os.environ["TMPDIR"] = str(self.root)
        self.addCleanup(lambda: os.environ.__setitem__("TMPDIR", old) if old else os.environ.pop("TMPDIR"))
        self.storage = self.root / "orca_plugins/plugin_data/spool_ledger_any"
        self.storage.mkdir(parents=True)
        self.meta = self.root / f"orcaslicer_{os.getuid()}/orcaslicer_model/Sun_Dec_27/16_00_00#1#2/Metadata"
        self.meta.mkdir(parents=True)
        self.host = Host(self.storage)
        self.addCleanup(lambda: self.assertEqual(self.host.denied, []))

    # Files as OrcaSlicer 2.5.5 writes them (bbs_3mf.cpp, GCode.cpp)
    def job_file(self, *plates, name=".1.0.3mf"):
        xml = '<?xml version="1.0" encoding="UTF-8"?>\n<config>\n'
        for index, plate in enumerate(plates, 1):
            xml += f'  <plate>\n    <metadata key="index" value="{index}"/>\n'
            for slot, color, grams in plate:
                xml += (f'    <filament id="{slot}" tray_info_idx="GFG99" type="PETG" color="{color}" '
                        f'used_m="4.60" used_g="{grams:.2f}" group_id="0"/>\n')
            xml += "  </plate>\n"
        with zipfile.ZipFile(self.meta / name, "w") as archive:
            archive.writestr("Metadata/slice_info.config", xml + "</config>\n")
            archive.writestr("Metadata/project_settings.config", json.dumps(
                {"filament_settings_id": [SUNLU, GENERIC, SUNLU], "filament_colour": [BLACK, RED, RED]}))
        return self.meta / name

    def send(self, *plates, kind="Print", finish=LifecycleEvtCode.Ok, write=True, **ctx):
        if write:
            self.job_file(*plates)
        ctx = {"name": "Bracket", "device_id": "01P00A000000000", "source": "print_job", **ctx}
        self.host.event(kind + "JobStarted", **ctx)
        self.host.event(kind + "JobFinished", code=finish, **ctx)

    def slice(self, grams="13.75, 0.00"):
        path = self.meta / ".1.0.gcode"
        path.write_text("; HEADER_BLOCK_START\n; HEADER_BLOCK_END\n; CONFIG_BLOCK_START\n"
                        f"; filament_colour = {BLACK};{RED}\n"
                        f'; filament_settings_id = "{SUNLU}";"{GENERIC}"\n; filament_type = PETG;PETG\n'
                        "; CONFIG_BLOCK_END\n" + "G1 X1 Y1 E1\n" * 200000 +
                        f"; filament used [mm] = 4600.00, 0.00\n; filament used [g] = {grams}\n")
        self.host.event("GCodeExportFinished", msg=str(path))
        self.host.event("SlicingJobComplete")

    def add(self, name, color=BLACK, preset=SUNLU, left=1000, slot=""):
        state = self.host.page(do="add_spool", values={"name": name, "color": color, "preset": preset,
                                                       "remaining": left, "slot": slot, "full_g": 1000})
        self.assertEqual(state["type"], "state", state)
        return state["spools"][-1]["id"]

    def state(self):
        return self.host.page(do="ready")

    def left(self, spool):
        return next(s["remaining"] for s in self.state()["spools"] if s["id"] == spool)

    def texts(self):
        return " | ".join(text for _level, text, _click in self.host.notes)


class Printing(Case):
    def test_single_print_deducts_and_undoes(self):
        black = self.add("Black")
        self.send([(1, BLACK, 13.75)])
        self.assertEqual(self.left(black), 986.25)
        undo = self.host.notes[-1][2]
        self.assertTrue(undo())
        self.assertEqual(self.left(black), 1000)
        job = self.state()["jobs"][0]
        self.host.page(do="fraction", id=job["id"], value=0.4)
        self.assertEqual(self.left(black), 994.5)

    def test_two_colours_of_one_preset_are_separate(self):
        black, red = self.add("Black"), self.add("Red", RED)
        self.send([(1, BLACK, 20), (3, RED, 5.5)])
        self.assertEqual((self.left(black), self.left(red)), (980, 994.5))

    def test_print_all_plates_adds_every_plate(self):
        black = self.add("Black")
        self.send([(1, BLACK, 10)], [(1, BLACK, 15)])
        self.assertEqual(self.left(black), 975)

    def test_colour_with_alpha_matches(self):
        black = self.add("Black")
        self.send([(1, BLACK + "FF", 10)])
        self.assertEqual(self.left(black), 990)

    def test_twin_spools_loaded_one_wins_otherwise_ask(self):
        one, two = self.add("Black 1"), self.add("Black 2")
        self.send([(1, BLACK, 10)])
        self.assertIsNone(self.state()["jobs"][0]["lines"][0]["spool"])
        self.assertIn("match no single spool", self.texts())
        self.host.page(do="load_slot", slot="A2", id=two)
        self.send([(1, BLACK, 10)])
        self.assertEqual((self.left(one), self.left(two)), (1000, 990))

    def test_wrong_colour_is_never_guessed_but_is_remembered(self):
        red = self.add("Red", RED)
        self.send([(1, "#FF0000", 10)])
        self.assertEqual(self.left(red), 1000)
        self.host.page(do="assign", id=self.state()["jobs"][0]["id"], line=0, spool=red)
        self.assertEqual(self.left(red), 990)
        self.send([(1, "#FF0000", 10)])
        self.assertEqual(self.left(red), 980)

    def test_failed_and_cancelled_sends(self):
        black = self.add("Black")
        self.send([(1, BLACK, 10)], finish=LifecycleEvtCode.Error)
        self.assertEqual(self.state()["jobs"], [])
        self.send([(1, BLACK, 10)], finish=LifecycleEvtCode.Warn)
        self.assertEqual(self.left(black), 1000)
        self.assertEqual(self.state()["jobs"][0]["outcome"], "cancelled")

    def test_saving_to_the_printer_is_listed_but_not_deducted(self):
        black = self.add("Black")
        self.send([(1, BLACK, 10)], kind="Send", source="send_job")
        self.assertEqual(self.left(black), 1000)
        self.host.page(do="fraction", id=self.state()["jobs"][0]["id"], value=1)
        self.assertEqual(self.left(black), 990)

    def test_reprint_from_printer_does_not_reuse_the_last_file(self):
        black = self.add("Black")
        self.send([(1, BLACK, 10)])
        self.send(write=False)
        self.assertEqual(self.left(black), 990)
        self.assertIn("could not read the weight", self.texts())

    def test_old_and_config_files_are_ignored(self):
        black = self.add("Black")
        old = self.job_file([(1, BLACK, 500)], name=".1.1.3mf")
        os.utime(old, (time.time() - 3600,) * 2)
        self.job_file([(1, BLACK, 500)], name=".1.2_config.3mf")
        self.send(write=False)
        self.assertEqual(self.left(black), 1000)

    def test_interleaved_jobs_keep_their_own_weights(self):
        black = self.add("Black")
        first, second = dict(device_id="a", job_id="1"), dict(device_id="b", job_id="2")
        self.job_file([(1, BLACK, 10)])
        self.host.event("PrintJobStarted", **first)
        self.job_file([(1, BLACK, 30)], name=".1.5.3mf")
        self.host.event("PrintJobStarted", **second)
        self.host.event("PrintJobFinished", code=LifecycleEvtCode.Error, **first)
        self.host.event("PrintJobFinished", **second)
        self.assertEqual(self.left(black), 970)

    def test_printer_failure_offers_undo(self):
        black = self.add("Black")
        device = "01P00A000000000"
        self.send([(1, BLACK, 10)])
        self.host.event("PrintStateChanged", name=device, msg="FAILED")   # left over from the last print
        self.assertNotIn("failed or was stopped", self.texts())
        for status in ("PREPARE", "RUNNING", "FAILED"):
            self.host.event("PrintStateChanged", name=device, msg=status)
        self.assertIn("failed or was stopped", self.texts())
        self.assertEqual(self.left(black), 990)
        self.host.notes[-1][2]()
        self.assertEqual(self.left(black), 1000)
        self.assertNotIn(device, (self.storage / "spool_ledger.json").read_text())

    def test_only_orcas_job_folders_are_requested(self):
        wanted = self.host.permissions
        self.assertEqual(list(wanted), ["fs_read"])
        self.assertTrue(all(p.endswith("/*") and f"orcaslicer_{os.getuid()}/" in p for p in wanted["fs_read"]))


    def test_gcode_outside_orcas_folders_is_not_touched(self):
        self.add("Black", left=1)
        self.host.event("GCodeExportFinished", msg=str(self.root / "elsewhere.gcode"))
        self.host.event("SlicingJobComplete")
        self.assertEqual(self.host.notes, [])


class Slicing(Case):
    def test_warns_when_short(self):
        self.add("Black", left=10)
        self.slice()
        self.assertIn("needs 13.75 g and 10 g is left", self.texts())

    def test_quiet_when_enough(self):
        black = self.add("Black", left=13.75)
        self.slice()
        self.assertEqual(self.host.notes, [])
        plan = self.state()["plan"]
        self.assertEqual([(p["grams"], p["spool"], p["preset"]) for p in plan], [(13.75, black, SUNLU)])

    def test_choice_for_the_sliced_plate_is_used_when_sent(self):
        one, two = self.add("Black 1", slot="A1"), self.add("Black 2", slot="A2")
        self.slice()
        self.host.page(do="plan", line=0, spool=two)
        self.send([(1, BLACK, 13.75)])
        self.assertEqual((self.left(one), self.left(two)), (1000, 986.25))


class Spools(Case):
    def test_new_weight_settles_earlier_prints(self):
        black = self.add("Black")
        self.send([(1, BLACK, 100)])
        self.host.page(do="set_remaining", id=black, grams="870,5")
        self.assertEqual(self.left(black), 870.5)
        job = self.state()["jobs"][0]
        self.assertTrue(job["lines"][0]["settled"])
        self.host.page(do="fraction", id=job["id"], value=0)
        self.assertEqual(self.left(black), 870.5)

    def test_slot_holds_one_spool(self):
        self.add("One", slot="A1")
        self.add("Two", RED, slot="A1")
        self.assertEqual([s["slot"] for s in self.state()["spools"]], ["", "A1"])

    def test_retired_spool_is_not_matched_and_used_spool_is_not_deleted(self):
        old, new = self.add("Old"), self.add("New")
        self.host.page(do="retire", id=old, value=True)
        self.send([(1, BLACK, 10)])
        self.assertEqual(self.left(new), 990)
        self.assertEqual(self.host.page(do="delete_spool", id=new)["type"], "error")

    def test_bad_input(self):
        for values in ({"name": ""}, {"name": "x", "remaining": "abc"}, {"name": "x", "remaining": "nan"},
                       {"name": "x", "slot": "B9"}):
            self.assertEqual(self.host.page(do="add_spool", values=values)["type"], "error", values)
        black = self.add("Black")
        self.send([(1, BLACK, 10)])
        job = self.state()["jobs"][0]["id"]
        self.assertEqual(self.host.page(do="fraction", id=job, value=None)["type"], "error")
        self.assertEqual(self.left(black), 990)

    def test_manual_log(self):
        black = self.add("Black")
        self.host.page(do="log", id=black, grams="12.5", note="Purge")
        self.assertEqual(self.left(black), 987.5)

    def test_import(self):
        text = json.dumps({"schema_version": 1, "materials": {
            SUNLU: {"remaining_g": "957.00"}, "My refill": {"remaining_g": "1000.00"}},
            "pending": {}, "unresolved": {}, "colors": {SUNLU: {"color": BLACK, "source": "orca"}}})
        preview = self.host.page(do="import_preview", text=text)
        self.assertEqual([(r["name"], r["color"], r["remaining"], r["exists"]) for r in preview["rows"]],
                         [("SUNLU PETG", BLACK, 957, False), ("My refill", "", 1000, False)])
        state = self.host.page(do="import", rows=preview["rows"])
        self.assertEqual([s["remaining"] for s in state["spools"]], [957, 1000])
        self.assertTrue(self.host.page(do="import_preview", text=text)["rows"][0]["exists"])
        for bad in ("nope", "[]", '{"materials": {}}', '{"materials": {"a": {"remaining_g": "?"}}}'):
            self.assertEqual(self.host.page(do="import_preview", text=bad)["type"], "error")


class Page(Case):
    @unittest.skipUnless(shutil.which("node"), "needs Node.js")
    def test_script_parses(self):
        script = self.host.plugin.get_ui().split("<script>")[1].split("</script>")[0]
        path = self.root / "page.js"
        path.write_text(script)
        result = subprocess.run(["node", "--check", path], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


class Storage(Case):
    def test_survives_restart_and_damage(self):
        black = self.add("Black")
        self.send([(1, BLACK, 10)])
        self.host = Host(self.storage)
        self.assertEqual(self.left(black), 990)
        (self.storage / "spool_ledger.json").write_text("{")
        self.host = Host(self.storage)
        self.assertEqual(self.left(black), 1000)       # the save before the last one
        self.assertIn("damaged", self.state()["notice"])
        self.assertEqual(len(list(self.storage.glob("*.damaged-*"))), 1)

    def test_newer_file_is_left_alone(self):
        path = self.storage / "spool_ledger.json"
        path.write_text('{"schema": 99, "spools": [], "jobs": []}')
        self.assertIn("newer Spool Ledger", self.state()["text"])
        self.assertIn("99", path.read_text())

    def test_moving_to_the_plugin_hub_keeps_spools(self):
        black = self.add("Black")
        hub = self.storage.parent / "_subscribed/user/uuid"
        hub.mkdir(parents=True)
        self.host = Host(hub)
        self.assertEqual(self.left(black), 1000)
        self.assertIn("other installed copy", self.state()["notice"])


if __name__ == "__main__":
    unittest.main()
