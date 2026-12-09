# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: GPL-2.0-or-later

# BlenderViz: Group boxes, menus only. The tools are C++ (`object_group_box.cc`).

import bpy


def _group_state(ob):
    """None for objects that are not group boxes, else True when the group is open."""
    if ob is None or ob.type != 'EMPTY':
        return None
    props = ob.bl_system_properties_get()
    if props is None:
        return None
    try:
        return bool(props["viz_group"])
    except (KeyError, TypeError):
        return None


def _is_group(ob):
    return _group_state(ob) is not None


def draw_group_items(layout, context):
    selected = context.selected_objects
    layout.operator_context = 'INVOKE_REGION_WIN'
    if selected:
        layout.operator("object.group_box_make", icon='GROUP')
    if any(_is_group(ob) for ob in selected):
        layout.operator("object.group_box_explode", icon='MOD_EXPLODE')
        layout.operator("object.group_box_open")
        layout.operator_menu_enum("object.group_box_origin_set", "type", text="Set Group Origin")
    if any(_group_state(ob) for ob in context.view_layer.objects):
        layout.operator("object.group_box_close")


class VIEW3D_MT_group_box(bpy.types.Menu):
    bl_label = "Group"

    def draw(self, context):
        layout = self.layout
        layout.operator_context = 'INVOKE_REGION_WIN'
        layout.operator("object.group_box_make", icon='GROUP')
        layout.operator("object.group_box_explode", icon='MOD_EXPLODE')
        layout.operator_menu_enum("object.group_box_origin_set", "type", text="Set Origin")
        layout.separator()
        layout.operator("object.group_box_open")
        layout.operator("object.group_box_close")


def context_menu_func(self, context):
    if context.mode != 'OBJECT':
        return
    layout = self.layout
    draw_group_items(layout, context)
    layout.separator()


def object_menu_func(self, context):
    self.layout.menu("VIEW3D_MT_group_box")


def register():
    bpy.utils.register_class(VIEW3D_MT_group_box)
    bpy.types.VIEW3D_MT_object_context_menu.prepend(context_menu_func)
    bpy.types.VIEW3D_MT_object.append(object_menu_func)


def unregister():
    bpy.types.VIEW3D_MT_object.remove(object_menu_func)
    bpy.types.VIEW3D_MT_object_context_menu.remove(context_menu_func)
    bpy.utils.unregister_class(VIEW3D_MT_group_box)
