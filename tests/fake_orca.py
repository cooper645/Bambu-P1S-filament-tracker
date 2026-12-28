"""A stand-in for the parts of OrcaSlicer 2.5.5's `orca` module that the plugin uses.

It is written from the C++ bindings and keeps the rules that matter: UI calls are refused on the slicing
thread or under the plugin's lock, and files outside the plugin's storage and its declared permissions are
denied, as Orca's audit hook does off the UI thread. Connecting asks the user once per host. A thread or a plain
socket would ask again, so those count as denied.
"""
import enum
import importlib.util
import json
import os
import pathlib
import sys
import threading
import types

PLUGIN = pathlib.Path(__file__).parent.parent / "spool_ledger_any.py"


class LifecycleEvtCode(enum.Enum):
    Ok, Error, Warn = range(3)


LifecycleEvent = enum.Enum("LifecycleEvent", "GCodeExportFinished SlicingJobComplete PrintJobStarted "
                           "PrintJobFinished SendJobStarted SendJobFinished PrintStateChanged PlateSelected")
Level = enum.Enum("NotificationLevel", "RegularNotificationLevel WarningNotificationLevel")


class Context(types.SimpleNamespace):
    def __init__(self, **values):
        super().__init__(**{**dict(name="", code=LifecycleEvtCode.Ok, msg="", id="", previous_name="", device_id="",
                                   job_id="", source="", index=-1, dirty=False), **values})


ACTIVE = []      # the host whose plugin code is running
WRITES = {"os.rename", "os.remove", "os.mkdir", "os.rmdir"}
READS = {"os.listdir", "os.scandir", "os.walk"}
STDLIB = os.path.realpath(os.path.dirname(os.__file__))


def audit_network(host, event, args):
    if event == "http.client.connect":
        if args[1] not in host.network:
            host.asked.append(args[1])
            if not host.allow_network:
                raise PermissionError("the user said no")
            host.network.add(args[1])
    elif event == "_thread.start_new_thread" or not host.network:
        host.denied.append((event, args))
        raise PermissionError(f"plugin may not {event}")


def audit(event, args):
    if ACTIVE and ACTIVE[-1].thread == threading.get_ident() and event.startswith(("socket.", "http.client.connect", "_thread.start_new")):
        audit_network(ACTIVE[-1], event, args)
    if not ACTIVE or event not in WRITES | READS | {"open"} or not isinstance(args[0], (str, bytes, os.PathLike)):
        return
    host, path = ACTIVE[-1], os.path.realpath(os.fsdecode(args[0]))
    write = event in WRITES or (event == "open" and any(c in (args[1] or "w") for c in "wax+"))
    if (path + os.sep).startswith(host.data_dir + os.sep):
        return
    if any((path + os.sep).startswith(os.path.realpath(p[:-2]) + os.sep) for p in host.permissions.get("fs_readwrite", [])):
        return
    granted = [os.path.realpath(p[:-2]) for p in host.permissions.get("fs_read", [])]
    if not write and any((path + os.sep).startswith(p + os.sep) for p in [*granted, STDLIB]):
        return
    host.denied.append((event, path))
    raise PermissionError(f"plugin may not {event} {path}")


sys.addaudithook(audit)


class Host:
    """One running Orca with the plugin loaded."""

    def __init__(self, storage):
        self.storage = str(storage)
        self.data_dir = os.path.realpath(self.storage.split("orca_plugins")[0])
        self.denied = []
        self.thread = threading.get_ident()
        self.network, self.asked, self.allow_network = set(), [], True
        self.posted, self.notes, self.permissions = [], [], {}
        self.slicing = False
        self.registered = []
        orca = types.ModuleType("orca")
        orca.LifecycleEvent, orca.LifecycleEvtCode = LifecycleEvent, LifecycleEvtCode
        orca.base = type("base", (), {})
        orca.plugin = lambda cls: setattr(self, "package", cls) or cls
        orca.register_capability = self.registered.append
        orca.request_permissions = lambda **kw: self.permissions.update(kw)
        host = self

        class Pages:
            def post_message(self, data):
                host.posted.append(json.loads(json.dumps(data, allow_nan=False)))

        orca.pages = types.SimpleNamespace(PagesPluginCapabilityBase=Pages)
        self.presets, self.colors = ["SUNLU PETG @BBL X1C", "Generic PETG"], "#161616;#F72323"
        bundle = types.SimpleNamespace(
            current_filament_preset_names=self._preset_names,
            full_config_value=lambda key: self.colors if key == "filament_colour" else None,
            filaments=types.SimpleNamespace(preset_names=lambda: self.presets + ["Bambu PLA Basic @BBL X1C"]))
        orca.host = types.SimpleNamespace(
            plugin=types.SimpleNamespace(storage=lambda: self.storage),
            preset_bundle=lambda: bundle,
            ui=types.SimpleNamespace(NotificationLevel=Level, push_notification=self._note))
        sys.modules["orca"] = orca
        spec = importlib.util.spec_from_file_location("spool_ledger_any", PLUGIN)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.package().register_capabilities()
        self.plugin = self.registered[0]()

    def _preset_names(self):
        if self.slicing:
            raise AssertionError("the preset API was used on the slicing thread")
        return self.presets

    def _note(self, level, text, hyper_text="", on_click=None):
        if self.slicing:
            raise AssertionError("orca.host.ui called on the slicing thread: this can deadlock Orca")
        if self.plugin._ledger and self.plugin._ledger.lock._is_owned():
            raise AssertionError("orca.host.ui called while holding the ledger lock")
        self.notes.append((level.name, text, on_click))

    def event(self, event, /, **values):
        self.slicing = event.startswith("GCode")
        ACTIVE.append(self)
        try:
            self.plugin.on_lifecycle_event(LifecycleEvent[event], Context(**values))
        finally:
            ACTIVE.pop()
            self.slicing = False

    def call(self, name):
        ACTIVE.append(self)
        try:
            return getattr(self.plugin, name)()
        finally:
            ACTIVE.pop()

    def page(self, **message):
        self.posted.clear()
        ACTIVE.append(self)
        try:
            self.plugin.on_message(message)
        finally:
            ACTIVE.pop()
        return next((m for m in reversed(self.posted) if m["type"] != "ha"), None)
