# SPDX-FileCopyrightText: 2026 BlenderViz
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""
Lighting toolbar (with material presets), Light Lister and Camera Lister of the 3D Viewport.

A row of one-click buttons in the 3D Viewport header (camera from the view, every light type and
every area light shape), as the lighting toolbars of other DCCs have, and two listers to edit all
the lights or cameras of the scene in one table. The operators are in C++ (`object_add.cc`).
"""

import bpy
from bpy.props import BoolProperty, IntProperty
from bpy.types import Panel, UIList


# Area light shape -> (label, icon).
AREA_SHAPES = (
    ('SQUARE', "Square Light", 'MESH_PLANE'),
    ('RECTANGLE', "Rectangle Light", 'SELECT_SET'),
    ('DISK', "Disk Light", 'MESH_CIRCLE'),
    ('ELLIPSE', "Ellipse Light", 'SURFACE_NCIRCLE'),
    ('CYLINDER', "Cylinder Light", 'MESH_CYLINDER'),
)

LIGHT_TYPES = (
    ('POINT', "Point Light", 'LIGHT_POINT'),
    ('SPOT', "Spot Light", 'LIGHT_SPOT'),
    ('SUN', "Sun Light", 'LIGHT_SUN'),
)

MESH_LIGHT_TYPES = {'MESH', 'CURVE', 'SURFACE', 'FONT', 'META'}


def draw_lighting_buttons(layout, context, show_text=False):
    """The toolbar: camera from view, lights, area shapes, mesh light, listers."""
    layout.operator_context = 'EXEC_REGION_WIN'

    row = layout.row(align=True)
    row.operator("object.camera_add_from_view", text="Camera from View" if show_text else "",
                 icon='VIEW_CAMERA')

    row = layout.row(align=True)
    for type_, label, icon in LIGHT_TYPES:
        props = row.operator("object.light_place", text=label if show_text else "", icon=icon)
        props.type = type_
    if show_text:
        row = layout.row(align=True)
    for shape, label, icon in AREA_SHAPES:
        props = row.operator("object.light_place", text=label if show_text else "", icon=icon)
        props.type = 'AREA'
        props.shape = shape

    row = layout.row(align=True)
    row.operator_context = 'INVOKE_REGION_WIN'
    row.operator("object.dome_light_add", text="Dome Light" if show_text else "", icon='WORLD')

    row = layout.row(align=True)
    row.operator_context = 'EXEC_REGION_WIN'
    row.operator_menu_enum("material.preset_add", "preset",
                           text="Material Preset" if show_text else "", icon='MATERIAL')

    ob = context.active_object
    cob = getattr(ob, "cycles", None) if ob else None
    if cob is not None and ob.type in MESH_LIGHT_TYPES and hasattr(cob, "is_mesh_light"):
        sub = layout.row(align=True)
        sub.prop(cob, "is_mesh_light", text="Mesh Light" if show_text else "", icon='LIGHT_DATA')


def draw_header_toolbar(layout, context):
    if context.mode != 'OBJECT' or not context.screen.show_lighting_toolbar:
        return
    draw_lighting_buttons(layout, context)
    row = layout.row(align=True)
    row.popover(panel="VIEW3D_PT_light_lister", text="", icon='OUTLINER_OB_LIGHT')
    row.popover(panel="VIEW3D_PT_camera_lister", text="", icon='OUTLINER_OB_CAMERA')


# ---------------------------------------------------------------------------
# Listers: the list shows the scene's lights (or cameras); the active row is the active object.
# ---------------------------------------------------------------------------

def _lister_index_get(ob_type):
    def get(scene):
        ob = bpy.context.view_layer.objects.active
        if ob is None or ob.type != ob_type:
            return -1
        return scene.objects.find(ob.name)
    return get


def _lister_index_set(scene, value):
    if not (0 <= value < len(scene.objects)):
        return
    ob = scene.objects[value]
    view_layer = bpy.context.view_layer
    if view_layer.objects.get(ob.name) is None:
        return
    for other in view_layer.objects.selected:
        other.select_set(False)
    if ob.visible_get(view_layer=view_layer):
        ob.select_set(True)
    view_layer.objects.active = ob


def _columns(layout, factors):
    """Split `layout` into columns of the given width fractions (of the whole row)."""
    cols = []
    rest = 1.0
    for f in factors[:-1]:
        split = layout.split(factor=f / rest, align=True)
        cols.append(split.row(align=True))
        layout = split
        rest -= f
    cols.append(layout.row(align=True))
    return cols


LIGHT_COLUMNS = (0.28, 0.36, 0.28, 0.08)
CAMERA_COLUMNS = (0.28, 0.32, 0.22, 0.18)


class _ListerUIList(UIList):
    ob_type = 'LIGHT'

    def filter_items(self, context, data, propname):
        objects = getattr(data, propname)
        flags = [self.bitflag_filter_item if ob.type == self.ob_type else 0 for ob in objects]
        if self.filter_name:
            pattern = self.filter_name.lower()
            flags = [
                f if (f and pattern in ob.name.lower()) else 0
                for f, ob in zip(flags, objects)
            ]
        order = []
        if self.use_filter_sort_alpha:
            order = bpy.types.UI_UL_list.sort_items_by_name(objects, "name")
        return flags, order


class VIEW3D_UL_light_lister(_ListerUIList):
    ob_type = 'LIGHT'

    def draw_item(self, context, layout, _data, ob, _icon, _active_data, _active_propname, _index):
        light = ob.data
        c_name, c_power, c_size, c_shadow = _columns(layout, LIGHT_COLUMNS)
        row = c_name
        row.prop(ob, "hide_viewport", text="", emboss=False)
        row.prop(ob, "hide_render", text="", emboss=False)
        row.label(text="", icon='LIGHT_' + ('AREA' if light.type == 'AREA' else light.type))
        row.prop(ob, "name", text="", emboss=False)

        row = c_power
        if getattr(light, "use_temperature", False):
            row.prop(light, "temperature", text="")
        else:
            row.prop(light, "color", text="")
        row.prop(light, "energy", text="")
        row.prop(light, "exposure", text="")

        row = c_size
        if light.type == 'AREA':
            if light.shape in {'RECTANGLE', 'ELLIPSE'}:
                row.prop(light, "size", text="")
                row.prop(light, "size_y", text="")
            elif light.shape == 'CYLINDER':
                row.prop(light, "size", text="")
                row.prop(light, "shadow_soft_size", text="")
            else:
                row.prop(light, "size", text="")
        elif light.type == 'SUN':
            row.prop(light, "angle", text="")
        elif light.type == 'SPOT':
            row.prop(light, "shadow_soft_size", text="")
            row.prop(light, "spot_size", text="")
        else:
            row.prop(light, "shadow_soft_size", text="")
        c_shadow.alignment = 'CENTER'
        c_shadow.prop(light, "use_shadow", text="")


class VIEW3D_UL_camera_lister(_ListerUIList):
    ob_type = 'CAMERA'

    def draw_item(self, context, layout, _data, ob, _icon, _active_data, _active_propname, _index):
        cam = ob.data
        scene = context.scene
        c_name, c_lens, c_clip, c_dof = _columns(layout, CAMERA_COLUMNS)
        row = c_name
        is_active = scene.camera == ob
        props = row.operator("wm.context_set_id", text="", emboss=False,
                             icon='RADIOBUT_ON' if is_active else 'RADIOBUT_OFF')
        props.data_path = "scene.camera"
        props.value = ob.name
        row.prop(ob, "hide_viewport", text="", emboss=False)
        row.prop(ob, "name", text="", emboss=False)

        row = c_lens
        row.prop(cam, "type", text="")
        if cam.type == 'ORTHO':
            row.prop(cam, "ortho_scale", text="")
        else:
            row.prop(cam, "lens", text="")
        row.prop(cam, "sensor_width", text="")

        row = c_clip
        row.prop(cam, "clip_start", text="")
        row.prop(cam, "clip_end", text="")

        row = c_dof
        row.prop(cam.dof, "use_dof", text="", icon='CAMERA_STEREO', toggle=True)
        sub = row.row(align=True)
        sub.active = cam.dof.use_dof
        sub.prop(cam.dof, "aperture_fstop", text="")


def _environment_node(world):
    if world is None or world.node_tree is None:
        return None, None
    nodes = world.node_tree.nodes
    env = next((n for n in nodes if n.type == 'TEX_ENVIRONMENT'), None)
    bg = next((n for n in nodes if n.type == 'BACKGROUND'), None)
    return env, bg


def draw_dome_settings(layout, context, world):
    """Dome Light settings of a World (the projection is done by the Cycles kernel)."""
    layout.use_property_split = True
    layout.use_property_decorate = False
    cworld = getattr(world, "cycles", None) if world else None
    if cworld is None or not hasattr(cworld, "dome_object"):
        layout.label(text="Needs Cycles", icon='INFO')
        return
    dome = cworld.dome_object
    if dome is None:
        col = layout.column()
        col.prop(cworld, "dome_object", text="Dome Object")
        sub = col.row()
        sub.operator_context = 'INVOKE_REGION_WIN'
        sub.operator("object.dome_light_add", text="Add Dome Light", icon='WORLD')
        return

    env, bg = _environment_node(world)
    col = layout.column()
    if env is not None:
        col.template_ID(env, "image", open="image.open")
    if bg is not None:
        col.prop(bg.inputs["Strength"], "default_value", text="Intensity")
    col.prop(cworld, "dome_object", text="Dome Object")
    col.prop(cworld, "dome_projection")
    sub = col.column()
    sub.active = cworld.dome_projection != 'INFINITE'
    sub.prop(dome, "empty_display_size", text="Radius")
    sub = col.column()
    sub.active = cworld.dome_projection == 'GROUND'
    sub.prop(cworld, "dome_ground_height")
    if cworld.dome_projection == 'GROUND':
        has_catcher = any(
            ob.type == 'MESH' and ob.is_shadow_catcher for ob in context.scene.objects
        )
        sub.operator(
            "object.dome_shadow_catcher_add",
            text="Add Shadow Catcher" if not has_catcher else "Add Another Catcher",
            icon='MESH_CIRCLE',
        )
    col.prop(dome, "rotation_euler", index=2, text="Rotation")
    vis = world.cycles_visibility
    col = layout.column(heading="Visible to")
    col.prop(vis, "camera")
    col.prop(vis, "diffuse")
    col.prop(vis, "glossy")
    if context.engine != 'CYCLES':
        layout.label(text="The projection renders in Cycles only", icon='INFO')


class _LightingPanel:
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Lighting"


class VIEW3D_PT_lighting_create(_LightingPanel, Panel):
    bl_label = "Create"

    def draw(self, context):
        layout = self.layout
        if context.mode != 'OBJECT':
            layout.label(text="Object Mode only", icon='INFO')
            return
        col = layout.column(align=True)
        draw_lighting_buttons(col, context, show_text=True)
        layout.prop(context.screen, "show_lighting_toolbar")


class VIEW3D_PT_lighting_dome(_LightingPanel, Panel):
    bl_label = "Dome Light"

    def draw(self, context):
        draw_dome_settings(self.layout, context, context.scene.world)


def _draw_lister_header(layout, labels, factors):
    box = layout.row()
    box.separator(factor=0.5)
    for col, text in zip(_columns(box, factors), labels):
        col.label(text=text)


class VIEW3D_PT_light_lister(_LightingPanel, Panel):
    bl_label = "Light Lister"
    bl_ui_units_x = 40

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        if self.is_popover:
            layout.label(text="Light Lister", icon='OUTLINER_OB_LIGHT')
        _draw_lister_header(
            layout, ("Name", "Color / Power / Exposure", "Size / Radius / Spot", "Shadow"), LIGHT_COLUMNS)
        layout.template_list(
            "VIEW3D_UL_light_lister", "", scene, "objects", scene, "light_lister_index",
            rows=8,
        )
        lights = [ob for ob in scene.objects if ob.type == 'LIGHT']
        row = layout.row()
        row.label(text="{:d} lights".format(len(lights)))
        row.operator("object.select_by_type", text="Select All").type = 'LIGHT'


class VIEW3D_PT_camera_lister(_LightingPanel, Panel):
    bl_label = "Camera Lister"
    bl_ui_units_x = 36

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        if self.is_popover:
            layout.label(text="Camera Lister", icon='OUTLINER_OB_CAMERA')
        _draw_lister_header(
            layout, ("Active / Name", "Type / Lens / Sensor", "Clip Start / End", "DOF / F-Stop"),
            CAMERA_COLUMNS)
        layout.template_list(
            "VIEW3D_UL_camera_lister", "", scene, "objects", scene, "camera_lister_index",
            rows=6,
        )
        row = layout.row()
        row.operator("object.camera_add_from_view", icon='VIEW_CAMERA')
        ob = context.active_object
        sub = row.row()
        sub.enabled = ob is not None and ob.type == 'CAMERA'
        sub.operator("view3d.object_as_camera", text="Look Through", icon='HIDE_OFF')


classes = (
    VIEW3D_UL_light_lister,
    VIEW3D_UL_camera_lister,
    VIEW3D_PT_lighting_create,
    VIEW3D_PT_lighting_dome,
    VIEW3D_PT_light_lister,
    VIEW3D_PT_camera_lister,
)


def register_props():
    """Called from `bl_ui.register()` (the classes are registered there)."""
    bpy.types.Screen.show_lighting_toolbar = BoolProperty(
        name="Lighting Toolbar",
        description="Show the camera and light buttons in the 3D Viewport header",
        default=True,
    )
    bpy.types.Scene.light_lister_index = IntProperty(
        name="Active Light", options={'SKIP_SAVE'},
        get=_lister_index_get('LIGHT'), set=_lister_index_set,
    )
    bpy.types.Scene.camera_lister_index = IntProperty(
        name="Active Camera", options={'SKIP_SAVE'},
        get=_lister_index_get('CAMERA'), set=_lister_index_set,
    )


if __name__ == "__main__":  # only for live edit.
    for cls in classes:
        bpy.utils.register_class(cls)
