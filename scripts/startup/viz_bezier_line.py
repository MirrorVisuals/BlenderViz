# SPDX-License-Identifier: GPL-3.0-or-later
"""
Bezier Line: the user interface of BlenderViz's spline drawing tools.

The tools themselves are C++ operators in `source/blender/editors/curve`:
- `curve.bezier_line_draw` (`editcurve_bezier_line.cc`): click points, as the line tools of other DCCs.
- `curve.bezier_line_freehand`, `_circle`, `_rectangle`, `_ngon`, `_arc`
  (`editcurve_bezier_freehand.cc`, `editcurve_bezier_shapes.cc`).
- In curve Edit Mode: `curve.bezier_line_refine`, `_fillet` (Ctrl+B), `_chamfer`, `_outline`
  (`editcurve_bezier_tools.cc`).
Their settings are `ToolSettings.bezier_line`. This file adds the sidebar panels, the tool options
popover and the menu entries: Add > Curve, the Control Points menu and the context menu.
"""

import bpy


def draw_bezier_line_settings(layout, context):
    """The settings of the Bezier Line panel, also shown by the tools' options popover."""
    cfg = context.tool_settings.bezier_line
    layout.use_property_split = True
    layout.use_property_decorate = False

    col = layout.column(align=True)
    col.prop(cfg, "origin_mode")
    col.prop(cfg, "align_mode")
    col.prop(cfg, "parent_to_surface")

    col = layout.column(align=True)
    col.prop(cfg, "fallback_plane")
    col.prop(cfg, "surface_offset")

    col = layout.column(align=True)
    col.prop(cfg, "continuous")
    col.prop(cfg, "attach_to_active")
    col.prop(cfg, "curve_resolution")

    col = layout.column(heading="Shapes", align=True)
    col.prop(cfg, "shape_corner_radius")
    col.prop(cfg, "rect_from_center")
    col.prop(cfg, "ngon_sides")
    col.prop(cfg, "ngon_inscribed")
    col.prop(cfg, "arc_method")
    col.prop(cfg, "arc_pie")


class VIEW3D_PT_bezier_line(bpy.types.Panel):
    """Bezier Line settings. The tools are in the toolbar (Bezier Line group) and in Add > Curve."""

    bl_label = "Bezier Line"
    bl_idname = "VIEW3D_PT_bezier_line"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Tool"
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT'

    def draw(self, context):
        draw_bezier_line_settings(self.layout, context)


class VIEW3D_PT_bezier_line_tool_settings(bpy.types.Panel):
    """Options of the Bezier Line tools, in the tool settings of the header."""

    bl_label = "Bezier Line Options"
    bl_idname = "VIEW3D_PT_bezier_line_tool_settings"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'HEADER'
    bl_ui_units_x = 14

    def draw(self, context):
        draw_bezier_line_settings(self.layout, context)


def draw_edit_tools(layout):
    # Menus and panels call their items without invoking them; these tools are interactive.
    layout.operator_context = 'INVOKE_REGION_WIN'
    layout.operator("curve.bezier_line_refine", text="Refine", icon='ADD')
    layout.operator("curve.bezier_line_fillet", text="Fillet", icon='SPHERECURVE')
    layout.operator("curve.bezier_line_chamfer", text="Chamfer", icon='LINCURVE')
    layout.operator("curve.bezier_line_outline", text="Outline", icon='MOD_OFFSET')


class VIEW3D_PT_bezier_line_edit(bpy.types.Panel):
    """Edit tools for the splines of a curve in Edit Mode."""

    bl_label = "Bezier Line Edit"
    bl_idname = "VIEW3D_PT_bezier_line_edit"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Tool"

    @classmethod
    def poll(cls, context):
        ob = context.object
        return ob is not None and ob.type == 'CURVE' and ob.mode == 'EDIT'

    def draw(self, context):
        draw_edit_tools(self.layout.column(align=True))


def edit_menu_func(self, context):
    layout = self.layout
    layout.separator()
    draw_edit_tools(layout)


def context_menu_func(self, context):
    ob = context.object
    if ob is None or ob.type != 'CURVE':
        return
    layout = self.layout
    layout.separator()
    draw_edit_tools(layout)


def menu_func(self, context):
    layout = self.layout
    layout.separator()
    layout.operator("curve.bezier_line_draw", text="Bezier Line", icon='IPO_LINEAR')
    layout.operator("curve.bezier_line_freehand", text="Draw Curve (Freehand)", icon='IPO_BEZIER')
    layout.operator("curve.bezier_line_circle", text="Draw Circle", icon='MESH_CIRCLE')
    layout.operator("curve.bezier_line_arc", text="Draw Arc", icon='SPHERECURVE')
    layout.operator("curve.bezier_line_rectangle", text="Draw Rectangle", icon='MESH_PLANE')
    layout.operator("curve.bezier_line_ngon", text="Draw NGon", icon='SEQ_CHROMA_SCOPE')


classes = (
    VIEW3D_PT_bezier_line,
    VIEW3D_PT_bezier_line_edit,
    VIEW3D_PT_bezier_line_tool_settings,
)

MENUS = (
    ("VIEW3D_MT_curve_add", menu_func),
    ("VIEW3D_MT_edit_curve_ctrlpoints", edit_menu_func),
    ("VIEW3D_MT_edit_curve_context_menu", context_menu_func),
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    for name, func in MENUS:
        menu = getattr(bpy.types, name, None)
        if menu is not None:
            menu.append(func)


def unregister():
    for name, func in MENUS:
        menu = getattr(bpy.types, name, None)
        if menu is not None:
            menu.remove(func)
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
