# SPDX-License-Identifier: GPL-3.0-or-later
"""File > Import > SketchUp (.skp), and drag and drop into the 3D Viewport."""

from __future__ import annotations

import json
import os
import time
import traceback
from pathlib import Path

import bpy
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, FloatProperty, StringProperty
from bpy.types import Operator
from bpy_extras.io_utils import ImportHelper

REMEMBERED = ("units", "scene_units", "triangulate", "import_cameras", "import_hidden", "import_edges", "smooth")


def _options_file() -> str:
    return os.path.join(bpy.utils.user_resource("CONFIG"), "skp_import.json")


def load_options(op) -> None:
    try:
        with open(_options_file(), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return
    for key in REMEMBERED:
        if key in data:
            try:
                setattr(op, key, data[key])
            except (TypeError, ValueError, AttributeError):
                pass


def save_options(op) -> None:
    data = {key: getattr(op, key) for key in REMEMBERED}
    try:
        path = _options_file()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1)
    except OSError:
        pass


class SKP_OT_import(Operator, ImportHelper):
    """Import a SketchUp model (.skp)"""

    bl_idname = "import_scene.sketchup"
    bl_label = "Import SketchUp"
    bl_options = {'UNDO', 'PRESET'}

    filename_ext = ".skp"
    filter_glob: StringProperty(default="*.skp", options={'HIDDEN'})
    files: CollectionProperty(type=bpy.types.OperatorFileListElement, options={'HIDDEN', 'SKIP_SAVE'})
    directory: StringProperty(subtype='DIR_PATH', options={'HIDDEN', 'SKIP_SAVE'})

    units: EnumProperty(
        name="File Units",
        description="What the lengths in the file mean",
        items=(
            ('AUTO', "Automatic", "Real size, from the unit the model is drawn in (recommended)"),
            (None),
            ('METERS', "Meters", "Read the model's lengths as meters"),
            ('CENTIMETERS', "Centimeters", "Read the model's lengths as centimeters"),
            ('MILLIMETERS', "Millimeters", "Read the model's lengths as millimeters"),
            (None),
            ('INCHES', "Inches", "Read the model's lengths as inches"),
            ('FEET', "Feet", "Read the model's lengths as feet"),
            ('YARDS', "Yards", "Read the model's lengths as yards"),
        ),
        default='AUTO',
    )
    scene_units: BoolProperty(
        name="Match Scene Units",
        description="Follow the scene's Unit Scale, so the model keeps its size when one Blender "
        "unit is, for example, a millimeter",
        default=True,
    )
    scale: FloatProperty(
        name="Scale", description="Extra multiplier on top of the file units",
        default=1.0, min=1e-6, max=1e6, soft_min=0.001, soft_max=1000.0,
        options={'HIDDEN', 'SKIP_SAVE'},
    )
    triangulate: BoolProperty(
        name="Triangulate",
        description="Split every face into triangles. Off keeps simple faces as single polygons "
        "(faces with holes are always split)",
        default=True,
    )
    smooth: BoolProperty(
        name="Soft Edges as Smooth",
        description="Shade smooth across SketchUp's soft and smooth edges, crisp along the others",
        default=True,
    )
    import_cameras: BoolProperty(
        name="Scenes as Cameras", description="Make a camera for each SketchUp scene",
        default=True,
    )
    import_hidden: BoolProperty(
        name="Hidden Objects", description="Also import hidden groups and components (they stay hidden)",
        default=True,
    )
    import_edges: BoolProperty(
        name="Loose Edges", description="Also import edges that are not part of a face",
        default=False,
    )

    def invoke(self, context, event):
        load_options(self)
        return super().invoke(context, event)

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        col = layout.column(heading="Units")
        col.prop(self, "units")
        col.prop(self, "scene_units")
        us = context.scene.unit_settings
        if self.scene_units and abs(us.scale_length - 1.0) > 1e-9:
            col.label(text=f"Scene: 1 unit = {us.scale_length:g} m", icon='INFO')
        col = layout.column(heading="Geometry")
        col.prop(self, "triangulate")
        col.prop(self, "smooth")
        col.prop(self, "import_edges")
        col = layout.column(heading="Include")
        col.prop(self, "import_cameras")
        col.prop(self, "import_hidden")

    def _paths(self):
        paths = []
        if self.files and self.directory:
            paths = [Path(self.directory) / f.name for f in self.files if f.name]
        elif self.filepath:
            paths = [Path(self.filepath)]
        return [p for p in paths if p.suffix.lower() == ".skp" and p.is_file()]

    def execute(self, context):
        try:
            import openskp  # noqa: F401
        except ImportError as ex:
            self.report({'ERROR'}, f"The SketchUp file reader could not be loaded ({ex})")
            return {'CANCELLED'}
        from .importer import Settings, import_skp

        paths = self._paths()
        if not paths:
            self.report({'ERROR'}, "No SketchUp file selected")
            return {'CANCELLED'}
        save_options(self)
        settings = Settings(scale=self.scale, units=self.units, scene_units=self.scene_units, triangulate=self.triangulate, cameras=self.import_cameras,
                            hidden=self.import_hidden, edges=self.import_edges, smooth=self.smooth)
        done = 0
        for path in paths:
            started = time.perf_counter()
            try:
                res = import_skp(context, str(path), settings)
            except Exception as ex:
                traceback.print_exc()
                self.report({'ERROR'}, f"{path.name}: could not be read ({ex})")
                continue
            done += 1
            for w in res["warnings"][:5]:
                self.report({'WARNING'}, w)
            self.report({'INFO'}, "{} ({}): {} objects, {} triangles, {} materials, {} cameras in {:.1f}s".format(
                path.name, res["file_units"], res["objects"], res["triangles"], res["materials"], res["cameras"],
                time.perf_counter() - started))
        return {'FINISHED'} if done else {'CANCELLED'}


class SKP_FH_import(bpy.types.FileHandler):
    bl_idname = "SKP_FH_import"
    bl_label = "SketchUp"
    bl_import_operator = "import_scene.sketchup"
    bl_file_extensions = ".skp"

    @classmethod
    def poll_drop(cls, context):
        return context.area is not None and context.area.type == 'VIEW_3D'


def menu_func_import(self, context):
    self.layout.operator(SKP_OT_import.bl_idname, text="SketchUp (.skp)")


classes = (
    SKP_OT_import,
    SKP_FH_import,
)
