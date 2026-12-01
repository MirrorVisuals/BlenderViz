# SPDX-License-Identifier: GPL-3.0-or-later
"""First-use guidance: get the ODA File Converter installed, then carry on.

DWG is a closed format and the ODA File Converter may not be redistributed, so
every user has to download it once themselves.  The first time they import
without it, a window explains that, links to the download, and continues the
import as soon as the converter is found.
"""

from __future__ import annotations

import os

import bpy
from bpy.props import BoolProperty, StringProperty
from bpy.types import Operator

from . import oda, settings



_notice = {"shown": False}


def notice_shown() -> bool:
    return _notice["shown"]


def mark_notice_shown() -> None:
    _notice["shown"] = True


def remember_converter(context) -> str:
    """Search for the converter; keep it in the preferences when found.

    Returns the path, or "" when it is still missing.
    """
    explicit = settings.get_converter_path(context)
    try:
        found = oda.find_converter(explicit)
    except oda.ODANotFound:
        if not explicit:
            return ""
        # A stale path (converter moved or uninstalled): try the usual places.
        try:
            found = oda.find_converter("")
        except oda.ODANotFound:
            return ""
    settings.set_converter_path(context, found)
    return found


def _continue_import(pending: str) -> None:
    """Re-run the import that was waiting for the converter."""
    if pending:
        paths = [p for p in pending.split("\n") if p]
        directory = os.path.dirname(paths[0])
        bpy.ops.import_scene.dwg(
            "EXEC_DEFAULT",
            directory=directory,
            files=[{"name": os.path.basename(p)} for p in paths],
        )
    else:
        bpy.ops.import_scene.dwg("INVOKE_DEFAULT")


class DWG_OT_converter_setup(Operator):
    """DWG import needs the free ODA File Converter"""

    bl_idname = "dwg.converter_setup"
    bl_label = "ODA File Converter Needed"
    bl_options = {"INTERNAL"}

    #: Files waiting to be imported (newline separated), or empty to open the
    #: file browser once the converter is there.
    pending: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    #: Opened from the import menu (DXF still works without the converter).
    from_menu: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(
            self, width=440, title="ODA File Converter Needed",
            confirm_text="I've Installed It, Continue",
        )

    def draw(self, context):
        layout = self.layout
        column = layout.column(align=True)
        column.label(text="AutoCAD DWG is a closed format. This importer reads it", icon="INFO")
        column.label(text="through the ODA File Converter, a free program from the")
        column.label(text="Open Design Alliance that you install once.")

        layout.separator()
        column = layout.column(align=True)
        column.label(text="1.  Download and install the ODA File Converter:")
        row = column.row()
        row.scale_y = 1.4
        row.operator("dwg.open_converter_download", icon="URL")
        column.separator()
        column.label(text="2.  Press Continue below. The importer finds it by itself.")

        layout.separator()
        row = layout.row()
        row.label(text="Installed it somewhere unusual?")
        row.operator("dwg.locate_converter", text="Locate...", icon="FILEBROWSER").pending = self.pending

        if self.from_menu:
            layout.separator()
            layout.label(text="DXF files import without it: press Escape, then Import again.",
                         icon="FILE")

    def execute(self, context):
        if not remember_converter(context):
            self.report(
                {"WARNING"},
                "ODA File Converter still not found. Finish its installer, or use Locate.",
            )
            # Keep the window up so they can try again.
            bpy.ops.dwg.converter_setup(
                "INVOKE_DEFAULT", pending=self.pending, from_menu=self.from_menu,
            )
            return {"CANCELLED"}
        self.report({"INFO"}, "ODA File Converter found. DWG import is ready.")
        _continue_import(self.pending)
        return {"FINISHED"}


class DWG_OT_locate_converter(Operator):
    """Point to ODAFileConverter.exe by hand"""

    bl_idname = "dwg.locate_converter"
    bl_label = "Use This Converter"
    bl_options = {"INTERNAL"}

    filepath: StringProperty(subtype="FILE_PATH")
    filter_glob: StringProperty(
        default="ODAFileConverter*" if os.name != "nt" else "*.exe", options={"HIDDEN"},
    )
    pending: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    def invoke(self, context, event):
        if os.name == "nt":
            self.filepath = os.path.join(
                os.environ.get("ProgramFiles", r"C:\Program Files"), "ODA", "",
            )
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        path = bpy.path.abspath(self.filepath)
        if not os.path.isfile(path) or "odafileconverter" not in os.path.basename(path).lower():
            self.report({"ERROR"}, "Pick the ODAFileConverter program itself.")
            return {"CANCELLED"}
        settings.set_converter_path(context, path)
        self.report({"INFO"}, f"Using {path}")
        _continue_import(self.pending)
        return {"FINISHED"}


classes = (
    DWG_OT_converter_setup,
    DWG_OT_locate_converter,
)
