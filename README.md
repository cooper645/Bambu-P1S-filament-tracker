# Spool Ledger

An OrcaSlicer plugin that tracks how much filament is left on each spool. It adds a **Spools** tab.

- Lists what is loaded in your AMS. Press **Track all**, and that is the whole setup.
- Deducts the sliced weight, purge included, when a print is sent. Undo it, or charge only part of it.
- Shows at the top of the tab whether tracking works, or the one thing that is missing.
- Tracks every spool separately, so two colours of one preset have their own totals.
- Warns after slicing when a spool is too low for the plate.
- Stores everything on your computer and makes no network requests.

Needs OrcaSlicer 2.5.0 or later. Written for a Bambu Lab P1S with an AMS.

**Status: early.** It has tracked and undone a two-filament print on a P1S from OrcaSlicer on a Mac. Failed prints and the low warning have only been tested against a simulated Orca.

## Install

1. Download `spool_ledger_any.py`.
2. In OrcaSlicer, open **Plugins > Browse plugins > Install local plugin** and pick the file.
3. Activate it and accept the permission request. It asks to read two temp folders, where Orca writes the job it is about to send.
4. Open the **Device** page once so Orca connects to the printer, then open the **Spools** tab.
5. Correct the weight of any spool that is not full and press **Track all**.

After that, just print. When you put in a fresh spool of a filament you already track, press **New spool** next to its slot.

You don't need Filament Inventory. If you want its balances, use **More > Import from Filament Inventory** with its JSON export. Do that before **Track all**, so the same spool is not added twice.

## How it finds the spool

A filament in a print goes to the spool with the same preset and colour as in Orca's filament list. A slightly different shade still counts if only one spool fits.

- A spool added from the AMS has a material and colour. The first print that fits fills in its preset.
- With several identical spools, prints use the last one used until it is empty, then the next. **Use this one** switches.
- If the colour is too different to be sure, nothing is deducted yet. Orca and the tab ask whether it was the closest loaded spool of that material. Press **Yes, use it** once and the answer is remembered.
- If no spool of that material is loaded, the tab asks you to track it, pick a spool or ignore it.

**Plugins can't see the AMS slot you pick in Orca's send dialog.** If you map a filament to a different spool there, press **Wrong spool?** under *Prints* afterwards.

## Where the AMS list comes from

OrcaSlicer 2.5 has no way for a plugin to ask what is in the AMS. Orca does write the slots to its own log each time the printer reports, and the plugin reads the slot, material and colour from there. It keeps nothing else from the log.

- Orca's log level must be "info" or more detailed. If you have used Orca since version 2.0 to 2.3, yours may still be "warning". Set it under **Help > Troubleshoot Center > Log level**.
- If the list can't be shown, the tab says why and keeps checking.
- A slot with no filament set on the Device page shows as empty.
- If an Orca update changes the log, the list goes away and the tab offers the filaments of your open project instead. Tracking keeps working.

## Good to know

- "Sent" is when the weight is deducted. If Orca then sees the print fail or stop, you get a notification with an undo. If Orca was closed at the time, undo it under *Prints*.
- **Undo** puts a print's weight back on its spools. **Deduct again** takes it off once more. The tab shows the grams under the button.
- Files saved to the printer without printing are listed but not deducted. Press **Deduct** if you print one.
- Prints started from the printer's own files have no weight in Orca. Enter them with **More > Log use by hand**.
- Entering a weight under **Edit** replaces the balance, and earlier prints no longer change it.

## First test on a real printer

1. Compare *Loaded in your AMS* with the Device page, then press **Track all**.
2. Slice a small one-colour print. *Last sliced plate* should show the same grams as Orca.
3. Send it. The spool should go down by that amount within seconds.
4. Press **Undo**, then **Deduct again**.
5. Send a two-colour print and check both spools.
6. Stop a print from the printer while Orca is open. The undo notification should appear.
7. Set a spool to 1 g and slice. The low warning should appear.

If something is off, Orca's log folder (**Help > Show Configuration Folder**, then `log`) has the plugin's errors.

## Development

```
python3 -m unittest discover -s tests
```

`tests/fake_orca.py` stands in for Orca's `orca` module. Keep the filename: Orca uses it to find the saved data, and `any` marks a build for every system.

### Releasing

1. Raise `version` in the header of `spool_ledger_any.py` and merge that to `main`.
2. Publish a GitHub release from `main` with the same version as its tag, such as `v0.3.0`. Its notes become the changelog.

`publish-orcacloud.yml` then runs the tests and sends the file to Orca Cloud. The version has to be higher than the one there. Pre-releases are not sent. The description and icon are edited on Orca Cloud.
