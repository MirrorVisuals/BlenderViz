# SPDX-FileCopyrightText: 2026 Mirror Visuals
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""File > Import / Export > 3D Studio (.3ds), and drag and drop into the 3D Viewport."""

import json
import os
import time
import traceback
from pathlib import Path

import bpy
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, StringProperty
from bpy.types import Operator
from bpy_extras.io_utils import ExportHelper, ImportHelper

UNITS = (
    ('METERS', "Meters", "One unit in the file is a meter"),
    ('CENTIMETERS', "Centimeters", "One unit in the file is a centimeter"),
    ('MILLIMETERS', "Millimeters", "One unit in the file is a millimeter"),
    ('INCHES', "Inches", "One unit in the file is an inch. Some programs take every 3DS file to be in inches"),
    ('FEET', "Feet", "One unit in the file is a foot"),
)


def _options_file(name) -> str:
    return os.path.join(bpy.utils.user_resource("CONFIG"), name)


class Remember:
    """Keep the options of the last import or export between sessions."""

    def load_options(self):
        try:
            with open(_options_file(self.options_name), encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        for key in self.remembered:
            if key in data:
                try:
                    setattr(self, key, data[key])
                except (TypeError, ValueError, AttributeError):
                    pass

    def save_options(self):
        try:
            path = _options_file(self.options_name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({key: getattr(self, key) for key in self.remembered}, fh, indent=1)
        except OSError:
            pass

    def invoke(self, context, event):
        self.load_options()
        return super().invoke(context, event)

    def draw_units(self, context, layout):
        col = layout.column(heading="Units")
        col.prop(self, "units")
        col.prop(self, "scene_units")
        length = context.scene.unit_settings.scale_length
        if self.scene_units and abs(length - 1.0) > 1e-9:
            col.label(text=f"Scene: 1 unit = {length:g} m", icon='INFO')


class VIZ_OT_import_3ds(Remember, Operator, ImportHelper):
    """Import a 3D Studio file (.3ds)"""

    bl_idname = "import_scene.viz_3ds"
    bl_label = "Import 3DS"
    bl_options = {'UNDO', 'PRESET'}

    options_name = "3ds_import.json"
    remembered = ("units", "scene_units", "weld", "hierarchy", "import_cameras", "import_lights", "import_hidden")

    filename_ext = ".3ds"
    filter_glob: StringProperty(default="*.3ds", options={'HIDDEN'})
    files: CollectionProperty(type=bpy.types.OperatorFileListElement, options={'HIDDEN', 'SKIP_SAVE'})
    directory: StringProperty(subtype='DIR_PATH', options={'HIDDEN', 'SKIP_SAVE'})

    units: EnumProperty(
        name="File Units",
        description="What one unit in the file means (the format does not say)",
        items=UNITS, default='METERS',
    )
    scene_units: BoolProperty(
        name="Match Scene Units",
        description="Follow the scene's Unit Scale, so the model keeps its size when one Blender "
        "unit is, for example, a millimeter",
        default=True,
    )
    weld: BoolProperty(
        name="Merge Vertices",
        description="Join vertices in the same place. The format splits them along UV seams, which "
        "breaks smooth shading and editing. UVs are kept",
        default=True,
    )
    hierarchy: BoolProperty(
        name="Hierarchy", description="Keep the parents of the objects, with dummies as empties",
        default=True,
    )
    import_cameras: BoolProperty(name="Cameras", description="Import cameras", default=True)
    import_lights: BoolProperty(name="Lights", description="Import lights", default=True)
    import_hidden: BoolProperty(
        name="Hidden Objects", description="Also import hidden objects (they stay hidden)", default=True,
    )

    def invoke(self, context, event):
        if self.directory and self.files:  # Dropped files: only ask for the options.
            self.load_options()
            return context.window_manager.invoke_props_dialog(self, confirm_text="Import")
        return super().invoke(context, event)

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        self.draw_units(context, layout)
        col = layout.column(heading="Geometry")
        col.prop(self, "weld")
        col.prop(self, "hierarchy")
        col = layout.column(heading="Include")
        col.prop(self, "import_cameras")
        col.prop(self, "import_lights")
        col.prop(self, "import_hidden")

    def execute(self, context):
        from .importer import Settings, import_3ds

        if self.files and self.directory:
            paths = [Path(self.directory) / f.name for f in self.files if f.name]
        else:
            paths = [Path(self.filepath)] if self.filepath else []
        paths = [p for p in paths if p.suffix.lower() == ".3ds" and p.is_file()]
        if not paths:
            self.report({'ERROR'}, "No 3DS file selected")
            return {'CANCELLED'}
        self.save_options()
        settings = Settings(units=self.units, scene_units=self.scene_units, weld=self.weld, hierarchy=self.hierarchy,
                            cameras=self.import_cameras, lights=self.import_lights, hidden=self.import_hidden)
        if context.mode != 'OBJECT' and bpy.ops.object.mode_set.poll():
            bpy.ops.object.mode_set(mode='OBJECT')
        done = 0
        for path in paths:
            started = time.perf_counter()
            try:
                res = import_3ds(context, str(path), settings)
            except Exception as ex:
                if not isinstance(ex, (OSError, ValueError)):
                    traceback.print_exc()
                self.report({'ERROR'}, f"{path.name}: could not be read ({ex})")
                continue
            done += 1
            for text in res["warnings"][:5]:
                self.report({'WARNING'}, text)
            self.report({'INFO'}, "{}: {} objects, {} triangles, {} materials, {:.4g} m across, in {:.1f}s".format(
                path.name, res["objects"], res["triangles"], res["materials"], res["size"],
                time.perf_counter() - started))
        return {'FINISHED'} if done else {'CANCELLED'}


class VIZ_OT_export_3ds(Remember, Operator, ExportHelper):
    """Export to a 3D Studio file (.3ds)"""

    bl_idname = "export_scene.viz_3ds"
    bl_label = "Export 3DS"
    bl_options = {'PRESET'}

    options_name = "3ds_export.json"
    remembered = ("units", "scene_units", "apply_modifiers", "hierarchy", "export_cameras", "export_lights",
                  "copy_textures", "short_names")

    filename_ext = ".3ds"
    filter_glob: StringProperty(default="*.3ds", options={'HIDDEN'})

    units: EnumProperty(
        name="File Units", description="What one unit in the file means",
        items=UNITS, default='METERS',
    )
    scene_units: BoolProperty(
        name="Match Scene Units",
        description="Follow the scene's Unit Scale, so the model keeps its size when one Blender "
        "unit is, for example, a millimeter",
        default=True,
    )
    use_selection: BoolProperty(
        name="Selected Only", description="Export the selected objects only", default=False, options={'SKIP_SAVE'},
    )
    apply_modifiers: BoolProperty(
        name="Apply Modifiers", description="Export the objects as their modifiers show them", default=True,
    )
    hierarchy: BoolProperty(
        name="Hierarchy", description="Write the parents of the objects, with empties as dummies", default=True,
    )
    export_cameras: BoolProperty(name="Cameras", description="Export cameras", default=True)
    export_lights: BoolProperty(name="Lights", description="Export point, spot and area lights", default=True)
    copy_textures: BoolProperty(
        name="Copy Textures", description="Copy the textures next to the file, where other programs look for them",
        default=True,
    )
    short_names: BoolProperty(
        name="Short Names",
        description="Keep to the lengths of the format: 10 characters for objects, 16 for materials and "
        "8 for texture files. Off keeps long names, which some programs cannot read",
        default=True,
    )

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        self.draw_units(context, layout)
        col = layout.column(heading="Include")
        col.prop(self, "use_selection")
        col.prop(self, "export_cameras")
        col.prop(self, "export_lights")
        col = layout.column(heading="Geometry")
        col.prop(self, "apply_modifiers")
        col.prop(self, "hierarchy")
        col = layout.column(heading="Files")
        col.prop(self, "copy_textures")
        col.prop(self, "short_names")

    def execute(self, context):
        from .exporter import Settings, export_3ds

        self.save_options()
        settings = Settings(units=self.units, scene_units=self.scene_units, selected=self.use_selection,
                            modifiers=self.apply_modifiers, hierarchy=self.hierarchy, cameras=self.export_cameras,
                            lights=self.export_lights, textures=self.copy_textures, short_names=self.short_names)
        mode = context.object.mode if context.object else 'OBJECT'
        if context.mode != 'OBJECT' and bpy.ops.object.mode_set.poll():
            bpy.ops.object.mode_set(mode='OBJECT')
        started = time.perf_counter()
        try:
            res = export_3ds(context, self.filepath, settings)
        except Exception as ex:
            if not isinstance(ex, (OSError, ValueError)):
                traceback.print_exc()
            text = f"{ex.strerror}: {self.filepath}" if isinstance(ex, OSError) and ex.strerror else str(ex)
            self.report({'ERROR'}, f"Could not export ({text})")
            return {'CANCELLED'}
        finally:
            if mode != 'OBJECT' and context.mode == 'OBJECT':
                bpy.ops.object.mode_set(mode=mode)
        for text in res["warnings"][:5]:
            self.report({'WARNING'}, text)
        self.report({'INFO'}, "{}: {} objects, {} triangles, {} materials in {:.1f}s".format(
            os.path.basename(self.filepath), res["objects"], res["triangles"], res["materials"],
            time.perf_counter() - started))
        return {'FINISHED'}


class VIZ_FH_3ds(bpy.types.FileHandler):
    bl_idname = "VIZ_FH_3ds"
    bl_label = "3D Studio"
    bl_import_operator = "import_scene.viz_3ds"
    bl_file_extensions = ".3ds"

    @classmethod
    def poll_drop(cls, context):
        return context.area is not None and context.area.type == 'VIEW_3D'


def menu_func_import(self, context):
    self.layout.operator(VIZ_OT_import_3ds.bl_idname, text="3D Studio (.3ds)")


def menu_func_export(self, context):
    self.layout.operator(VIZ_OT_export_3ds.bl_idname, text="3D Studio (.3ds)")


classes = (
    VIZ_OT_import_3ds,
    VIZ_OT_export_3ds,
    VIZ_FH_3ds,
)
