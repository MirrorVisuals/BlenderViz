# SPDX-License-Identifier: GPL-3.0-or-later
"""The File > Import > AutoCAD DWG operator."""

from __future__ import annotations

import os
import tempfile
import time
import traceback
from pathlib import Path

import bpy
from bpy.props import (
    BoolProperty,
    CollectionProperty,
    EnumProperty,
    FloatProperty,
    StringProperty,
)
from bpy.types import Operator, Panel
from bpy_extras.io_utils import ImportHelper

from . import oda
from . import settings as saved

UNIT_ITEMS = (
    ("4", "Millimetres", ""),
    ("5", "Centimetres", ""),
    ("6", "Metres", ""),
    ("1", "Inches", ""),
    ("2", "Feet", ""),
    ("14", "Decimetres", ""),
    ("7", "Kilometres", ""),
    ("10", "Yards", ""),
)


class DWG_OT_import(Operator, ImportHelper):
    """Import an AutoCAD DWG (or DXF) drawing"""

    bl_idname = "import_scene.dwg"
    bl_label = "Import AutoCAD DWG"
    bl_options = {"UNDO", "PRESET"}

    filename_ext = ".dwg"
    filter_glob: StringProperty(default="*.dwg;*.dxf", options={"HIDDEN"})

    files: CollectionProperty(type=bpy.types.OperatorFileListElement, options={"HIDDEN", "SKIP_SAVE"})
    directory: StringProperty(subtype="DIR_PATH", options={"HIDDEN", "SKIP_SAVE"})

    # -- geometry ---------------------------------------------------------
    geometry_type: EnumProperty(
        name="Convert To",
        items=(
            ("MESH", "Mesh", "Fast, snappable wireframe. Best for tracing and reference"),
            ("CURVE", "Curve", "Editable Bezier curves. Best for extruding and bevelling"),
        ),
        default="MESH",
    )
    curve_precision: FloatProperty(
        name="Precision",
        description="How closely arcs and splines are followed, in millimetres of the finished result",
        default=0.5, min=0.01, max=100.0, soft_max=10.0,
    )

    # -- content ----------------------------------------------------------
    import_text: BoolProperty(
        name="Text", description="Import TEXT, MTEXT and block attributes as Blender text objects",
        default=True,
    )
    import_dimensions: BoolProperty(
        name="Dimensions", description="Import dimensions and leaders, exploded to their drawn geometry",
        default=True,
    )
    import_hatches: BoolProperty(
        name="Hatches", description="Import hatched regions as filled faces",
        default=True,
    )
    import_points: BoolProperty(
        name="Points", description="Import POINT entities as loose vertices",
        default=False,
    )
    import_paperspace: BoolProperty(
        name="Paper Space Layouts",
        description="Also import sheet layouts (title blocks, viewport frames)",
        default=False,
    )

    # -- blocks -----------------------------------------------------------
    block_mode: EnumProperty(
        name="Blocks",
        items=(
            ("INSTANCE", "Instance", "Each block is built once and reused. Keeps big drawings light"),
            ("EXPLODE", "Explode", "Flatten every block into plain geometry. Heavier but simpler to edit"),
        ),
        default="INSTANCE",
    )
    resolve_xrefs: BoolProperty(
        name="Follow Xrefs",
        description="Load externally referenced drawings found next to this one",
        default=True,
    )

    # -- units ------------------------------------------------------------
    unit_mode: EnumProperty(
        name="Units",
        items=(
            ("AUTO", "From File", "Use the unit declared in the drawing header"),
            ("MANUAL", "Override", "Ignore the file and use the unit chosen below"),
        ),
        default="AUTO",
    )
    manual_unit: EnumProperty(name="Drawing Unit", items=UNIT_ITEMS, default="4")
    global_scale: FloatProperty(
        name="Scale", description="Extra multiplier applied on top of the unit conversion",
        default=1.0, min=1e-6, max=1e6, soft_min=0.001, soft_max=1000.0,
    )
    placement: EnumProperty(
        name="Placement",
        items=(
            ("ORIGINAL", "In Place", (
                "Keep the drawing's own coordinates. Every file lands exactly where CAD "
                "says it is, so repeated imports always line up. Watch for viewport "
                "jitter if the drawing sits a long way from the origin"
            )),
            ("RECENTRE", "Recentre Each", (
                "Move each drawing's own centre to the world origin. Convenient for a "
                "single file, but two files get two different offsets, so they will not "
                "line up with each other"
            )),
            ("SHARED", "Shared Origin", (
                "Work out one offset from the first file and apply it to all of them. "
                "Keeps drawings aligned with each other while still sitting near the "
                "origin. Reuse it later from the collection's dwg_offset property"
            )),
        ),
        default="RECENTRE",
    )

    # -- appearance -------------------------------------------------------
    create_materials: BoolProperty(
        name="Layer Colours", description="Create a material per colour so the drawing reads in solid shading",
        default=True,
    )
    hide_frozen_layers: BoolProperty(
        name="Respect Layer State", description="Hide layers that are off or frozen in the drawing",
        default=True,
    )

    # -- converter --------------------------------------------------------
    dxf_version: EnumProperty(
        name="Via DXF",
        description="Intermediate DXF flavour the converter writes. Drop to 2013 or 2010 for stubborn files",
        items=tuple((v, v.replace("ACAD", "AutoCAD "), "") for v in oda.OUTPUT_VERSIONS),
        default="ACAD2018",
    )
    timeout: FloatProperty(
        name="Timeout",
        description="Seconds to wait for the converter before giving up. Raise it for very large drawings",
        default=300.0, min=10.0, max=3600.0, subtype="TIME_ABSOLUTE",
    )
    audit: BoolProperty(
        name="Audit and Repair",
        description="Let the converter fix errors in the drawing first. Slower, but rescues damaged files",
        default=False,
    )

    def draw(self, context):
        pass  # everything lives in the side panels below

    def invoke(self, context, event):
        """Start with the options of the last import (kept across restarts)."""
        saved.load_options(self)
        # Shown once per session from the menu, so people who only import DXF
        # can dismiss it; a DWG without the converter brings it back anyway.
        # Dropped files skip it here: execute shows it and keeps the files.
        from . import setup
        is_drop = bool(self.directory and self.files)
        if not is_drop and not setup.notice_shown() and not setup.remember_converter(context):
            setup.mark_notice_shown()
            bpy.ops.dwg.converter_setup("INVOKE_DEFAULT", from_menu=True)
            return {"CANCELLED"}
        return super().invoke(context, event)

    # ---------------------------------------------------------------------

    def execute(self, context):
        try:
            import ezdxf  # noqa: F401

            from .importer import Settings
        except ImportError:
            self.report(
                {"ERROR"},
                "The bundled ezdxf library failed to load. Reinstall the extension, "
                "and make sure Blender is allowed to install its wheels.",
            )
            return {"CANCELLED"}

        paths = self._selected_paths()
        if not paths:
            self.report({"ERROR"}, "No file selected.")
            return {"CANCELLED"}

        needs_converter = any(p.suffix.lower() == ".dwg" for p in paths)
        oda_path = saved.get_converter_path(context)
        timeout = self.timeout
        saved.save_options(self)

        if needs_converter and not oda.converter_is_available(oda_path):
            from . import setup
            oda_path = setup.remember_converter(context)
            if not oda_path:
                # Dropped or scripted import: show the setup window, and pick up
                # these files again once the converter is installed.
                if not bpy.app.background:
                    bpy.ops.dwg.converter_setup(
                        "INVOKE_DEFAULT", pending="\n".join(str(p) for p in paths),
                    )
                self.report(
                    {"ERROR"},
                    "ODA File Converter not found. Install it (free) from opendesign.com, "
                    "or set its path in Preferences > File Paths > Applications.",
                )
                return {"CANCELLED"}

        settings = Settings(
            geometry_type=self.geometry_type,
            curve_precision=self.curve_precision,
            import_text=self.import_text,
            import_dimensions=self.import_dimensions,
            import_hatches=self.import_hatches,
            import_points=self.import_points,
            block_mode=self.block_mode,
            resolve_xrefs=self.resolve_xrefs,
            import_paperspace=self.import_paperspace,
            unit_mode=self.unit_mode,
            manual_unit=self.manual_unit,
            global_scale=self.global_scale,
            placement=self.placement,
            create_materials=self.create_materials,
            hide_frozen_layers=self.hide_frozen_layers,
        )

        if self.placement == "RECENTRE" and len(paths) > 1:
            self.report(
                {"WARNING"},
                "Recentre Each gives every drawing its own offset, so these files will "
                "not line up with each other. Use Shared Origin or In Place for that.",
            )

        window_manager = context.window_manager
        window_manager.progress_begin(0, len(paths))
        totals = []
        notes: list[str] = []
        failures: list[str] = []
        try:
            for index, path in enumerate(paths):
                window_manager.progress_update(index)
                try:
                    stats, messages, offset = self._import_one(
                        context, path, settings, oda_path, timeout,
                    )
                except Exception as exc:
                    traceback.print_exc()
                    failures.append(f"{path.name}: {exc}")
                    continue
                # The first file that lands sets the offset the rest inherit.
                if (
                    self.placement == "SHARED"
                    and settings.shared_offset_world is None
                    and offset is not None
                ):
                    settings.shared_offset_world = offset
                    notes.append(
                        "Shared origin offset ({:.3f}, {:.3f}) taken from {:s} and "
                        "applied to the rest.".format(-offset[0], -offset[1], path.name)
                    )
                totals.append((path.name, stats))
                notes.extend(messages)
        finally:
            window_manager.progress_end()

        for note in _dedupe(notes):
            self.report({"INFO"}, note)
        for failure in failures:
            self.report({"ERROR"}, failure)

        if not totals:
            return {"CANCELLED"}

        if len(totals) == 1:
            name, stats = totals[0]
            self.report({"INFO"}, f"{name}: {stats.summary()}")
            _report_skipped(self, stats)
        else:
            objects = sum(s.objects for _, s in totals)
            self.report({"INFO"}, f"Imported {len(totals)} drawings, {objects} objects.")
        return {"FINISHED"}

    # ---------------------------------------------------------------------

    def _selected_paths(self) -> list[Path]:
        paths: list[Path] = []
        if self.files and self.directory:
            for item in self.files:
                if item.name:
                    paths.append(Path(self.directory) / item.name)
        elif self.filepath:
            paths.append(Path(self.filepath))
        return [p for p in paths if p.suffix.lower() in (".dwg", ".dxf") and p.is_file()]

    def _import_one(self, context, path: Path, settings, oda_path: str, timeout: float):
        import ezdxf

        from .importer import DXFImporter

        started = time.perf_counter()

        def load(target: Path):
            """DWG goes through the converter, DXF is read directly."""
            target = Path(target)
            if target.suffix.lower() == ".dxf":
                try:
                    return ezdxf.readfile(str(target))
                except ValueError:
                    with tempfile.TemporaryDirectory(prefix="dxfimp_") as tmp:
                        fixed = _with_decimal_points(target, Path(tmp) / target.name)
                        if fixed is None:
                            raise
                        return ezdxf.readfile(str(fixed))
            with tempfile.TemporaryDirectory(prefix="dwgimp_") as tmp:
                dxf_path = oda.convert_to_dxf(
                    target, tmp,
                    version=self.dxf_version, audit=self.audit,
                    timeout=timeout, executable=oda_path,
                )
                return ezdxf.readfile(str(dxf_path))

        doc = load(path)
        importer = DXFImporter(
            doc, settings, path.stem, source_dir=path.parent, convert_cb=load,
        )
        stats = importer.run(context)
        elapsed = time.perf_counter() - started
        importer.messages.append(f"{path.name} imported in {elapsed:.1f}s.")
        return stats, importer.messages, importer.applied_offset_world


# Group codes whose value is a floating point number.
_FLOAT_CODES = frozenset((*range(10, 60), *range(110, 150), *range(210, 240), *range(460, 470), *range(1010, 1060)))


def _with_decimal_points(source: Path, target: Path) -> Path | None:
    """Some programs write DXF numbers with a decimal comma. Writes a copy of the drawing with points;
    None when there are no such numbers (or the file isn't a text DXF)."""
    lines = source.read_bytes().split(b"\n")
    changed = False
    for i in range(0, len(lines) - 1, 2):
        try:
            code = int(lines[i])
        except ValueError:
            return None
        if code in _FLOAT_CODES and lines[i + 1].count(b",") == 1:
            lines[i + 1] = lines[i + 1].replace(b",", b".")
            changed = True
    if not changed:
        return None
    target.write_bytes(b"\n".join(lines))
    return target


def _dedupe(items):
    seen = set()
    for item in items:
        if item not in seen:
            seen.add(item)
            yield item


def _report_skipped(operator, stats) -> None:
    if not stats.skipped:
        return
    notable = {
        key: value for key, value in stats.skipped.items()
        if key.split(" ")[0] not in ("VIEWPORT", "ATTDEF", "SEQEND", "VERTEX", "POINT")
    }
    if not notable:
        return
    top = sorted(notable.items(), key=lambda kv: -kv[1])[:4]
    detail = ", ".join(f"{count}x {name}" for name, count in top)
    operator.report({"WARNING"}, f"Not imported: {detail}")


# --------------------------------------------------------------------------
# file-browser side panels
# --------------------------------------------------------------------------


class _ImportPanel(Panel):
    bl_space_type = "FILE_BROWSER"
    bl_region_type = "TOOL_PROPS"
    bl_parent_id = "FILE_PT_operator"
    bl_options = {"DEFAULT_CLOSED"}

    @classmethod
    def poll(cls, context):
        operator = context.space_data.active_operator
        return operator and operator.bl_idname == "IMPORT_SCENE_OT_dwg"


class DWG_PT_geometry(_ImportPanel):
    bl_label = "Geometry"
    bl_options = set()

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        operator = context.space_data.active_operator
        layout.prop(operator, "geometry_type", expand=True)
        layout.prop(operator, "curve_precision")
        layout.prop(operator, "block_mode")
        layout.prop(operator, "resolve_xrefs")


class DWG_PT_content(_ImportPanel):
    bl_label = "Include"
    bl_options = set()

    def draw(self, context):
        layout = self.layout
        operator = context.space_data.active_operator
        column = layout.column(heading="Include", align=True)
        column.prop(operator, "import_text")
        column.prop(operator, "import_dimensions")
        column.prop(operator, "import_hatches")
        column.prop(operator, "import_points")
        column.prop(operator, "import_paperspace")


class DWG_PT_transform(_ImportPanel):
    bl_label = "Placement and Units"
    bl_options = set()  # open by default: this silently moves the drawing

    def draw(self, context):
        layout = self.layout
        operator = context.space_data.active_operator

        column = layout.column(align=True)
        column.prop(operator, "placement", expand=True)
        if operator.placement == "RECENTRE":
            column.label(text="Each file gets its own offset", icon="INFO")
        elif operator.placement == "SHARED":
            column.label(text="One offset for every file selected", icon="INFO")

        layout.separator()
        layout.use_property_split = True
        layout.prop(operator, "unit_mode", expand=True)
        row = layout.row()
        row.enabled = operator.unit_mode == "MANUAL"
        row.prop(operator, "manual_unit")
        layout.prop(operator, "global_scale")


class DWG_PT_appearance(_ImportPanel):
    bl_label = "Appearance"

    def draw(self, context):
        layout = self.layout
        operator = context.space_data.active_operator
        layout.prop(operator, "create_materials")
        layout.prop(operator, "hide_frozen_layers")


class DWG_PT_converter(_ImportPanel):
    bl_label = "Converter"

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        operator = context.space_data.active_operator
        if not oda.converter_is_available(saved.get_converter_path(context)):
            box = layout.box()
            box.label(text="ODA File Converter not found", icon="ERROR")
            box.label(text="DWG import needs it. DXF works without.")
            box.operator("dwg.open_converter_download", icon="URL")
        layout.prop(operator, "dxf_version")
        layout.prop(operator, "audit")
        layout.prop(operator, "timeout")


# --------------------------------------------------------------------------
# drag and drop
# --------------------------------------------------------------------------


class DWG_FH_import(bpy.types.FileHandler):
    bl_idname = "DWG_FH_import"
    bl_label = "AutoCAD DWG"
    bl_import_operator = "import_scene.dwg"
    bl_file_extensions = ".dwg;.dxf"

    @classmethod
    def poll_drop(cls, context):
        return context.area and context.area.type == "VIEW_3D"


def menu_func_import(self, context):
    self.layout.operator(DWG_OT_import.bl_idname, text="AutoCAD DWG (.dwg, .dxf)")


classes = (
    DWG_OT_import,
    DWG_PT_geometry,
    DWG_PT_content,
    DWG_PT_transform,
    DWG_PT_appearance,
    DWG_PT_converter,
    DWG_FH_import,
)
