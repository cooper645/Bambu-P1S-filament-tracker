import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
from fake_orca import PLUGIN, Host, LifecycleEvtCode  # noqa: E402

DATA = pathlib.Path(__file__).parent / "data/two_colours_p1s.3mf"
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
        self.storage = self.root / "OrcaSlicer/orca_plugins/plugin_data/spool_ledger_any"
        self.storage.mkdir(parents=True)
        self.log = self.root / f"OrcaSlicer/log/debug_Sun_Dec_27_16_00_00_{os.getpid()}.log.0"
        self.log.parent.mkdir()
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

    def add(self, name, color=BLACK, preset=SUNLU, left=1000, **more):
        state = self.host.page(do="add_spool", spools=[
            {"name": name, "color": color, "preset": preset, "remaining": left, "full_g": 1000, **more}])
        self.assertEqual(state["type"], "state", state)
        return state["spools"][-1]["id"]

    # Orca's log, as Plater.cpp writes it each time the printer reports
    def report_ams(self, *trays, noise=0):
        stamp = "[info]\t2026-12-27 16:00:00.000000[Thread 0x1]:"
        with self.log.open("a") as log:
            for slot, kind, color in trays:
                log.write(f"{stamp}build_filament_ams_list: name {slot} setting_id OFG99 type {kind} color {color}\n")
                log.write(f"{stamp}another thread got a word in\n")
            log.write(f"{stamp}load_ams_list: {len(trays)} items\n" + f"{stamp}filler\n" * noise)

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

    def test_filaments_from_one_spool_are_one_line(self):
        """Items copied from another plate bring their own project filaments, though the same spools print them."""
        black, red = self.add("Black"), self.add("Red", RED, GENERIC)
        self.send([(1, BLACK, 106.24), (2, RED, 1.22), (3, BLACK, 1.34), (4, RED, 1.1)])
        job = self.state()["jobs"][0]
        self.assertEqual([(l["spool"], l["grams"], l["used"], [p["slot"] for p in l["parts"]]) for l in job["lines"]],
                         [(black, 107.58, 107.58, [1, 3]), (red, 2.32, 2.32, [2, 4])])
        self.assertEqual(self.texts().count("from Black"), 1)
        self.assertIn("107.58 g from Black", self.texts())
        self.assertEqual([l["grams"] for l in self.host.plugin.ledger.data["jobs"][0]["lines"]], [106.24, 1.22, 1.34, 1.1])
        self.host.page(do="fraction", id=job["id"], value=0.5)
        self.assertEqual((self.left(black), self.left(red)), (946.21, 998.84))
        self.host.page(do="fraction", id=job["id"], value=0)
        self.assertEqual((self.left(black), self.left(red)), (1000, 1000))

    def test_a_combined_line_moves_whole_or_in_part(self):
        black, other = self.add("Black"), self.add("Other", "#00FF00", GENERIC)
        self.send([(1, BLACK, 20), (3, BLACK, 5)])
        job = self.state()["jobs"][0]["id"]
        self.host.page(do="assign", id=job, line=[0, 1], spool=other)
        self.assertEqual((self.left(black), self.left(other)), (1000, 975))
        self.host.page(do="assign", id=job, line=1, spool=black)
        self.assertEqual((self.left(black), self.left(other)), (995, 980))
        self.assertEqual([[p["line"] for p in l["parts"]] for l in self.state()["jobs"][0]["lines"]], [[0], [1]])
        self.host.page(do="assign", id=job, line=1, spool=other)
        self.assertEqual(len(self.state()["jobs"][0]["lines"]), 1)
        self.assertEqual(self.host.page(do="assign", id=job, line=[0, 9], spool=black)["type"], "error")
        self.assertEqual(self.left(other), 975)

    def test_a_combined_line_names_a_part_sliced_in_another_colour(self):
        black = self.add("Black")
        self.send([(1, BLACK, 20), (2, "#8F9389", 1.34), (3, "#202020", 2)])
        self.host.page(do="assign", id=self.state()["jobs"][0]["id"], line=1, spool=black)
        line, = self.state()["jobs"][0]["lines"]
        self.assertEqual([p["other"] for p in line["parts"]], ["", "Grey", ""])

    def test_a_combined_line_without_a_spool(self):
        yellow = self.add("Yellow", "#FFFF00")
        self.send([(1, BLACK, 20), (3, BLACK, 5)])
        self.assertEqual(self.texts().count("Did the 25 g of"), 1)
        self.host.notes[-1][2]()
        self.assertEqual(self.left(yellow), 975)
        self.send([(1, RED, 20), (3, RED, 5)])
        job = self.state()["jobs"][0]["id"]
        self.host.page(do="fraction", id=job, value=0)      # an undone print no longer waits for a spool
        self.host.page(do="track_line", id=job, line=[0, 1], remaining=500)
        self.assertEqual([len(l["parts"]) for l in self.state()["jobs"][0]["lines"]], [2])
        self.host.page(do="fraction", id=job, value=1)
        self.assertEqual(self.state()["spools"][-1]["remaining"], 475)

    def test_parts_before_and_after_a_new_weight_stay_apart(self):
        black, other = self.add("Black"), self.add("Other", "#00FF00", GENERIC)
        self.send([(1, BLACK, 20), (2, "#00FF00", 5)])
        self.host.page(do="edit_spool", id=black, values={"name": "Black", "preset": SUNLU, "color": BLACK, "remaining": 900})
        job = self.state()["jobs"][0]
        self.host.page(do="assign", id=job["id"], line=1, spool=black)
        lines = self.state()["jobs"][0]["lines"]
        self.assertEqual([(l["spool"], l["grams"], l["settled"]) for l in lines], [(black, 20, True), (black, 5, False)])
        self.assertEqual((self.left(black), self.left(other)), (895, 1000))

    def test_a_swap_for_one_print_is_not_remembered(self):
        """The project was grey, but another AMS slot was picked while sending it."""
        grey, silver = "#8E9089", self.add("Silver", "#A8A9AD", GENERIC)
        self.add("Black")
        self.send([(1, grey, 20)])
        self.send([(1, grey, 5)])
        newest, oldest = [job["id"] for job in self.state()["jobs"]]
        self.host.page(do="assign", id=oldest, line=0, spool=silver, once=True)
        self.assertEqual(self.left(silver), 980)
        waiting, = self.state()["waiting"]                      # the other print is a question of its own
        self.assertEqual((waiting["job"], waiting["prints"]), (newest, 1))
        self.assertFalse(self.state()["jobs"][1]["lines"][0]["parts"][0]["kept"])
        self.host.page(do="assign", id=newest, line=0, spool=silver)
        self.assertTrue(self.state()["jobs"][0]["lines"][0]["parts"][0]["kept"])
        self.send([(1, grey, 1)])
        self.assertEqual((self.left(silver), self.state()["waiting"]), (974, []))
        self.host.page(do="assign", id=newest, line=0, spool=silver, once=True)      # taken back afterwards
        self.assertEqual(self.left(silver), 974)
        self.send([(1, grey, 1)])
        self.assertEqual((self.left(silver), len(self.state()["waiting"])), (974, 1))

    def test_a_swap_for_one_print_keeps_an_earlier_answer(self):
        silver, black = self.add("Silver", "#A8A9AD", GENERIC), self.add("Black")
        self.send([(1, "#8E9089", 20)])
        self.host.page(do="assign", id=self.state()["jobs"][0]["id"], line=0, spool=silver)
        self.send([(1, "#8E9089", 5)])
        self.host.page(do="assign", id=self.state()["jobs"][0]["id"], line=0, spool=black, once=True)
        self.send([(1, "#8E9089", 1)])
        self.assertEqual((self.left(silver), self.left(black)), (979, 995))

    def test_print_all_plates_adds_every_plate(self):
        black = self.add("Black")
        self.send([(1, BLACK, 10)], [(1, BLACK, 15)])
        self.assertEqual(self.left(black), 975)

    def test_colour_with_alpha_matches(self):
        black = self.add("Black")
        self.send([(1, BLACK + "FF", 10)])
        self.assertEqual(self.left(black), 990)

    def test_identical_spools_are_used_one_after_the_other(self):
        one, two = self.add("Black 1", left=25), self.add("Black 2")
        for _ in range(4):       # stays on the first until it is empty, then moves on without asking
            self.send([(1, BLACK, 10)])
        self.assertEqual((self.left(one), self.left(two)), (-5, 990))

    def test_the_user_can_switch_between_identical_spools(self):
        one, two = self.add("Black 1"), self.add("Black 2")
        self.send([(1, BLACK, 10)])
        state = self.host.page(do="use", id=two)
        self.assertEqual([(s["twin"], s["current"]) for s in state["spools"]], [(True, False), (True, True)])
        self.send([(1, BLACK, 10)])
        self.assertEqual((self.left(one), self.left(two)), (990, 990))
        self.host.page(do="assign", id=self.state()["jobs"][0]["id"], line=0, spool=one)
        self.send([(1, BLACK, 10)])
        self.assertEqual((self.left(one), self.left(two)), (970, 1000))

    def test_slightly_different_shade_matches_unless_it_could_be_two(self):
        dark = self.add("Black", "#101010")
        self.send([(1, BLACK, 10)])
        self.assertEqual(self.left(dark), 990)
        self.add("Charcoal", "#222222")
        self.send([(1, "#191919", 10)])
        self.assertEqual(self.left(dark), 990)
        self.assertEqual(self.state()["waiting"][0]["grams"], 10)

    def test_spool_without_a_colour_takes_it_from_the_first_print(self):
        refill = self.add("Refill", "")
        self.send([(1, BLACK, 10)])
        self.assertEqual(self.left(refill), 990)
        self.assertEqual(self.state()["spools"][0]["color"], BLACK)
        self.send([(3, RED, 10)])
        self.assertEqual(self.left(refill), 990)

    def test_tracking_a_spool_after_printing_with_it(self):
        self.send([(1, BLACK, 10)])
        self.send([(1, BLACK, 15), (3, RED, 5)])
        state = self.state()
        self.assertFalse(state["status"]["ok"])
        self.assertEqual([(w["grams"], w["prints"]) for w in state["waiting"]], [(25, 2), (5, 1)])
        first = state["waiting"][0]
        state = self.host.page(do="track_line", id=first["job"], line=first["line"], remaining="1000")
        self.assertEqual([(s["name"], s["remaining"]) for s in state["spools"]], [("SUNLU PETG", 975)])
        state = self.host.page(do="ignore", id=state["waiting"][0]["job"], line=state["waiting"][0]["line"])
        self.assertEqual((state["waiting"], state["status"]["ok"]), ([], True))

    def test_adding_a_spool_does_not_charge_it_for_earlier_prints(self):
        self.send([(1, BLACK, 10)])
        black = self.add("Black", left=600)
        self.assertEqual(self.left(black), 600)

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
        self.assertIn("gave no weight", self.texts())
        self.assertEqual(self.state()["status"]["title"], "The last job was not tracked")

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


class Stopped(Case):
    """Two boxes sliced for a P1S by the real OrcaSlicer 2.5.3: black is 150 layers high, red 40.

    Orca's own totals for it are 14.60 g of black and 8.25 g of red.
    """
    DEVICE = "01P00A000000000"

    def setUp(self):
        super().setUp()
        self.black, self.red = self.add("Black"), self.add("Red", RED)
        shutil.copy(pathlib.Path(__file__).parent / "data/two_colours_p1s.3mf", self.meta / ".1.0.3mf")
        os.utime(self.meta / ".1.0.3mf")
        self.send(write=False)

    def report(self, device=DEVICE, **values):
        """A message from the printer as Orca logs it, followed by the event it leads to."""
        body = json.dumps({"print": {"command": "push_status", "msg": 1, **values}}, separators=(",", ":"))
        with self.log.open("a") as log:
            log.write(f"[info]\t2026-12-27 16:00:00.000000[Thread 0x1]:parse_json: dev_id={device}, origin playload={body}\n")
        if "gcode_state" in values and device == self.DEVICE:
            self.host.event("PrintStateChanged", name=device, msg=values["gcode_state"])

    def lefts(self):
        return self.left(self.black), self.left(self.red)

    def used_at(self, kind, index):
        shares = json.loads(self.host.plugin.ledger.data["jobs"][-1]["profile"])[kind]
        return tuple(round(1000 - grams * (shares[slot][index] + shares[slot][index + 1]) / 2, 2)
                     for slot, grams in (("1", 14.6), ("2", 8.25)))

    def test_lengths_agree_with_orca(self):
        self.assertEqual(self.lefts(), (985.4, 991.75))
        profile = self.host.module.profile_from_3mf(self.meta / ".1.0.3mf")
        self.assertEqual({len(v) for v in profile["layers"].values()}, {151})
        self.assertEqual({len(v) for v in profile["percent"].values()}, {102})
        self.assertEqual(profile["layers"]["2"][40], 1)            # red is done after its 40 layers
        self.assertLess(profile["layers"]["1"][40], 0.6)
        for shares in [*profile["layers"].values(), *profile["percent"].values()]:
            self.assertEqual(shares, sorted(shares))

    def test_printers_that_flush_on_their_own_agree_too(self):
        """Newer models (P2S, H2 series, X2D, A2L) list their flushing as ;VG1 comments. Sliced for a P2S."""
        profile = self.host.module.profile_from_3mf(DATA.with_name("two_colours_p2s.3mf"))
        self.assertEqual({len(v) for v in profile["layers"].values()}, {151})

    def test_each_colour_is_charged_up_to_the_layer(self):
        self.report(gcode_state="FINISH", layer_num=150, mc_percent=100)     # still the print before
        self.report(gcode_state="PREPARE", layer_num=150)
        self.report(gcode_state="RUNNING", mc_percent=0)
        for layer in range(1, 61):
            self.report(layer_num=layer)
            self.report(device="01P00B", layer_num=120)
        self.report(gcode_state="FAILED", layer_num=0, mc_percent=0)
        self.assertEqual(self.lefts(), self.used_at("layers", 59))
        self.assertEqual(self.left(self.red), 991.75)
        self.assertGreater(self.left(self.black), 990)
        self.assertIn("stopped at layer 60 of 150", self.texts())
        self.assertIn("8.25 g of Red", self.texts())
        job = self.state()["jobs"][0]
        self.assertEqual((job["stop"], job["layers"]), ({"at": 60, "of": 150}, 150))
        self.host.notes[-1][2]()
        self.assertEqual(self.lefts(), (1000, 1000))
        self.host.page(do="fraction", id=job["id"], value=1)
        self.assertEqual(self.lefts(), (985.4, 991.75))

    def test_a_combined_line_still_charges_each_filament_by_layer(self):
        self.host.page(do="assign", id=self.state()["jobs"][0]["id"], line=1, spool=self.black)
        self.report(gcode_state="RUNNING", layer_num=60)
        self.report(gcode_state="FAILED")
        black, red = self.used_at("layers", 59)
        self.assertAlmostEqual(self.left(self.black), black + red - 1000, delta=0.011)
        line, = self.state()["jobs"][0]["lines"]
        self.assertAlmostEqual(line["used"], 1000 - self.left(self.black), delta=0.011)
        self.assertEqual(self.texts().split("Deducted only")[1].count(" of Black"), 1)

    def test_progress_is_used_without_a_layer(self):
        self.report(gcode_state="RUNNING", mc_percent="0")
        self.report(mc_percent="30")
        self.report(gcode_state="FAILED")
        self.assertEqual(self.lefts(), self.used_at("percent", 30))

    def test_orca_was_closed_when_it_stopped(self):
        self.host.plugin.ledger.data["jobs"][-1]["outcome"] = "printing"
        self.report(gcode_state="FAILED", layer_num=20, mc_percent=25)
        self.assertEqual(self.lefts(), self.used_at("layers", 19))

    def test_unknown_layer_is_asked_for_not_guessed(self):
        self.report(gcode_state="PREPARE", layer_num=150, mc_percent=100)
        self.report(gcode_state="RUNNING")
        self.report(gcode_state="FAILED", layer_num=150)
        self.assertEqual(self.lefts(), (985.4, 991.75))
        self.assertIn("Enter the layer in the Spools tab", self.texts())
        job = self.state()["jobs"][0]["id"]
        for layer in ("0", "151", "x"):
            self.assertEqual(self.host.page(do="stop", id=job, layer=layer, percent="")["type"], "error")
        self.host.page(do="stop", id=job, layer="20", percent="")
        self.assertEqual(self.lefts(), self.used_at("layers", 19))
        self.host.page(do="stop", id=job, layer="", percent="30%")
        self.assertEqual(self.lefts(), self.used_at("percent", 30))

    def test_a_colour_that_was_not_reached_is_not_asked_about(self):
        self.host.plugin.ledger.data["jobs"][-1]["lines"][1].update(spool=None, share=0)
        self.assertEqual(self.state()["waiting"], [])

    def test_without_readable_gcode_every_colour_gets_the_same_share(self):
        self.send([(1, BLACK, 10), (3, RED, 20)])
        self.report(gcode_state="RUNNING", layer_num=5)
        self.report(gcode_state="FAILED")
        before = self.lefts()
        self.host.page(do="stop", id=self.state()["jobs"][0]["id"], layer="", percent="50")
        self.assertEqual(self.lefts(), (before[0] + 5, before[1] + 10))

    def test_only_the_newest_prints_keep_their_profile(self):
        for _ in range(12):
            self.send([(1, BLACK, 1)])
        self.assertNotIn("profile", self.host.plugin.ledger.data["jobs"][0])


class Slicing(Case):
    def test_slicing_alone_shows_that_tracking_works(self):
        self.assertEqual(self.state()["status"]["title"], "Not tracking yet")
        self.add("Black")
        self.slice()
        status = self.state()["status"]
        self.assertTrue(status["ok"])
        self.assertIn("Last slice needs 14 g", status["text"])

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

class Ams(Case):
    LOADED = [("Ext", "", "00000000"), ("A1", "PETG", "161616FF"), ("A2", "PLA", "FFFFFFFF"), ("A3", "", ""),
              ("A4", "PETG", "F72323FF")]

    def track_all(self):
        return self.host.page(do="add_spool", spools=[
            {"name": t["name"], "type": t["type"], "color": t["color"], "remaining": "1000"}
            for t in self.state()["ams"] if t["type"] and not t["spool"]])

    def test_loaded_filaments_are_offered_and_then_tracked(self):
        self.report_ams(*self.LOADED)
        state = self.state()
        self.assertEqual([(t["slot"], t["name"]) for t in state["ams"] if t["type"]],
                         [("A1", "Black PETG"), ("A2", "White PLA"), ("A4", "Red PETG")])
        self.assertEqual((state["status"]["ok"], state["untracked"]), (False, []))
        state = self.track_all()
        self.assertEqual([bool(t["spool"]) for t in state["ams"]], [False, True, True, False, True])
        self.assertTrue(state["status"]["ok"])
        self.send([(1, BLACK, 10), (3, "#F02020", 5)])      # the project's red is a little off
        spools = self.state()["spools"]
        self.assertEqual([s["remaining"] for s in spools], [990, 1000, 995])
        self.assertEqual([s["preset"] for s in spools], [SUNLU, "", SUNLU])
        self.assertEqual([bool(t["spool"]) for t in self.state()["ams"]], [False, True, True, False, True])

    def test_a_doubtful_colour_is_confirmed_once(self):
        lime, trays = "#D4FF00", [("A1", "PETG", "161616FF"), ("A2", "PETG", "4E9A06FF"), ("A3", "PETG", "FFF72BFF"),
                                  ("A4", "PLA", "D0FF00FF")]
        self.report_ams(*trays)
        yellow = self.track_all()["spools"][2]["id"]
        self.send([(1, BLACK, 16.73), (3, lime, 1.12)])      # the first real print, near enough
        ask, = self.state()["waiting"]
        self.assertEqual((ask["suggest"], ask["slot"], self.left(yellow)), (yellow, "A3", 1000))
        self.assertIn("Did the 1.12 g of SUNLU PETG in \"Bracket\" come from Yellow PETG?", self.texts())
        yes = self.host.notes[-1][2]
        self.assertTrue(yes() and yes())                     # a second press changes nothing
        self.assertEqual((self.left(yellow), len(self.state()["spools"])), (998.88, 4))
        self.assertEqual(self.host.plugin.ledger.data["links"], {})      # another colour: it asks before it remembers
        self.assertIn("Use Yellow PETG for neon yellow SUNLU PETG in later prints too?", self.texts())
        self.assertEqual(self.texts().count("in later prints too?"), 1)
        self.assertTrue(self.host.notes[-1][2]())
        self.send([(3, lime, 1.12)])
        self.assertEqual((self.left(yellow), self.state()["waiting"]), (997.76, []))
        fresh = self.add("Yellow PETG", "#FFF72B", preset="", type="PETG", in_use=True)
        self.send([(3, lime, 5)])                            # the answer moves on to the new spool
        self.host.page(do="retire", id=yellow, value=True)
        self.send([(3, lime, 5)])
        self.assertEqual(self.left(fresh), 990)

    def test_no_suggestion_from_another_material(self):
        self.report_ams(("A1", "PLA", "D0FF00FF"))
        self.track_all()
        self.send([(3, "#D4FF00", 5)])
        self.assertIsNone(self.state()["waiting"][0]["suggest"])

    def stock(self):
        return {s["name"]: s["stock"] for s in self.state()["spools"]}

    def test_spools_out_of_the_ams_are_in_stock(self):
        self.report_ams(("A1", "PETG", "161616FF"), ("A2", "PLA", "FFFFFFFF"))
        self.track_all()
        self.assertEqual(self.stock(), {"Black PETG": False, "White PLA": False})
        self.send([(1, BLACK, 100)])
        self.report_ams(("A1", "PETG", "F72323FF"), ("A2", "PLA", "FFFFFFFF"))      # black swapped for red
        state = self.track_all()
        self.assertEqual(self.stock(), {"Black PETG": True, "White PLA": False, "Red PETG": False})
        self.assertEqual(state["spools"][0]["remaining"], 900)
        self.report_ams(("A1", "PETG", "161616FF"), ("A2", "PLA", "FFFFFFFF"))      # and back
        self.assertEqual(self.stock(), {"Black PETG": False, "White PLA": False, "Red PETG": True})
        self.report_ams()                                                           # AMS unknown: claim nothing
        self.assertEqual(set(self.stock().values()), {None})

    def test_new_spool_moves_the_old_one_to_stock_and_back(self):
        self.report_ams(("A1", "PETG", "161616FF"))
        old = self.track_all()["spools"][0]["id"]
        self.add("Fresh", preset="", type="PETG", in_use=True)
        self.assertEqual(self.stock(), {"Black PETG": True, "Fresh": False})
        self.host.page(do="use", id=old)
        self.assertEqual(self.stock(), {"Black PETG": False, "Fresh": True})

    def test_several_units_and_two_external_spools(self):
        red = self.add("Red", RED)
        self.report_ams(("Ext", "PETG", "F72323FF"), ("Ext", "", ""), *[(f"{unit}{n}", "PLA", "0B6CC4FF") for unit in "ABCD" for n in range(1, 5)],
                        ("HT-A", "PETG", "F72323FF"))
        trays = self.state()["ams"]
        self.assertEqual([t["slot"] for t in trays], ["External 1", "External 2"] + [f"{u}{n}" for u in "ABCD" for n in range(1, 5)] + ["HT-A"])
        self.assertEqual([t["slot"] for t in trays if t["spool"] == red], ["HT-A"])      # not the holder, which is often left set

    def test_two_slots_never_share_a_spool(self):
        self.report_ams(("Ext", "PETG", "161616FF"), ("A1", "PETG", "161616FF"), ("A2", "PETG", "161616FF"))
        self.add("Black", preset="", type="PETG")
        self.assertEqual([bool(t["spool"]) for t in self.state()["ams"]], [False, True, False])
        self.add("Black 2", preset="", type="PETG")
        self.assertEqual([bool(t["spool"]) for t in self.state()["ams"]], [False, True, True])
        self.assertEqual(self.stock(), {"Black": False, "Black 2": False})

    def test_a_shelf_spool_is_loaded_under_the_printers_colour(self):
        shelf = self.add("Red refill", "#AA0000", left=400)
        self.add("White", "#FFFFFF", preset="Bambu PLA Basic @BBL X1C")
        self.report_ams(("A1", "PETG", "F72323FF"))
        self.assertEqual(self.state()["ams"][0]["stock"], [shelf])
        state = self.host.page(do="put", id=shelf, slot="A1")
        self.assertEqual((state["ams"][0]["spool"], len(state["spools"])), (shelf, 2))
        self.send([(3, "#AA0000", 10)])                      # the project still has the old colour
        self.send([(3, RED, 10)])
        self.assertEqual(self.left(shelf), 380)
        self.assertEqual(self.host.page(do="put", id=shelf, slot="A4")["type"], "error")

    def slots(self):
        state = self.state()
        names = {s["id"]: s["name"] + (f" ({s['roll']})" if s["roll"] else "") for s in state["spools"]}
        return {t["slot"]: (names.get(t["spool"]), t["says"]) for t in state["ams"]}

    def test_moving_a_spool_into_a_taken_slot_and_back(self):
        black, yellow = ("A1", "PETG", "161616FF"), ("A2", "PETG", "FDF12BFF")
        self.report_ams(black, yellow)
        first, second = (s["id"] for s in self.track_all()["spools"])
        blue = self.add("Blue PETG", "#0B6CC4", left=640)
        self.host.page(do="put", id=blue, slot="A2")
        self.assertEqual(self.slots(), {"A1": ("Black PETG", ""), "A2": ("Blue PETG", "Yellow PETG")})
        self.assertEqual(self.stock(), {"Black PETG": False, "Yellow PETG": True, "Blue PETG": False})
        self.assertEqual([s["color"] for s in self.state()["spools"]], [BLACK, "#FDF12B", "#0B6CC4"])
        self.send([(2, "#FDF12B", 40)])                                     # the printer's old name for it
        self.assertEqual((self.left(blue), self.left(second)), (600, 1000))
        self.report_ams(black, ("A2", "", ""))                              # the swap itself
        self.assertEqual(self.slots()["A2"], ("Blue PETG", "empty"))
        self.report_ams(black, ("A2", "PETG", "0A6CC0FF"))                   # then set on the Device page
        self.assertEqual(self.slots()["A2"], ("Blue PETG", ""))
        self.send([(2, "#0A6CC0", 40)])
        self.assertEqual((self.left(blue), self.left(second)), (560, 1000))
        self.report_ams(black, yellow)                                      # a real swap is still noticed
        self.assertEqual(self.slots()["A2"], ("Yellow PETG", ""))
        self.assertEqual(self.left(first), 1000)

    def test_moving_a_spool_to_stock(self):
        black = ("A1", "PETG", "161616FF")
        self.report_ams(black)
        self.track_all()
        spool = self.add("Black refill", preset="", type="PETG", left=500)
        self.host.page(do="take_out", slot="A1")
        self.assertEqual(self.slots()["A1"], (None, "Black PETG"))          # nor does its twin take the slot
        self.assertEqual(self.state()["ams"][0]["empty"], True)
        self.assertEqual(set(self.stock().values()), {True})
        self.host.page(do="put", id=spool, slot="A1")
        self.assertEqual(self.slots()["A1"], ("Black refill", ""))
        self.send([(1, BLACK, 100)])
        self.assertEqual(self.left(spool), 400)
        self.host.page(do="take_out", slot="A1")
        self.report_ams(("A1", "", ""))
        self.assertEqual(self.slots()["A1"], (None, ""))
        self.report_ams(black)                                              # put back in: recognised again
        self.assertIsNotNone(self.slots()["A1"][0])

    def test_material_and_colour_changed_on_the_device_page(self):
        a2, black = ("A2", "PLA", "FFFFFFFF"), ("A1", "PETG", "161616FF")
        self.report_ams(black, a2)
        first, white = (s["id"] for s in self.track_all()["spools"])
        blue = self.add("Blue PLA", "#0B6CC4", preset="", type="PLA", left=640)
        self.send([(1, BLACK, 100)])

        def check(slot, stock, weights):
            self.assertEqual((self.slots()["A1"], self.stock()), (slot, stock))
            self.assertEqual([self.left(s) for s in (first, white, blue)], weights)

        self.report_ams(("A1", "PLA", "0B6CC4FF"), a2)      # to a filament in stock
        check(("Blue PLA", ""), {"Black PETG": True, "White PLA": False, "Blue PLA": False}, [900, 1000, 640])
        self.report_ams(("A1", "TPU", "F72323FF"), a2)      # to one that is not tracked: offered, and nothing is guessed
        check((None, ""), {"Black PETG": True, "White PLA": False, "Blue PLA": True}, [900, 1000, 640])
        tray = self.state()["ams"][0]
        self.assertEqual((tray["name"], tray["empty"], tray["stock"]), ("Red TPU", False, []))
        self.report_ams(("A1", "PLA", "161616FF"), a2)      # the same colour in another material is another filament
        check((None, ""), {"Black PETG": True, "White PLA": False, "Blue PLA": True}, [900, 1000, 640])
        self.report_ams(black, a2)                          # and back
        check(("Black PETG", ""), {"Black PETG": False, "White PLA": False, "Blue PLA": True}, [900, 1000, 640])

        self.host.page(do="put", id=blue, slot="A1")        # moved there by hand, before the printer knows
        check(("Blue PLA", "Black PETG"), {"Black PETG": True, "White PLA": False, "Blue PLA": False}, [900, 1000, 640])
        self.report_ams(("A1", "PLA", "0B6CC4FF"), a2)      # the printer is told
        check(("Blue PLA", ""), {"Black PETG": True, "White PLA": False, "Blue PLA": False}, [900, 1000, 640])
        self.report_ams(("A1", "TPU", "F72323FF"), a2)      # another filament ends the move
        check((None, ""), {"Black PETG": True, "White PLA": False, "Blue PLA": True}, [900, 1000, 640])
        self.report_ams(black, a2)
        check(("Black PETG", ""), {"Black PETG": False, "White PLA": False, "Blue PLA": True}, [900, 1000, 640])
        self.send([(1, BLACK, 100)])                        # and prints follow what is loaded now
        check(("Black PETG", ""), {"Black PETG": False, "White PLA": False, "Blue PLA": True}, [800, 1000, 640])

    def edit(self, spool, **changes):
        now = next(s for s in self.state()["spools"] if s["id"] == spool)
        return self.host.page(do="edit_spool", id=spool, values={**now, "remaining": "", **changes})

    def test_an_edited_spool_keeps_its_slot_and_prints(self):
        self.report_ams(("A1", "PETG", "161616FF"))
        spool = self.track_all()["spools"][0]["id"]
        self.send([(1, BLACK, 100)])
        self.edit(spool, name="Olive PETG", color="#6B7339")
        self.assertEqual(self.slots()["A1"], ("Olive PETG", "Black PETG"))
        self.assertEqual(self.state()["jobs"][0]["lines"][0]["spool"], spool)
        self.send([(1, BLACK, 100)])
        self.assertEqual(self.left(spool), 800)
        self.report_ams(("A1", "PETG", "6B7339FF"))
        self.assertEqual(self.slots()["A1"], ("Olive PETG", ""))

    def test_the_material_follows_an_edited_preset(self):
        spool = self.add("Mine", preset="", type="PETG")
        for preset, kind in (("My own", "PETG"), ("SUNLU PLA+ 2.0 @BBL P1S", "PLA"), ("Bambu PA-CF @BBL X1C", "PA-CF"), ("Generic TPU", "TPU")):
            state = self.edit(spool, preset=preset)
            self.assertEqual(state["spools"][0]["type"], kind)

    PLA = "Bambu PLA Basic @BBL P1S 0.4 nozzle"

    def test_the_preset_decides_the_material_of_a_new_spool(self):
        for kind, preset, right in (("PETG", self.PLA, "PLA"), ("PETG", "", "PETG"), ("PETG", "My own", "PETG"), ("PLA-S", "Bambu Support For PLA @BBL P1S", "PLA-S"),
                                    ("PA6-CF", "Bambu PA6-CF @BBL X1C", "PA6-CF"), ("PETG", "Mine for PLA and PETG", "PETG"), ("PLA", "My own @BBL PETG", "PLA")):
            self.add("Green", "#00E61A", preset=preset, type=kind)      # picked from a slot, then the preset was changed
            self.assertEqual(self.state()["spools"][-1]["type"], right, preset)

    def test_a_material_stored_wrong_is_corrected(self):
        green = ("A2", "PETG", "00E61AFF")
        spool = self.add("Bambu PLA Basic", "#00E61A", preset=self.PLA, type="PLA", left=95)
        own = self.add("Odd", "#0B6CC4", preset="My own", type="ABS")
        path = self.storage / "spool_ledger.json"
        old = json.loads(path.read_text())
        old["spools"][0]["type"] = "PETG"                    # as an edit before 0.7.1 left it
        path.write_text(json.dumps(old))
        self.host = Host(self.storage)
        self.report_ams(green)
        state = self.state()
        self.assertEqual([(s["type"], s["kind"], s["remaining"]) for s in state["spools"]], [("PLA", "PLA", 95), ("ABS", "ABS", 1000)])
        self.assertIsNone(state["ams"][0]["spool"])          # green PETG is not this spool
        self.report_ams(("A2", "PLA", "00E61AFF"))
        self.assertEqual(self.state()["ams"][0]["spool"], spool)
        state = self.host.page(do="restore", text=json.dumps({"backup": "Spool Ledger", "saved_at": 1, **old}))
        self.assertEqual([s["type"] for s in state["spools"]], ["PLA", "ABS"])

        line = {"slot": 1, "type": "PETG", "preset": self.PLA, "color": "#00E61A", "grams": 5, "spool": spool}
        old["jobs"] = [{"id": "j", "at": 1, "kind": "print", "name": "x", "fraction": 1.0, "outcome": "sent", "device": "", "lines": [line]}]
        path.write_text(json.dumps(old))                     # Orca said that this preset is PETG, whatever its name
        self.assertEqual(Host(self.storage).page(do="ready")["spools"][0]["type"], "PETG")

    def test_a_print_of_another_material_does_not_set_the_preset(self):
        spool = self.add("Green PLA", "", preset="", type="PLA")
        self.send([(1, BLACK, 10)])
        ask, = self.state()["waiting"]
        state = self.host.page(do="assign", id=ask["job"], line=ask["line"], spool=spool)
        self.assertEqual([(s["preset"], s["type"], s["color"], s["remaining"]) for s in state["spools"]], [("", "PLA", BLACK, 990)])

    def test_a_spare_roll_takes_over(self):
        self.report_ams(("A1", "PETG", "161616FF"))
        first = self.track_all()["spools"][0]["id"]
        self.edit(first, remaining=50)
        state = self.host.page(do="add_roll", id=first, remaining="1000")
        spare = state["spools"][1]
        self.assertEqual((spare["name"], spare["color"], spare["type"], spare["remaining"]), ("Black PETG", BLACK, "PETG", 1000))
        self.assertEqual(self.slots()["A1"], ("Black PETG (1)", ""))
        self.send([(1, BLACK, 50)])
        self.assertEqual((self.left(first), self.slots()["A1"]), (0, ("Black PETG (2)", "")))
        self.send([(1, BLACK, 50)])
        self.assertEqual((self.left(first), self.left(spare["id"])), (0, 950))
        self.host.page(do="add_roll", id=spare["id"], remaining="900", slot="A1")
        self.assertEqual(self.slots()["A1"], ("Black PETG (3)", ""))
        self.send([(1, BLACK, 900)])                        # also when the user put the empty one there
        self.assertEqual(self.slots()["A1"], ("Black PETG (2)", ""))
        self.assertIn("is empty", self.host.page(do="put", id=first, slot="A1")["text"])
        self.assertEqual(self.host.page(do="add_roll", id=first, remaining="full")["type"], "error")

    def test_a_moved_spool_can_be_finished_or_deleted(self):
        self.report_ams(("A1", "PETG", "161616FF"), ("A2", "", ""))
        for step in ({"do": "retire", "value": True}, {"do": "delete_spool"}):
            blue = self.add("Blue", "#0B6CC4", preset="", type="PLA")
            self.host.page(do="put", id=blue, slot="A2")
            self.assertEqual(self.slots()["A2"], ("Blue", "empty"))
            self.assertEqual(self.host.page(id=blue, **step)["type"], "state")
            self.assertEqual(self.slots()["A2"], (None, ""))
        self.assertEqual(self.host.page(do="put", id=blue, slot="A2")["type"], "error")

    def test_moves_survive_a_restart(self):
        self.report_ams(("A1", "PETG", "161616FF"))
        self.track_all()
        blue = self.add("Blue", "#0B6CC4", preset="", type="PLA")
        self.host.page(do="put", id=blue, slot="A1")
        self.assertEqual(json.loads((self.storage / "spool_ledger.json").read_text())["slots"]["A1"]["spool"], blue)

    def test_newest_report_counts(self):
        self.report_ams(*self.LOADED, noise=40000)          # more than the first look at the log covers
        self.assertEqual(len(self.state()["ams"]), 5)
        self.report_ams(("Ext", "", ""), ("A1", "TPU", "0000FFFF"))
        self.assertEqual([t["name"] for t in self.state()["ams"]][1:], ["Blue TPU"])
        self.report_ams()                                   # printer gone
        self.assertEqual(self.state()["ams"], [])

    def test_without_a_report_the_open_project_is_offered(self):
        (self.log.parent / "debug_Sun_Dec_27_15_00_00_1.log.0").write_text(
            "build_filament_ams_list: name A1 setting_id x type PLA color FFFFFFFF\nload_ams_list: 1 items\n")
        state = self.state()                                # that log is another run's
        self.assertEqual((state["ams"], [p["preset"] for p in state["untracked"]]), ([], [SUNLU, GENERIC]))
        self.add("Black")
        self.assertEqual([p["preset"] for p in self.state()["untracked"]], [GENERIC])

    def test_the_tab_names_the_step_that_is_missing(self):
        def why():
            state = self.state()
            self.assertEqual(state["ams"], [])
            return state["ams_why"]

        start = "[info]\t2026-12-27 16:00:00.1[Thread 0x1]:gui mode, Current OrcaSlicer Version 2.5.5\n"
        self.assertIn("not keeping a log", why())
        self.log.write_text(start + "[warning]\t2026-12-27 16:30:00.1[Thread 0x1]:something\n")
        self.assertIn("set Log level to info", why())
        with self.log.open("a") as log:                     # raised while Orca runs
            log.write("[info]\t2026-12-27 16:31:00.1[Thread 0x1]:something\n")
        self.assertIn("Waiting for your printer", why())
        self.log.write_text(start + "[info]\t2026-12-27 16:00:02.1[Thread 0x1]:[AUDIT] CPython audit hook installed successfully\n")
        self.assertIn("Waiting for your printer", why())
        self.report_ams()
        self.assertIn("not connected to a printer", why())
        with self.log.open("a") as log:
            log.write("load_ams_list: 5 items\n")
        self.assertIn("a form the plugin can't read", why())
        self.report_ams(*self.LOADED)
        self.assertEqual((len(self.state()["ams"]), self.state()["ams_why"]), (5, ""))
        self.log.unlink()
        self.log.parent.rmdir()
        self.assertIn("could not be read", why())

    def test_the_list_appears_without_reopening_the_tab(self):
        self.state()
        self.assertIsNone(self.host.page(do="poll"))        # nothing new, so the page is left alone
        self.report_ams(*self.LOADED)
        self.assertEqual(len(self.host.page(do="poll")["ams"]), 5)
        self.assertIsNone(self.host.page(do="poll"))

    def test_a_new_spool_in_a_slot_takes_over(self):
        self.report_ams(*self.LOADED)
        old = self.track_all()["spools"][0]["id"]
        self.send([(1, BLACK, 10)])
        new = self.add("Black PETG", preset="", type="PETG", in_use=True)
        self.send([(1, BLACK, 10)])
        self.assertEqual((self.left(old), self.left(new)), (990, 990))


class Spools(Case):
    def test_new_weight_settles_earlier_prints(self):
        black = self.add("Black")
        self.send([(1, BLACK, 100)])
        self.host.page(do="edit_spool", id=black,
                       values={"name": "Black", "preset": SUNLU, "color": BLACK, "remaining": "870,5"})
        self.assertEqual(self.left(black), 870.5)
        job = self.state()["jobs"][0]
        self.assertTrue(job["lines"][0]["settled"])
        self.host.page(do="fraction", id=job["id"], value=0)
        self.assertEqual(self.left(black), 870.5)

    def test_editing_details_keeps_the_weight(self):
        black = self.add("Black")
        self.send([(1, BLACK, 100)])
        self.host.page(do="edit_spool", id=black, values={"name": "Matte", "preset": SUNLU, "color": BLACK, "remaining": ""})
        self.assertEqual(self.left(black), 900)

    def test_spools_saved_by_the_first_version(self):
        spool = {"id": "a", "name": "Black", "preset": SUNLU, "color": BLACK, "full_g": 1000, "tare_g": 0,
                 "base_g": 800, "base_at": 1, "created_at": 1, "retired": False}
        (self.storage / "spool_ledger.json").write_text(json.dumps({"schema": 1, "jobs": [], "spools": [
            {**spool, "slot": ""}, {**spool, "id": "b", "slot": "A2"}]}))
        self.send([(1, BLACK, 10)])
        self.assertEqual((self.left("a"), self.left("b")), (800, 790))

    def test_retired_spool_is_not_matched_and_used_spool_is_not_deleted(self):
        old, new = self.add("Old"), self.add("New")
        self.host.page(do="retire", id=old, value=True)
        self.send([(1, BLACK, 10)])
        self.assertEqual(self.left(new), 990)
        self.assertEqual(self.host.page(do="delete_spool", id=new)["type"], "error")

    def test_bad_input(self):
        for values in ({"name": ""}, {"name": "x", "remaining": "abc"}, {"name": "x", "remaining": "nan"}):
            self.assertEqual(self.host.page(do="add_spool", spools=[{"name": "ok"}, values])["type"], "error", values)
        self.assertEqual(self.state()["spools"], [])
        black = self.add("Black")
        self.send([(1, BLACK, 10)])
        job = self.state()["jobs"][0]["id"]
        self.assertEqual(self.host.page(do="fraction", id=job, value=None)["type"], "error")
        self.assertEqual(self.left(black), 990)

    def test_manual_log(self):
        black = self.add("Black")
        self.host.page(do="log", id=black, grams="12.5", note="Purge")
        self.assertEqual(self.left(black), 987.5)

    def many(self, *rows):
        return self.host.page(do="add_many", rows=[dict(zip(("name", "color", "remaining", "count", "shade", "type"), row)) for row in rows])

    def test_several_spools_at_once(self):
        state = self.many(("SUNLU  PETG", "#161616", "1000", "3", "Black"), ("SUNLU PETG", "#6b7339", "605,5", 1, "Olive"),
                          ("Bambu Blue PLA Matte", "#0B6CC4", 640, "", "Blue"), ("Yellow PETG", "#FDF12B", 880, 1, "", "PETG"))
        self.assertEqual([(s["name"], s["type"], s["remaining"]) for s in state["spools"]],
                         [("SUNLU PETG Black", "PETG", 1000), ("SUNLU PETG Black", "PETG", 1000), ("SUNLU PETG Black", "PETG", 1000), ("SUNLU PETG Olive", "PETG", 605.5), ("Bambu Blue PLA Matte", "PLA", 640), ("Yellow PETG", "PETG", 880)])
        self.assertEqual(len({s["id"] for s in state["spools"]}), 6)
        self.send([(1, BLACK, 10)])                         # found by material and colour
        self.assertEqual(sum(s["remaining"] for s in self.state()["spools"]), 5115.5)

    def test_several_rolls_at_once(self):
        first = self.add("Matte", left=0)
        self.assertEqual(self.state()["spools"][0]["roll"], 0)
        state = self.host.page(do="add_roll", id=first, remaining="900", count="3")
        self.assertEqual([(s["name"], s["remaining"], s["roll"]) for s in state["spools"]], [("Matte", 0, 1), ("Matte", 900, 2), ("Matte", 900, 3), ("Matte", 900, 4)])
        for count in ("0", "51", "1.5", "two"):
            self.assertEqual(self.host.page(do="add_roll", id=first, remaining="900", count=count)["type"], "error")
        rolls = [s["id"] for s in state["spools"]]
        self.assertEqual([s["roll"] for s in self.host.page(do="retire", id=first, value=True)["spools"]], [1, 2, 3, 4])      # numbers stay put
        for spool in rolls[1:3]:
            state = self.host.page(do="retire", id=spool, value=True)
        self.assertEqual([s["roll"] for s in state["spools"]], [1, 2, 3, 0])                       # the last one left is just "Matte"

    def test_everyday_names_of_colours(self):
        for color, name in (("#6F7608", "Olive"), ("#6B7339", "Olive"), ("#808000", "Olive"), ("#C8F420", "Neon yellow"), ("#E4FF0D", "Neon yellow"),
                            ("#FFF144", "Yellow"), ("#FFFF00", "Yellow"), ("#FDD835", "Yellow"), ("#9CCC2E", "Green"), ("#00F900", "Green"),
                            ("#1F5A32", "Green"), ("#6B4226", "Brown"), ("#FFFFFF", "White"), ("#A8A9AD", "Grey"), ("#161616", "Black")):
            self.assertEqual(self.host.module.color_name(color), name, color)

    def test_a_name_is_numbered_only_for_another_colour(self):
        state = self.many(("SUNLU PETG", "#3E9B35", 1000, 2, "Green"), ("SUNLU PETG", "#2E8B25", 1000, 2, "Green"))
        self.assertEqual([s["name"] for s in state["spools"]], ["SUNLU PETG Green"] * 2 + ["SUNLU PETG Green 2"] * 2)
        self.assertEqual([s["roll"] for s in state["spools"]], [1, 2, 1, 2])

    def test_numbers_from_older_versions_go_once(self):
        for name, color in (("Matte 2", BLACK), ("Matte 3", BLACK), ("Mine 1", RED), ("Mine 2", RED), ("PLA 2", "#FFFFFF")):
            self.add(name, color)
        path = self.storage / "spool_ledger.json"
        old = json.loads(path.read_text())
        del old["numbered"], old["sort"]
        path.write_text(json.dumps(old))
        self.host = Host(self.storage)
        plain = ["Matte", "Matte", "Mine 1", "Mine 2", "PLA 2"]
        self.assertEqual([s["name"] for s in self.state()["spools"]], plain)
        state = self.host.page(do="restore", text=json.dumps({"backup": "Spool Ledger", "saved_at": 1, **old}))
        self.assertEqual([s["name"] for s in state["spools"]], plain)
        self.host.page(do="edit_spool", id=state["spools"][1]["id"], values={**state["spools"][1], "name": "Matte 7", "remaining": ""})
        self.host = Host(self.storage)                      # a number typed after that is the user's own
        self.assertEqual(self.state()["spools"][1]["name"], "Matte 7")

    def test_the_order_is_kept(self):
        self.assertEqual(self.state()["sort"], "name")
        self.assertEqual(self.host.page(do="sort", value="color")["sort"], "color")
        self.assertEqual(self.host.page(do="sort", value="size")["type"], "error")
        self.assertEqual(Host(self.storage).page(do="ready")["sort"], "color")
        order = self.host.module.color_order
        rainbow = ["#D32F2F", "#D81B2C", "#FF7A1A", "#FDD835", "#3E9B35", "#0B6CC4", "#7B3FBF", "#FFFFFF", "#8E9089", "#161616", ""]
        self.assertEqual(sorted(rainbow[2:], key=order), rainbow[2:])
        self.assertLess(max(map(order, rainbow[:2])), order("#FF7A1A"))

    def test_several_spools_are_added_together_or_not_at_all(self):
        good = ("SUNLU PETG", BLACK, 1000)
        for bad in (("", BLACK, 1000), ("SUNLU PETG", "", 1000), ("My favourite", BLACK, 1000), ("SUNLU PETG", BLACK, "full"),
                    ("SUNLU PETG", BLACK, 1000, 0.5), ("SUNLU PETG", BLACK, 1000, 51)):
            self.assertEqual(self.many(good, bad)["type"], "error", bad)
        self.assertEqual(self.many()["type"], "error")
        self.assertEqual(self.state()["spools"], [])


class Backup(Case):
    def setUp(self):
        super().setUp()
        rows = [{"name": "Black PETG", "preset": SUNLU, "color": BLACK, "remaining": 500}, {"name": "Red PETG", "preset": GENERIC, "color": RED, "remaining": 800}]
        self.ids = [s["id"] for s in self.host.page(do="add_spool", spools=rows)["spools"]]
        self.host.page(do="log", id=self.ids[0], grams=20.5, note="By hand")

    def text(self):
        return self.host.plugin.ledger.backup()

    def weights(self):
        return {s["name"]: s["remaining"] for s in self.host.page(do="ready")["spools"]}

    def test_a_backup_brings_everything_back(self):
        self.host.page(do="theme", value="dark")
        self.host.page(do="sort", value="left")
        text, before = self.text(), self.host.page(do="ready")
        self.host.page(do="edit_spool", id=self.ids[0], values={"name": "Changed", "remaining": 1})
        preview = self.host.page(do="restore_preview", text=text)
        self.assertEqual((preview["type"], preview["holds"], preview["now"]), ("backup", "2 spools and 1 print", "2 spools and 1 print"))
        self.assertIn("Changed", self.weights())      # looking at a backup changes nothing
        after = self.host.page(do="restore", text=text)
        for key in ("spools", "jobs", "low_g", "theme", "sort"):
            self.assertEqual(after[key], before[key])
        self.assertTrue(after["replaced"])
        self.assertIn("Changed", (self.storage / "spool_ledger.json.before-restore").read_text())
        self.assertEqual(Host(self.storage).page(do="ready")["spools"], before["spools"])
        self.host.page(do="undo_restore")
        self.assertEqual(self.weights(), {"Changed": 1, "Red PETG": 800})
        self.assertEqual(self.host.page(do="undo_restore")["type"], "error")

    def test_a_real_print_survives_a_backup(self):
        usage = self.host.module.usage_from_3mf(DATA)
        profile = self.host.module.profile_from_3mf(DATA)
        ledger = self.host.plugin.ledger
        job = ledger.add_job("Boxes", usage, profile=profile)
        ledger.set_stop(job["id"], layer=20)
        before = json.loads(json.dumps(ledger.data))
        self.assertTrue(profile)
        self.host.page(do="restore", text=self.text())
        self.assertEqual(ledger.data, before)

    def test_a_bad_backup_changes_nothing(self):
        good, before = json.loads(self.text()), self.weights()
        spool, job = good["spools"][0], good["jobs"][0]
        bad = ["", "[]", "{}", (self.storage / "spool_ledger.json").read_text(), self.text()[:-40]]
        for change in ({"schema": 99}, {"spools": None}, {"spools": [spool, spool]}, {"jobs": [{**job, "lines": [{}]}]},
                       {"spools": [{**spool, "id": '"><img src=x>'}]}, {"spools": [{**spool, "base_g": "5"}]},
                       {"spools": [{**spool, "base_g": float("nan")}]}, {"spools": []}, {"jobs": [{**job, "profile": "{"}]}):
            bad.append(json.dumps({**good, **change}))
        for text in bad:
            for step in ("restore_preview", "restore"):
                with self.subTest(text=text[:60], step=step):
                    self.assertEqual(self.host.page(do=step, text=text)["type"], "error")
        self.assertEqual(self.weights(), before)

    def test_a_restore_that_cannot_be_saved_changes_nothing(self):
        text, before = self.text(), self.weights()
        self.host.page(do="edit_spool", id=self.ids[0], values={"name": "Black PETG", "remaining": 3})
        with mock.patch.object(self.host.plugin.ledger, "save", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.host.page(do="restore", text=text)
        self.assertNotEqual(self.weights(), before)
        self.assertEqual(self.weights()["Black PETG"], 3)

    def test_saving_a_backup_asks_orca_and_says_where_it_went(self):
        home = self.root / "home"
        (home / "Downloads").mkdir(parents=True)
        with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}):
            self.assertIn("not saved", self.host.page(do="backup")["text"])      # not allowed
            self.assertEqual(len(self.host.denied), 1)
            self.host.denied.clear()
            self.host.permissions.setdefault("fs_readwrite", []).append(str(home / "Downloads" / "*"))
            reply = self.host.page(do="backup")
        [path] = (home / "Downloads").iterdir()
        self.assertEqual(reply["type"], "saved")
        self.assertIn(path.name, reply["text"])
        self.assertEqual(self.host.page(do="restore_preview", text=path.read_text())["type"], "backup")


class Browser(Case):
    def test_only_the_two_known_pages_can_be_opened(self):
        with mock.patch.object(sys, "platform", "darwin"), mock.patch.object(subprocess, "Popen") as run:
            self.assertIn("Opened", self.host.page(do="open", page="coffee")["text"])
            run.assert_called_once_with(["open", "https://buymeacoffee.com/cooper645"])
            self.assertIn("not opened", self.host.page(do="open", page="https://example.com")["text"])
            self.assertEqual(run.call_count, 1)
            self.host.page(do="open", page="works")
            self.assertIn("template=works.yml", run.call_args.args[0][1])

    def test_windows_opens_the_address_itself(self):
        with mock.patch.object(sys, "platform", "win32"), mock.patch.object(os, "startfile", create=True) as start:
            self.host.page(do="open", page="report")
        self.assertIn(f"version={self.host.module.VERSION}", start.call_args.args[0])

    def test_a_no_to_orca_leaves_the_address_to_copy(self):
        with mock.patch.object(subprocess, "Popen", side_effect=PermissionError):
            self.assertIn("copy the address", self.host.page(do="open", page="coffee")["text"])


class Page(Case):
    def test_the_version_is_the_same_everywhere(self):
        version = self.host.module.VERSION
        self.assertIn(f'# version = "{version}"', PLUGIN.read_text())
        self.assertIn(f"Spool Ledger {version}<", self.host.plugin.get_ui())
        self.assertNotRegex(self.host.plugin.get_ui(), "%[A-Z]+%")

    def test_tab_icon_is_a_file_orca_can_draw(self):
        path = pathlib.Path(self.host.call("get_icon"))
        self.assertEqual((path.parent, path.suffix), (self.storage, ".svg"))
        self.assertEqual(ET.parse(path).getroot().get("height"), "20")
        path.unlink()
        path.mkdir()      # the file can't be written: the tab must still open
        self.assertEqual(self.host.call("get_icon"), "")

    def test_theme_is_kept_and_applied_from_the_start(self):
        self.assertIn('data-theme="system">', self.host.plugin.get_ui())
        self.assertEqual(self.host.page(do="theme", value="dark")["theme"], "dark")
        self.assertIn('<html lang="en" data-theme="dark">', self.host.plugin.get_ui())
        self.assertEqual(self.host.page(do="theme", value="pink")["type"], "error")
        self.assertEqual(Host(self.storage).page(do="ready")["theme"], "dark")

    def test_matching_refills_share_a_group(self):
        for name, color in (("Black", BLACK), ("Red", RED), ("Black", BLACK)):
            self.add(name, color)
        one, red, two = (s["group"] for s in self.state()["spools"])
        self.assertEqual(one, two)
        self.assertNotEqual(one, red)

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

    def reinstalled(self):
        """The local copy, installed again after the hub copy was in use: it still has its own old file."""
        self.add("Old")
        hub = self.storage.parent / "_subscribed/user/uuid"
        hub.mkdir(parents=True)
        self.host = Host(hub)
        self.state()
        time.sleep(1.1)
        self.add("New", RED)
        self.host = Host(self.storage)
        return self.state()

    def names(self, state):
        return [s["name"] for s in state["spools"]]

    def test_an_old_copy_offers_the_newer_spools(self):
        state = self.reinstalled()
        self.assertEqual((self.names(state), state["newer"]["holds"]), (["Old"], "2 spools and 0 prints"))
        state = self.host.page(do="newer", value=True)
        self.assertEqual((self.names(state), state["newer"]), (["Old", "New"], None))
        self.assertEqual(self.names(self.host.page(do="undo_restore")), ["Old"])

    def test_the_old_spools_can_be_kept(self):
        self.reinstalled()
        state = self.host.page(do="newer", value=False)
        self.assertEqual((self.names(state), state["newer"]), (["Old"], None))

    def test_an_update_from_the_hub_keeps_the_spools(self):
        """Orca replaces the plugin's own folder and leaves its data. This is a file as 1.0.0 wrote it."""
        released = subprocess.run(["git", "show", "v1.0.0:spool_ledger_any.py"], cwd=PLUGIN.parent, capture_output=True)
        if released.returncode:
            self.skipTest("the released version is not in this checkout")
        hub = self.storage.parent / "_subscribed/user/uuid"
        hub.mkdir(parents=True)
        old = self.root / "old/spool_ledger_any.py"
        old.parent.mkdir()
        old.write_bytes(released.stdout)
        with mock.patch("fake_orca.PLUGIN", old):
            self.host = Host(hub)
        self.add("Black")
        self.send([(1, BLACK, 13.75)])
        before = self.state()
        self.host = Host(hub)
        after = self.state()
        self.assertEqual((after["spools"], after["jobs"], after["notice"], after["newer"]), (before["spools"], before["jobs"], "", None))


class Broker:
    """A small MQTT broker that keeps what it is sent, as Mosquitto does."""

    def __init__(self, login=("ledger", "pässword"), port=0):
        self.login, self.kept, self.connections = login, {}, 0
        self.server = socket.create_server(("127.0.0.1", port))
        self.port = self.server.getsockname()[1]
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while True:
            try:
                link = self.server.accept()[0]
            except OSError:
                return
            self.connections += 1
            with link, link.makefile("rb") as stream:
                while head := stream.read(1):
                    size = shift = 0
                    while True:
                        digit = stream.read(1)[0]
                        size, shift = size | (digit & 127) << shift, shift + 7
                        if digit < 128:
                            break
                    body = stream.read(size)
                    if head == b"\x10":
                        fields, at = [], 10
                        while at < len(body):
                            end = at + 2 + int.from_bytes(body[at:at + 2], "big")
                            fields.append(body[at + 2:end].decode())
                            at = end
                        good = tuple(fields[1:]) == self.login
                        link.sendall(b"\x20\x02\x00" + (b"\x00" if good else b"\x05"))
                        if not good:
                            break
                    elif head == b"\x33":      # QoS 1, retained
                        end = 2 + int.from_bytes(body[:2], "big")
                        topic, text = body[2:end].decode(), body[end + 2:].decode()
                        self.kept[topic] = text
                        if not text:
                            del self.kept[topic]
                        link.sendall(b"\x40\x02" + body[end:end + 2])
                    elif head == b"\x82":      # subscribe: everything that is kept, which is only the plugin's here
                        link.sendall(b"\x90\x04" + body[:2] + b"\0\0")
                        for topic, text in self.kept.items():
                            packet, size = len(topic).to_bytes(2, "big") + topic.encode() + text.encode(), b""
                            left = len(packet)
                            while left > 127:
                                size, left = size + bytes([left & 127 | 128]), left >> 7
                            link.sendall(b"\x31" + size + bytes([left]) + packet)
                    elif head == b"\xc0":
                        link.sendall(b"\xd0\0")
                    elif head == b"\xa2":
                        link.sendall(b"\xb0\x02" + body[:2])
                    else:
                        break

    def spool(self, spool_id):
        return json.loads(self.kept[f"spool_ledger/{spool_id}"])

    def close(self):
        self.server.shutdown(socket.SHUT_RDWR)      # wakes accept()
        self.server.close()


class HomeAssistant(Case):
    def setUp(self):
        super().setUp()
        self.broker = Broker()
        self.addCleanup(lambda: self.broker.close())
        self.file = self.storage / "home_assistant.json"

    def connect(self, **more):
        return self.host.page(**{"do": "ha_on", "host": "127.0.0.1", "port": str(self.broker.port), "user": "ledger", "password": "pässword", **more})

    def test_off_until_connected(self):
        self.add("Black")
        self.send([(1, BLACK, 13.75)])
        self.assertEqual(self.host.page(do="ready")["ha"], {"on": False, "problem": ""})
        self.assertEqual((self.host.asked, self.broker.connections, self.file.exists()), ([], 0, False))

    def test_every_spool_arrives(self):
        black, red = self.add("Black"), self.add("Red", RED, left=80)
        state = self.connect()
        self.assertTrue(state["done"] and state["ha"]["on"], state)
        self.assertEqual(self.host.asked, ["127.0.0.1"])
        self.assertEqual(self.broker.spool(black), {"name": "Black", "left": 1000, "place": "In stock", "material": "PETG", "color": BLACK, "shade": "Black",
                                                    "full": 1000, "status": "OK"})
        self.assertEqual(self.broker.spool(red)["status"], "Running low")
        config = json.loads(self.broker.kept[f"homeassistant/sensor/spool_ledger/{red}/config"])
        self.assertEqual((config["name"], config["state_topic"]), ("Red", f"spool_ledger/{red}"))
        every = json.loads(self.broker.kept["spool_ledger/all"])
        self.assertEqual((every["total"], every["low"], len(every["spools"])), (1080, ["Red"], 2))

    def test_a_print_is_sent_and_nothing_else_connects(self):
        black = self.add("Black")
        self.connect()
        before = self.broker.connections
        for action in ("poll", "refresh", "ready"):
            self.host.page(do=action)
        self.host.page(do="theme", value="dark")
        self.assertEqual(self.broker.connections, before)
        self.send([(1, BLACK, 13.75)])
        self.assertEqual(self.broker.spool(black)["left"], 986.25)
        self.assertEqual(self.broker.connections, before + 1)
        self.assertNotIn("Bracket", json.dumps(self.broker.kept))      # no print names

    def test_finished_spool_disappears_and_edits_show(self):
        black, red = self.add("Black"), self.add("Red", RED)
        self.connect()
        self.host.page(do="retire", id=black, value=True)
        self.assertFalse([topic for topic in self.broker.kept if black in topic])
        self.host.page(do="edit_spool", id=red, values={"name": "Ruby", "color": RED, "preset": SUNLU, "full_g": 1000, "tare_g": 0, "remaining": 500})
        self.assertEqual((self.broker.spool(red)["name"], self.broker.spool(red)["left"]), ("Ruby", 500))

    def test_the_slot_stays_known_after_a_restart(self):
        self.report_ams(("A1", "PETG", BLACK))
        black = self.add("Black")
        self.connect()
        self.assertEqual(self.broker.spool(black)["place"], "A1")
        self.log.unlink()
        self.host = Host(self.storage)
        self.host.network.add("127.0.0.1")
        self.assertEqual(self.host.page(do="ready")["ams"], [])
        self.add("Red", RED)
        self.assertEqual(self.broker.spool(black)["place"], "A1")

    def test_another_copy_leaves_nothing_behind(self):
        """A copy that was removed without disconnecting: its spools have other ids."""
        old = self.add("Black")
        self.connect()
        hub = self.storage.parent / "_subscribed/user/uuid"
        hub.mkdir(parents=True)
        (hub / "spool_ledger.json").write_text('{"schema": 1, "spools": [], "jobs": []}')
        self.host = Host(hub)
        new = self.add("Black")
        self.connect()
        self.assertFalse([topic for topic in self.broker.kept if old in topic])
        self.assertEqual(self.broker.spool(new)["left"], 1000)
        self.assertEqual(len(self.broker.kept), 2 * 1 + 5)

    def test_wrong_login_or_address_is_not_kept(self):
        self.add("Black")
        for more, text in (({"password": "x"}, "username and password"), ({"host": " "}, "address"), ({"port": "x"}, "port"), ({"port": "1"}, "No answer")):
            answer = self.connect(**more)
            self.assertEqual(answer["type"], "error")
            self.assertIn(text, answer["text"])
        self.assertFalse(self.file.exists())
        self.assertTrue(self.connect(host="http://127.0.0.1:8123/")["ha"]["on"])

    def test_something_that_is_not_a_broker(self):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)

        def answer():
            with server.accept()[0] as link:
                link.recv(100)
                link.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
        threading.Thread(target=answer, daemon=True).start()
        self.assertIn("No answer", self.connect(port=str(server.getsockname()[1]))["text"])

    def test_saying_no_is_respected(self):
        self.host.allow_network = False
        self.assertIn("did not allow", self.connect()["text"])
        self.assertFalse(self.file.exists())

    def test_an_unreachable_broker_does_not_stop_tracking(self):
        black = self.add("Black")
        self.connect()
        port = self.broker.port
        self.broker.close()
        time.sleep(0.05)
        self.send([(1, BLACK, 10)])
        self.assertEqual(self.left(black), 990)
        self.assertIn("No answer", self.host.page(do="refresh")["ha"]["problem"])
        self.broker = Broker(port=port)
        self.host.page(do="refresh")
        self.assertEqual(self.broker.connections, 0)      # it waits before it tries again
        self.host.page(do="ha_retry")
        self.assertEqual(self.host.posted[-1]["ha"]["problem"], "")
        self.assertEqual(self.broker.spool(black)["left"], 990)

    def test_the_password_stays_in_its_own_file(self):
        self.add("Black")
        state = self.connect()
        self.assertNotIn("pässword", json.dumps(state, ensure_ascii=False))
        self.assertNotIn("pässword", self.host.plugin.ledger.backup())
        self.assertNotIn("pässword", (self.storage / "spool_ledger.json").read_text(encoding="utf-8"))
        if os.name == "posix":
            self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.connect(password="")["ha"]["on"])      # an empty field keeps it

    def test_disconnect_takes_everything_away(self):
        self.add("Black")
        self.connect()
        self.assertIn("gone from it", self.host.page(do="ha_off")["text"])
        self.assertEqual((self.broker.kept, self.file.exists()), ({}, False))
        self.add("Red", RED)
        self.assertEqual(self.broker.kept, {})


class Update(Case):
    """The answer of Orca Cloud as OrcaCloudServiceAgent.cpp logs it."""

    def setUp(self):
        super().setUp()
        self.id = self.host.module.PLUGIN_ID
        self.host.storage = str(self.storage.parent / "_subscribed/user" / self.id)
        os.makedirs(self.host.storage)

    def cloud(self, version, *news, plugin=None, end="\n"):
        answer = {"data": [{"id": "another", "name": "Other", "version": "9.9.9", "changelog": []},
                           {"id": plugin or self.id, "name": "Spool Ledger", "version": version, "changelog": [
                               {"id": "1", "plugin_id": plugin or self.id, "version": v, "changelog": text} for v, text in news]}],
                  "not_found": []}
        with open(self.log, "a", encoding="utf-8") as log:
            log.write("[info]\t2026-12-28 16:00:01.000001[Thread 0x1]:" + json.dumps(answer, separators=(",", ":")) + end)

    def update(self, action="refresh"):
        return self.host.page(do=action)["update"]

    def test_a_new_version_is_announced_with_the_notes_since_this_one(self):
        self.assertIsNone(self.update())
        mine = self.host.module.VERSION
        self.cloud("99.10.0", (mine, "Mine"), ("99.9.0", "Ünder"), ("99.10.0", "- **New**\n- Things"), ("0.1.0", "Old"))
        self.assertEqual(self.update("poll"), {"version": "99.10.0", "news": [
            {"version": "99.10.0", "text": "- **New**\n- Things"}, {"version": "99.9.0", "text": "Ünder"}]})
        self.assertIsNone(self.host.page(do="poll"))      # nothing new, so the page is left alone
        self.cloud("99.11.0")                             # Refresh in the Plugins window
        self.assertEqual(self.update("poll"), {"version": "99.11.0", "news": []})
        self.assertEqual(self.host.asked, [])             # it never goes online

    def test_this_version_and_older_ones_are_not(self):
        self.cloud(self.host.module.VERSION)
        self.assertIsNone(self.update())
        self.cloud("0.9.0")
        self.assertIsNone(self.update())

    def test_other_lines_change_nothing(self):
        self.cloud("99.0.0")
        with open(self.log, "a", encoding="utf-8") as log:
            log.write(f'[info]\t2026-12-28 16:00:02.000001[Thread 0x1]:get_plugin_download_url: {{"data":[{{"plugin_id":"{self.id}"}}]}}\n'
                      f"[info]\tcut off {{\"data\":[{{\"id\":\"{self.id}\n[info]\t{{\"data\":[1,\"{self.id}\"]}}\n")
        self.cloud("98.0.0-beta.1")
        self.assertEqual(self.update()["version"], "99.0.0")

    def test_a_line_that_is_still_being_written_is_read_later(self):
        self.cloud("99.0.0", end="")
        self.assertIsNone(self.update())
        with open(self.log, "a", encoding="utf-8") as log:
            log.write("\n")
        self.assertEqual(self.update()["version"], "99.0.0")

    def test_a_line_across_two_reads_and_two_files(self):
        with mock.patch.object(self.host.module, "GCODE_CHUNK", 50):
            self.cloud("99.0.0")
            self.assertEqual(self.update()["version"], "99.0.0")
            os.utime(self.log, (1, 1))
            self.log = self.log.with_suffix(".1")
            self.cloud("99.1.0")
            self.assertEqual(self.update()["version"], "99.1.0")

    def test_a_copy_installed_by_hand_says_nothing(self):
        self.host.storage = str(self.storage)
        self.cloud("99.0.0")
        self.assertIsNone(self.update())


if __name__ == "__main__":
    unittest.main()
