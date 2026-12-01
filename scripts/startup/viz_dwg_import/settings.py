# SPDX-License-Identifier: GPL-3.0-or-later
"""Where the ODA File Converter is, and the import options remembered between sessions.

The converter's path lives in the preferences (File Paths > Applications > ODA File Converter).
Blender forgets operator options when it closes, so the options of the last import are kept in a
small JSON file in the user's config folder and the import window opens with them.
"""

from __future__ import annotations

import json
import os

import bpy
from bpy.types import Operator

from . import oda

DOWNLOAD_URL = oda.DOWNLOAD_URL

#: Import options remembered between sessions.
REMEMBERED = (
    "geometry_type",
    "curve_precision",
    "import_text",
    "import_dimensions",
    "import_hatches",
    "import_points",
    "import_paperspace",
    "block_mode",
    "resolve_xrefs",
    "unit_mode",
    "manual_unit",
    "placement",
    "create_materials",
    "hide_frozen_layers",
    "dxf_version",
    "audit",
    "timeout",
)


def _options_file() -> str:
    return os.path.join(bpy.utils.user_resource("CONFIG"), "dwg_import.json")


def load_options(operator) -> None:
    """Start the import window with the options of the last import."""
    try:
        with open(_options_file(), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return
    for key in REMEMBERED:
        if key in data:
            try:
                setattr(operator, key, data[key])
            except (TypeError, ValueError, AttributeError):
                pass  # an option that changed type or no longer exists


def save_options(operator) -> None:
    data = {}
    for key in REMEMBERED:
        value = getattr(operator, key, None)
        if isinstance(value, (bool, int, float, str)):
            data[key] = value
    try:
        path = _options_file()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1)
    except OSError:
        pass


def _filepaths(context):
    filepaths = context.preferences.filepaths
    return filepaths if hasattr(filepaths, "oda_file_converter") else None


def get_converter_path(context) -> str:
    """The path set in the preferences (may be empty or stale)."""
    filepaths = _filepaths(context)
    return filepaths.oda_file_converter if filepaths else ""


def set_converter_path(context, path: str) -> None:
    filepaths = _filepaths(context)
    if filepaths is None or filepaths.oda_file_converter == path:
        return
    filepaths.oda_file_converter = path
    # Keep it even when the preferences are not saved automatically.
    if not context.preferences.use_preferences_save:
        try:
            bpy.ops.wm.save_userpref()
        except RuntimeError:
            pass


class DWG_OT_detect_converter(Operator):
    bl_idname = "dwg.detect_converter"
    bl_label = "Detect"
    bl_description = "Search the usual install locations for the ODA File Converter"
    bl_options = {"INTERNAL"}

    def execute(self, context):
        try:
            found = oda.find_converter("")
        except oda.ODANotFound as exc:
            self.report({"WARNING"}, str(exc).splitlines()[0])
            return {"CANCELLED"}
        set_converter_path(context, found)
        self.report({"INFO"}, f"Found: {found}")
        return {"FINISHED"}


class DWG_OT_open_download(Operator):
    bl_idname = "dwg.open_converter_download"
    bl_label = "Download ODA File Converter"
    bl_description = "Open the Open Design Alliance download page in your browser"
    bl_options = {"INTERNAL"}

    def execute(self, context):
        bpy.ops.wm.url_open(url=DOWNLOAD_URL)
        return {"FINISHED"}


classes = (
    DWG_OT_detect_converter,
    DWG_OT_open_download,
)
