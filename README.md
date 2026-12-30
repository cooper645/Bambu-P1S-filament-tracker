# 🧵 Spool Ledger

**Know how much filament is left on every spool.** Spool Ledger is a free plugin for OrcaSlicer, made to be simple enough for anyone to pick up and use. Each time you send a print, it takes the filament that print needs off the right spool.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/spools-tab-dark.png">
  <img alt="The Spools tab, with the loaded spools, the ones in stock and the latest prints" src="docs/spools-tab.png">
</picture>

You need [OrcaSlicer](https://github.com/OrcaSlicer/OrcaSlicer) 2.5.0 or newer. It's made for Bambu Lab printers. See [which ones it works with](#works-with). You don't need a scale.

## Works with

**Confirmed on a real printer**

| Printer | AMS | Computer |
|---|---|---|
| Bambu Lab P1S | One AMS (first generation) | Mac |

**Should work, not confirmed yet**

| What | Why it should work |
|---|---|
| Bambu Lab P1P, P2S, X1, X1 Carbon, X1E, X2D, A1, A1 mini, A2L, H2S, H2D, H2D Pro and H2C | OrcaSlicer 2.5 sends prints to them the same way as to the P1S. A two-colour print sliced for each one gave the right weights. |
| Two to four AMS units | Orca reports each unit and slot. This was tested with simulated printer data. |
| AMS 2 Pro, AMS HT, AMS lite and the external spool | Orca lists their slots the same way. The AMS lite of the A2L is the least certain, because Orca handles it separately. |
| Windows and Linux | The plugin has no Mac-only parts. The tab was opened in OrcaSlicer on Linux, but no print was sent from it. |

**Can't count prints on its own**

- **Printers of other brands.** OrcaSlicer 2.5 normally doesn't tell plugins when it sends them a print. The same goes for a Bambu Lab printer set to **Use 3rd-party print host**. You can still take the weight off by hand with **Log use**.
- **Prints that OrcaSlicer didn't send**, such as those started on the printer, in Bambu Studio or in the Bambu Handy app.

Does it work on yours? [Tell us in a short form](https://github.com/cooper645/spool-ledger/issues/new?template=works.yml), so it can move to the confirmed list. Doesn't it, or is your printer missing here? [Ask for it to be added](https://github.com/cooper645/spool-ledger/issues/new?template=printer.yml). That form asks for what we need to know, but we can't promise that every printer can be added. For both you need a free GitHub account, and anyone can read your answers.

## Set it up

You do this once.

1. **Find it.** In OrcaSlicer, sign in to Orca Cloud, which is free. Open **File > Plugins** and press **Install plugin**. The Plugin Hub opens in your browser.
2. **Subscribe.** Search for **Spool Ledger**, open it and press **Subscribe**.
3. **Switch it on.** Back in OrcaSlicer, press **Refresh**, tick **Activate** next to Spool Ledger, and accept the permission request. It lets the plugin read the print files Orca prepares.
4. **Open the new Spools tab.** It takes you through three short steps: let Orca share your AMS, connect your printer, and track your spools. If a spool isn't full, type how many grams are left. A guess is fine.

![The three steps in the Spools tab](docs/first-start.png)

When the top of the tab says **Tracking is on**, you're done. More spools on a shelf? **Add several spools** puts them all in on one page.

**Without an Orca Cloud account:** open [spool_ledger_any.py](spool_ledger_any.py) and press the download button at the top right of the file. Then open **File > Plugins**, press the arrow next to **Install plugin**, choose **Install local plugin** and pick the file. You then have to update it by hand.

## Use it

Slice and print as you always do. The weight comes off when you send the print, including the filament wasted on colour changes.

After slicing, the line at the top of the tab says whether you have enough. If a spool is too low, Orca warns you before you print.

### When you change a spool

| What you did | What to press |
|---|---|
| Loaded a different filament or colour | **Track it** next to the slot. If you already track that spool, it is usually recognised. If not, press **It was in stock** and pick it. |
| Loaded a new roll of the same filament and colour | **Edit** under the slot, then **Add a roll**, and tick **Put it in A1 now** |
| Bought a spare of a filament you already have | **Edit** next to it, then **Add a roll**. Say how many you bought. A new one takes over when the first is empty or finished. |
| Loaded a spool you have in stock | **Move to AMS** next to it, then the slot |
| Took a spool out | **Move to stock** under its slot |
| Finished a spool | **Edit**, then **Spool is finished** |

If the slot shows as empty, set its filament on the Device page first. Printers can't recognise most other brands on their own.

The two **Move** buttons only change Spool Ledger, not the printer. If you load a different filament, set it on the Device page too. Until you do, the slot shows what the printer still says.

If you **Edit** a spool's name or colour, its past prints show the change too. If it's really another spool, press **Add as another spool** while you edit. The old one then keeps its name, weight and prints.

A spool in stock keeps its weight. To add a spool you haven't loaded yet, press **Add spool**. For a whole shelf, press **Add several** there: one row for each filament and colour, and one button to add them all.

Rolls of the same filament and colour share one line in the list. Press it to see each roll. They are called spool 1, spool 2 and so on, so you don't have to number the names yourself.

**Sort by** puts the list in order of name, colour, type or what is running out first. Once you have eight or more filaments in stock, **Find a spool** appears next to it. You can type part of a name, a material or a colour, such as "olive".

### When a print goes wrong

Find it under **Prints** and press its line to open it. Then:

| What happened | What to press |
|---|---|
| It never started | **Undo**. The filament goes back on the spools. |
| It failed or you stopped it | Usually nothing. Each colour is charged only what it had used by the layer it stopped on, purge included. |
| The tab says it doesn't know where it stopped | **Where did it stop?**, and enter the layer or the percentage from the printer |
| The layer it found is wrong | **Change where it stopped** |
| It came off the wrong spool | **Wrong spool?**, and pick the right one. If several colours in your Orca project were printed from that spool, you can also move just one of them. |
| You pressed Undo by mistake | **Deduct again** |

### When it asks you something

If a print's colour doesn't clearly match one of your spools, nothing is taken off yet. The tab asks, for example, "Was this SUNLU PETG your Yellow PETG?" Press **Yes, use it**, or pick another spool.

If the spool is another colour or preset than the project, it also asks if later prints should use it again. Choose **No, it was just for this print** if you only swapped this once. To change that later, press **Wrong spool?** on that print.

## See your spools on your phone

This is optional. If you use [Home Assistant](https://www.home-assistant.io), Spool Ledger can show your spools there: grams left, colour, material, and the AMS slot or "In stock". You can look at them in the Home Assistant app, but you only change them in OrcaSlicer.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/home-assistant-dark.png">
  <img alt="A list of spools with their colour, weight and slot in the Home Assistant app" src="docs/home-assistant.png" width="320">
</picture>

1. **In Home Assistant,** install the **Mosquitto broker** app and add the **MQTT** integration, if you don't have them yet.
2. **Make a login.** In that app's **Configuration**, add a username and password under **Logins**, just for Spool Ledger. Then restart the app.
3. **In the Spools tab,** open **Settings and tools** and press **Connect** next to **Home Assistant**. Enter the address of your Home Assistant, such as 192.168.1.20, and that login. OrcaSlicer asks once if the plugin may connect to that address. Press **Yes**.

Your spools are now under **Settings > Devices & services > MQTT**, in a device called **Spool Ledger**. For the list in the picture, add a **Markdown** card to a dashboard and paste this. New spools show up in it by themselves.

```
| | Spool | Left | Where |
|---|:---|---:|:---|
{%- for s in state_attr('sensor.spool_ledger_filament_left', 'spools') | default([], true) | sort(attribute='place') %}
| {% if s.shade == 'Black' %}⚫{% elif s.shade == 'White' %}⚪{% else %}<font color="{{ s.color or 'grey' }}">⬤</font>{% endif %} | {{ s.name }} | {{ s.left | round }}&nbsp;g | {{ s.place | replace(' ', '&nbsp;') }} |
{%- endfor %}
```

For a message on your phone, make an automation that starts when **Spool Ledger Running low** goes up. That sensor counts the spools below your limit, and its `spools` attribute names them.

- **When it updates:** each time a weight, a spool or a slot changes in OrcaSlicer. With your computer off you see the last figures, and **Last change** says how old they are.
- **Away from home:** this works if you can already open your Home Assistant from outside.
- **After an update of the plugin,** OrcaSlicer may ask again if it may connect.
- **If Home Assistant can't be reached,** tracking goes on, and the new figures are sent later. OrcaSlicer can pause for a moment while the plugin tries.
- **More than one computer:** connect only one of them. Home Assistant shows the spools of the copy that connected last.

**Disconnect** removes the spools from Home Assistant again.

## Questions

**I have more than one AMS.**
They're all shown: two side by side, and the third and fourth below them. The slots have the names Orca uses, so B2 is the second slot of your second AMS. An AMS HT and a filament on the external holder get their own box. This has only been tested with simulated printer data, so please [say so](https://github.com/cooper645/spool-ledger/issues) if something looks wrong.

**Can I switch between light and dark?**
Yes, under **Settings and tools > Appearance**. **System** matches OrcaSlicer, which on a Mac follows the Mac's own setting.

**My AMS doesn't show up.**
The tab tells you why. The most common reason is an Orca setting: open **Help > Troubleshoot Center** and set **Log level** to **info**. The list appears a few seconds later.

**A weight looks wrong.**
Press **Edit** and enter the right one. Earlier prints no longer change it after that.

**How do I find out what is left on a used spool?**
Weigh it on a kitchen scale and subtract the weight of the empty spool. You can enter the empty weight once under **Edit > Details**, and the plugin then does the sum for you.

**I started a print from the printer's own screen.**
Orca doesn't tell the plugin about those. Add the weight under **Settings and tools > Log use**.

**I picked a different AMS slot while sending the print.**
Plugins can't see that choice. Press **Wrong spool?** on that print and pick the spool you used. It asks if that was just for this print.

**I have two identical spools.**
Orca can't tell them apart. Prints use the one you used last until it is empty, then the other one takes over. To switch sooner, press **Move to AMS** next to the other one. Without an AMS, press **Use this one**.

**How do I back up my spools, or move to another computer?**
Press **Settings and tools > Save a backup**. Orca asks whether the plugin may write that one file, so press **Yes**. The file goes to your Downloads folder. On the other computer, press **Restore** and choose it. Do the same if you installed the file by hand and now want the copy from the Plugin Hub, because Orca keeps their data apart. A backup replaces the spools and prints that are there, after showing you what is in it, and you can undo that until you close Orca.

**I installed it a second way and see old spools.**
OrcaSlicer keeps the spools of the Plugin Hub copy and of a copy installed by hand apart, also after you remove one. If the other copy has newer spools, the tab says so and offers to use them. Nothing is replaced until you choose. A normal update keeps your spools.

**How do I update?**
When there is a new version, the top of the tab says so. Press **See what's new** to read what changed. Then open **File > Plugins** in OrcaSlicer, select **Spool Ledger** and press **Update**. OrcaSlicer doesn't let a plugin update itself. If **Activate** isn't ticked afterwards, tick it. Your spools stay as they are.

OrcaSlicer looks for new versions when it starts, and when you press **Refresh** in that window. The message needs you to be signed in to Orca Cloud and subscribed to Spool Ledger, with **Log level** set to **info** as for the AMS. A copy installed by hand doesn't show it.

**Is my data private?**
Yes. Everything is saved on your computer, and the plugin never connects to your printer or to a service on the internet. Only if you connect Home Assistant, your spools go straight to the address you entered. Your prints are not sent. The connection is not encrypted, so use it on your own network. The login is kept unencrypted in a file of its own in OrcaSlicer's data folder, and it is never part of a backup. A backup holds your print names, so think before you share one.

**It still doesn't work.**
[Report a problem](https://github.com/cooper645/spool-ledger/issues/new?template=problem.yml) and say what the top of the tab says. Please don't attach Orca's log files or a backup, because they can hold details about your printer and prints.

## Support

Spool Ledger is free. If it saves you a failed print, you can [buy me a coffee](https://buymeacoffee.com/cooper645).

## How it works inside

- **Weights** come from the print file Orca writes to its temporary folder just before sending. The low-spool check reads the sliced G-code.
- **Spools** are matched by filament preset and colour. A slightly different shade still counts if only one spool fits. A spool added from the AMS gets its preset from the first print that fits.
- **The AMS list** comes from Orca's own log, because OrcaSlicer 2.5 has no way for a plugin to ask for it. The plugin uses only the slot, material and colour. If an Orca update changes the log, the list goes away, the tab offers the filaments of your open project instead, and tracking keeps working.
- **Stopped prints** are worked out from the G-code in the print file. When you send a print, the plugin adds up each filament layer by layer, the way Orca does, and uses the result only if it matches Orca's own totals. The layer the print stopped on comes from Orca's log, and the plugin counts half of that layer. This works for the last 10 prints, one plate at a time. Otherwise a percentage takes the same share off every colour.
- **Updates** are read from Orca's log too. Orca asks Orca Cloud for your plugins when it starts and logs the answer, change notes included. The plugin doesn't go online for it.
- **Home Assistant** gets the figures over MQTT, with its usual discovery messages. The broker keeps them, so they survive a restart of Home Assistant. The plugin only connects when a figure changed.
- **"Sent" is not "finished".** If a print stops while Orca is closed, it is corrected when Orca next connects to the printer, if the printer still reports it. Files stored on the printer without printing are listed but not taken off.

**Tested so far:** two-filament tracking, choosing a spool, undo, swapping a spool and a stopped two-colour print on a P1S with a Mac. So were the low-spool warning, backup and restore. The stopped print was found on the layer the printer showed, and each colour was charged within 0.02 g of what a repeat of that slice says. The grams per colour were checked against prints sliced by OrcaSlicer 2.5.3. Moving spools with the buttons and more than one AMS have only been tested against a simulated Orca. The Home Assistant connection was tested with OrcaSlicer 2.5.3 on Linux, Mosquitto 2.1 and Home Assistant 2026.12.

## Development

```
python3 -m unittest discover -s tests
```

`tests/fake_orca.py` stands in for Orca's `orca` module. Keep the filename: Orca uses it to find the saved data, and `any` marks a build for every system.

### Releasing

1. Raise the version in `spool_ledger_any.py`, in the header and in `VERSION`, and merge that to `main`.
2. Publish a GitHub release from `main` with the same version as its tag, such as `v1.0.0`. Its notes become the changelog.

`publish-orcacloud.yml` then runs the tests and sends the file to Orca Cloud. The version has to be higher than the one there. Pre-releases are not sent. The description and icon are edited on Orca Cloud.

## Licence

[MIT](LICENSE). You can use, change and share the code, as long as you keep the copyright notice.
