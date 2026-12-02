# SPDX-License-Identifier: GPL-2.0-or-later
"""
Scatter - the Scatter tab of the 3D Viewport sidebar.

BlenderViz scatters objects with its Scatter modifier (MOD_scatter.cc): a scatter object holds
the modifier, which places instances of its items over its areas and surfaces. This file is the
front end: create a scatter from the selection, and edit its items, areas, surfaces, distribution,
transform and display in one place, as scatter tools in other DCCs do.

The panel works on the active object when it has a Scatter modifier, otherwise on the last
scatter that was active (so objects can be selected to add them as items or areas).
"""

import bpy
from bpy.props import EnumProperty, PointerProperty, StringProperty
from bpy.types import Operator, Panel, UIList


# ---------------------------------------------------------------------------
# Which scatter
# ---------------------------------------------------------------------------

def scatter_modifier(ob):
    if ob is None or ob.type != 'MESH':
        return None
    active = ob.modifiers.active
    if active is not None and active.type == 'SCATTER':
        return active
    return next((m for m in ob.modifiers if m.type == 'SCATTER'), None)


def current_scatter(context):
    """(object, modifier) being edited, or (None, None)."""
    ob = context.active_object
    mod = scatter_modifier(ob)
    if mod is not None:
        return ob, mod
    pinned = getattr(context.scene, "scatter_target", None)
    mod = scatter_modifier(pinned)
    if mod is not None:
        return pinned, mod
    return None, None


def _remember(scene, ob):
    if scene.scatter_target != ob:
        scene.scatter_target = ob


def _redraw(context):
    for area in context.screen.areas if context.screen else ():
        if area.type in {'VIEW_3D', 'PROPERTIES'}:
            area.tag_redraw()


def _selected_others(context, scatter_ob):
    return [o for o in context.selected_objects if o is not scatter_ob]


# ---------------------------------------------------------------------------
# Operators
# ---------------------------------------------------------------------------

class SCATTER_OT_new(Operator):
    """Make a new scatter: the active mesh becomes its surface and the other selected objects """ \
        """its items"""
    bl_idname = "object.scatter_new"
    bl_label = "New Scatter"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        selected = list(context.selected_objects)
        active = context.active_object if context.active_object in selected else None
        surface = active if active is not None and active.type == 'MESH' else None
        items = [o for o in selected if o is not surface]

        mesh = bpy.data.meshes.new("Scatter")
        ob = bpy.data.objects.new("Scatter", mesh)
        collection = context.collection or context.scene.collection
        collection.objects.link(ob)
        mod = ob.modifiers.new("Scatter", 'SCATTER')
        if surface is not None:
            mod.surface_add(object=surface)
        for item in items:
            mod.item_add(object=item)
        for o in selected:
            o.select_set(False)
        ob.select_set(True)
        context.view_layer.objects.active = ob
        _remember(context.scene, ob)
        if not items:
            self.report({'INFO'}, "Scatter made: add items in the Scatter tab of the sidebar")
        return {'FINISHED'}


class _ScatterOperator:
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return current_scatter(context)[1] is not None


class SCATTER_OT_item_add(_ScatterOperator, Operator):
    """Add the selected objects as items (or an empty item when nothing else is selected)"""
    bl_idname = "scatter.item_add"
    bl_label = "Add Items"

    def execute(self, context):
        ob, mod = current_scatter(context)
        others = _selected_others(context, ob)
        if not others:
            mod.item_add()
        for o in others:
            mod.item_add(object=o)
        _remember(context.scene, ob)
        return {'FINISHED'}


class SCATTER_OT_item_remove(_ScatterOperator, Operator):
    """Remove the active item"""
    bl_idname = "scatter.item_remove"
    bl_label = "Remove Item"

    def execute(self, context):
        _ob, mod = current_scatter(context)
        if not len(mod.scatter_items):
            return {'CANCELLED'}
        mod.item_remove(index=mod.active_item_index)
        return {'FINISHED'}


class SCATTER_OT_item_move(_ScatterOperator, Operator):
    """Move the active item up or down the list"""
    bl_idname = "scatter.item_move"
    bl_label = "Move Item"
    direction: EnumProperty(items=[('UP', "Up", ""), ('DOWN', "Down", "")])

    def execute(self, context):
        _ob, mod = current_scatter(context)
        mod.item_move(index=mod.active_item_index, direction=-1 if self.direction == 'UP' else 1)
        return {'FINISHED'}


class SCATTER_OT_area_add(_ScatterOperator, Operator):
    """Add the selected curves or meshes as areas"""
    bl_idname = "scatter.area_add"
    bl_label = "Add Areas"
    mode: EnumProperty(items=[('INCLUDE', "Include", "Items are placed inside"),
                              ('EXCLUDE', "Exclude", "No items inside")])

    def execute(self, context):
        ob, mod = current_scatter(context)
        others = [o for o in _selected_others(context, ob)
                  if o.type in {'CURVE', 'CURVES', 'MESH'}]
        if not others:
            mod.area_add(mode=self.mode)
        for o in others:
            mod.area_add(object=o, mode=self.mode)
        _remember(context.scene, ob)
        return {'FINISHED'}


class SCATTER_OT_area_remove(_ScatterOperator, Operator):
    """Remove the active area"""
    bl_idname = "scatter.area_remove"
    bl_label = "Remove Area"

    def execute(self, context):
        _ob, mod = current_scatter(context)
        if not len(mod.scatter_areas):
            return {'CANCELLED'}
        mod.area_remove(index=mod.active_area_index)
        return {'FINISHED'}


class SCATTER_OT_area_move(_ScatterOperator, Operator):
    """Move the active area up or down the list"""
    bl_idname = "scatter.area_move"
    bl_label = "Move Area"
    direction: EnumProperty(items=[('UP', "Up", ""), ('DOWN', "Down", "")])

    def execute(self, context):
        _ob, mod = current_scatter(context)
        mod.area_move(index=mod.active_area_index, direction=-1 if self.direction == 'UP' else 1)
        return {'FINISHED'}


class SCATTER_OT_surface_add(_ScatterOperator, Operator):
    """Add the selected meshes as surfaces"""
    bl_idname = "scatter.surface_add"
    bl_label = "Add Surfaces"

    def execute(self, context):
        ob, mod = current_scatter(context)
        others = [o for o in _selected_others(context, ob) if o.type == 'MESH']
        if not others:
            mod.surface_add()
        for o in others:
            mod.surface_add(object=o)
        _remember(context.scene, ob)
        return {'FINISHED'}


class SCATTER_OT_surface_remove(_ScatterOperator, Operator):
    """Remove the active surface"""
    bl_idname = "scatter.surface_remove"
    bl_label = "Remove Surface"

    def execute(self, context):
        _ob, mod = current_scatter(context)
        if not len(mod.scatter_surfaces):
            return {'CANCELLED'}
        mod.surface_remove(index=mod.active_surface_index)
        return {'FINISHED'}


class SCATTER_OT_select(Operator):
    """Make this scatter the active object"""
    bl_idname = "scatter.select"
    bl_label = "Select Scatter"
    bl_options = {'REGISTER', 'UNDO'}
    name: StringProperty()

    def execute(self, context):
        ob = bpy.data.objects.get(self.name)
        if ob is None or ob.name not in context.view_layer.objects:
            return {'CANCELLED'}
        for o in context.selected_objects:
            o.select_set(False)
        ob.select_set(True)
        context.view_layer.objects.active = ob
        _remember(context.scene, ob)
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# Lists
# ---------------------------------------------------------------------------

class SCATTER_UL_items(UIList):
    def draw_item(self, _context, layout, _data, item, _icon, _active_data, _active_prop, _index):
        row = layout.row(align=True)
        icon = 'OUTLINER_COLLECTION' if (item.object is None and item.collection) else 'OBJECT_DATA'
        row.label(text=item.name, icon=icon)
        sub = row.row(align=True)
        sub.scale_x = 0.55
        sub.prop(item, "probability", text="")
        row.prop(item, "use_disabled", text="", emboss=False,
                 icon='HIDE_ON' if item.use_disabled else 'HIDE_OFF')


class SCATTER_UL_areas(UIList):
    def draw_item(self, _context, layout, _data, item, _icon, _active_data, _active_prop, _index):
        row = layout.row(align=True)
        row.prop(item, "enabled", text="")
        row.label(text=item.name,
                  icon='REMOVE' if item.mode == 'EXCLUDE' else 'ADD')
        row.label(text="Exclude" if item.mode == 'EXCLUDE' else "Include")


class SCATTER_UL_surfaces(UIList):
    def draw_item(self, _context, layout, _data, item, _icon, _active_data, _active_prop, _index):
        row = layout.row(align=True)
        row.prop(item, "enabled", text="")
        row.label(text=item.name, icon='MESH_DATA')


# ---------------------------------------------------------------------------
# Panels
# ---------------------------------------------------------------------------

class _ScatterPanel:
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Scatter"

    @classmethod
    def poll(cls, context):
        return current_scatter(context)[1] is not None


class VIEW3D_PT_scatter(Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Scatter"
    bl_label = "Scatter"

    def draw(self, context):
        layout = self.layout
        layout.operator("object.scatter_new", icon='ADD')
        ob, mod = current_scatter(context)
        scatters = [o for o in context.scene.objects if scatter_modifier(o) is not None]
        if scatters:
            col = layout.column(align=True)
            for o in scatters:
                row = col.row(align=True)
                props = row.operator("scatter.select", text=o.name,
                                     icon='RADIOBUT_ON' if o == ob else 'RADIOBUT_OFF',
                                     depress=(o == ob))
                props.name = o.name
        if mod is None:
            layout.label(text="Select the items, then the surface (active),", icon='INFO')
            layout.label(text="and click New Scatter.")
            return
        row = layout.row(align=True)
        row.prop(mod, "show_viewport", text="")
        row.prop(mod, "show_render", text="")
        row.label(text="%s, editing %s" % (ob.name, mod.name))


class VIEW3D_PT_scatter_geometry(_ScatterPanel, Panel):
    bl_label = "Geometry"
    bl_parent_id = "VIEW3D_PT_scatter"

    def draw(self, context):
        layout = self.layout
        _ob, mod = current_scatter(context)
        row = layout.row()
        row.template_list("SCATTER_UL_items", "", mod, "scatter_items", mod, "active_item_index",
                          rows=4)
        col = row.column(align=True)
        col.operator("scatter.item_add", icon='ADD', text="")
        col.operator("scatter.item_remove", icon='REMOVE', text="")
        col.separator()
        col.operator("scatter.item_move", icon='TRIA_UP', text="").direction = 'UP'
        col.operator("scatter.item_move", icon='TRIA_DOWN', text="").direction = 'DOWN'
        layout.label(text="Select objects and click + to add them.")
        items = mod.scatter_items
        if len(items) and 0 <= mod.active_item_index < len(items):
            item = items[mod.active_item_index]
            box = layout.box()
            box.use_property_split = True
            box.prop(item, "object")
            if item.object is None:
                box.prop(item, "collection")
            box.prop(item, "probability")
            box.prop(item, "scale")
            box.prop(item, "z_offset")
            box.prop(item, "collision_radius")
            box.prop(item, "use_disabled")
        layout.use_property_split = True
        layout.prop(mod, "global_scale")


class VIEW3D_PT_scatter_distribution(_ScatterPanel, Panel):
    bl_label = "Distribution"
    bl_parent_id = "VIEW3D_PT_scatter"

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        _ob, mod = current_scatter(context)
        col = layout.column(align=True)
        col.prop(mod, "density")
        col.prop(mod, "randomness")
        col.prop(mod, "seed")
        col.prop(mod, "max_items")
        layout.separator()
        layout.template_ID(mod, "distribution_map", new="image.new", open="image.open")
        if mod.distribution_map is not None:
            col = layout.column(align=True)
            col.prop(mod, "use_map_density")
            if not mod.use_map_density:
                col.prop(mod, "map_threshold")
            col.prop(mod, "use_map_invert")
            col = layout.column(align=True)
            col.prop(mod, "map_size", text="Size")
            col.prop(mod, "map_offset", text="Offset")
            col.prop(mod, "map_rotation", text="Rotation")
        layout.separator()
        layout.prop(mod, "diversity")
        if mod.diversity == 'CLUSTERS':
            col = layout.column(align=True)
            col.prop(mod, "cluster_size")
            col.prop(mod, "cluster_roughness")
            col.prop(mod, "cluster_blur")
            col.prop(mod, "cluster_noise")
        layout.separator()
        layout.prop(mod, "use_collisions")
        sub = layout.column()
        sub.active = mod.use_collisions
        sub.prop(mod, "collision_scale")


class VIEW3D_PT_scatter_areas(_ScatterPanel, Panel):
    bl_label = "Areas"
    bl_parent_id = "VIEW3D_PT_scatter"

    def draw(self, context):
        layout = self.layout
        _ob, mod = current_scatter(context)
        row = layout.row()
        row.template_list("SCATTER_UL_areas", "", mod, "scatter_areas", mod, "active_area_index",
                          rows=3)
        col = row.column(align=True)
        col.operator("scatter.area_add", icon='ADD', text="").mode = 'INCLUDE'
        col.operator("scatter.area_add", icon='CANCEL', text="").mode = 'EXCLUDE'
        col.operator("scatter.area_remove", icon='REMOVE', text="")
        col.separator()
        col.operator("scatter.area_move", icon='TRIA_UP', text="").direction = 'UP'
        col.operator("scatter.area_move", icon='TRIA_DOWN', text="").direction = 'DOWN'
        layout.label(text="Select curves or meshes: + includes, x excludes.")
        areas = mod.scatter_areas
        layout.use_property_split = True
        if len(areas) and 0 <= mod.active_area_index < len(areas):
            area = areas[mod.active_area_index]
            box = layout.box()
            box.use_property_split = True
            box.prop(area, "object")
            box.prop(area, "mode")
            if area.object is not None and area.object.type == 'MESH':
                box.prop(area, "margin")
            else:
                box.prop(area, "thickness")
                box.prop(area, "use_force_open")
        layout.prop(mod, "boundary")


class VIEW3D_PT_scatter_falloff(_ScatterPanel, Panel):
    bl_label = "Falloff"
    bl_parent_id = "VIEW3D_PT_scatter_areas"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        _ob, mod = current_scatter(context)
        col = layout.column(align=True)
        col.prop(mod, "falloff_include")
        col.prop(mod, "falloff_exclude")
        layout.prop(mod, "falloff_strength", slider=True)
        layout.prop(mod, "use_falloff_density")
        if mod.use_falloff_density and mod.falloff_density_curve:
            layout.template_curve_mapping(mod, "falloff_density_curve")
        layout.prop(mod, "use_falloff_scale")
        if mod.use_falloff_scale:
            layout.prop(mod, "use_falloff_height_only")
            if mod.falloff_scale_curve:
                layout.template_curve_mapping(mod, "falloff_scale_curve")
        layout.label(text="Curves: the edge on the left, the distance on the right.", icon='INFO')


class VIEW3D_PT_scatter_surfaces(_ScatterPanel, Panel):
    bl_label = "Surfaces"
    bl_parent_id = "VIEW3D_PT_scatter"

    def draw(self, context):
        layout = self.layout
        _ob, mod = current_scatter(context)
        row = layout.row()
        row.template_list("SCATTER_UL_surfaces", "", mod, "scatter_surfaces", mod,
                          "active_surface_index", rows=2)
        col = row.column(align=True)
        col.operator("scatter.surface_add", icon='ADD', text="")
        col.operator("scatter.surface_remove", icon='REMOVE', text="")
        layout.use_property_split = True
        surfaces = mod.scatter_surfaces
        if len(surfaces) and 0 <= mod.active_surface_index < len(surfaces):
            layout.prop(surfaces[mod.active_surface_index], "object")
        layout.prop(mod, "use_surfaces_as_area")
        layout.prop(mod, "direction", slider=True)
        layout.prop(mod, "use_altitude_limit")
        sub = layout.column(align=True)
        sub.active = mod.use_altitude_limit
        sub.prop(mod, "altitude_max")
        sub.prop(mod, "altitude_min")
        layout.prop(mod, "use_slope_limit")
        sub = layout.column(align=True)
        sub.active = mod.use_slope_limit
        sub.prop(mod, "slope_min")
        sub.prop(mod, "slope_max")


class VIEW3D_PT_scatter_transform(_ScatterPanel, Panel):
    bl_label = "Transform"
    bl_parent_id = "VIEW3D_PT_scatter"

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        _ob, mod = current_scatter(context)
        for label, a, b in (("Translation", "translate_min", "translate_max"),
                            ("Rotation", "rotate_min", "rotate_max")):
            col = layout.column(align=True, heading=label)
            row = col.row(align=True)
            row.column(align=True).prop(mod, a, text="Min")
            row.column(align=True).prop(mod, b, text="Max")
        layout.prop(mod, "use_lock_scale")
        col = layout.column(align=True)
        row = col.row(align=True)
        if mod.use_lock_scale:
            row.prop(mod, "scale_min", index=0, text="Scale Min")
            row.prop(mod, "scale_max", index=0, text="Max")
        else:
            row.column(align=True).prop(mod, "scale_min", text="Scale Min")
            row.column(align=True).prop(mod, "scale_max", text="Max")


class VIEW3D_PT_scatter_display(_ScatterPanel, Panel):
    bl_label = "Display"
    bl_parent_id = "VIEW3D_PT_scatter"

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        _ob, mod = current_scatter(context)
        layout.prop(mod, "display_mode")
        layout.prop(mod, "display_percent")
        layout.prop(mod, "display_max")
        layout.label(text="Renders always use all items, in full.", icon='INFO')


def add_menu_func(self, context):
    self.layout.operator("object.scatter_new", text="Scatter", icon='OUTLINER_OB_POINTCLOUD')


classes = (
    SCATTER_OT_new,
    SCATTER_OT_item_add,
    SCATTER_OT_item_remove,
    SCATTER_OT_item_move,
    SCATTER_OT_area_add,
    SCATTER_OT_area_remove,
    SCATTER_OT_area_move,
    SCATTER_OT_surface_add,
    SCATTER_OT_surface_remove,
    SCATTER_OT_select,
    SCATTER_UL_items,
    SCATTER_UL_areas,
    SCATTER_UL_surfaces,
    VIEW3D_PT_scatter,
    VIEW3D_PT_scatter_geometry,
    VIEW3D_PT_scatter_distribution,
    VIEW3D_PT_scatter_areas,
    VIEW3D_PT_scatter_falloff,
    VIEW3D_PT_scatter_surfaces,
    VIEW3D_PT_scatter_transform,
    VIEW3D_PT_scatter_display,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.scatter_target = PointerProperty(
        type=bpy.types.Object, name="Scatter",
        description="The scatter edited in the Scatter tab when the active object is not one")
    bpy.types.VIEW3D_MT_add.append(add_menu_func)


def unregister():
    bpy.types.VIEW3D_MT_add.remove(add_menu_func)
    del bpy.types.Scene.scatter_target
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
