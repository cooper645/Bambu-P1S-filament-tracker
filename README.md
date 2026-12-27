# Spool Ledger

An OrcaSlicer plugin that tracks how much filament is left on each spool. It adds a **Spools** tab.

- Deducts the sliced weight, purge included, when a print is sent. Undo it, or charge only part of it.
- Tracks every spool separately, so two colours of one preset have their own totals.
- Handles prints that use several AMS slots.
- Warns after slicing when a spool is too low for the plate.
- Imports the balances from a Filament Inventory JSON export. That plugin does not need to be installed.
- Stores everything on your computer and makes no network requests.

Needs OrcaSlicer 2.5.0 or later. Written for a Bambu Lab P1S with an AMS.

**Status: not yet tried on a real printer.** It has been checked against the OrcaSlicer 2.5.5 source and a simulated Orca, not inside the app.

## Install

1. Download `spool_ledger_any.py`.
2. In OrcaSlicer, open **Plugins > Browse plugins > Install local plugin** and pick the file.
3. Activate it and accept the permission request. It asks to read two temp folders, where Orca writes the job it is about to send.
4. Open the **Spools** tab. Add your spools, or use **Import**.

You can keep or remove Filament Inventory. The two plugins do not affect each other.

## Matching spools

A filament in a print goes to the spool with the same preset and colour as in Orca's filament list.

- If several spools match, the one marked as loaded in the AMS is used.
- If that still leaves more than one, or none, nothing is deducted until you choose the spool in the tab. A choice for a new colour is remembered.

**The AMS slot you pick in Orca's send dialog is not visible to plugins.** If you map a filament to a different spool there, choose that spool under *Last sliced plate* before sending, or change it under *Prints* afterwards.

## Good to know

- "Sent" is when the weight is deducted. If Orca then sees the print fail or stop, you get a notification with an undo. If Orca was closed at the time, undo it under *Prints*.
- Files saved to the printer without printing are listed but not deducted. Press **Deduct** if you print one.
- Prints started from the printer's own files have no weight in Orca. Enter them with **Log use**.
- **Set weight** replaces the balance, and earlier prints no longer change it.

## First test on a real printer

1. Slice a small one-colour print. *Last sliced plate* should show the same grams as Orca.
2. Send it. The spool should go down by that amount within seconds.
3. Press **Undo**, then **Deduct**.
4. Send a two-colour print and check both spools.
5. Stop a print from the printer while Orca is open. The undo notification should appear.
6. Set a spool to 1 g and slice. The low warning should appear.

If something is off, Orca's log folder (**Help > Show Configuration Folder**, then `log`) has the plugin's errors.

## Development

```
python3 -m unittest discover -s tests
```

`tests/fake_orca.py` stands in for Orca's `orca` module. Bump `version` in the header of `spool_ledger_any.py` for each release. Keep the filename: Orca uses it to find the saved data, and `any` marks a build for every system.
