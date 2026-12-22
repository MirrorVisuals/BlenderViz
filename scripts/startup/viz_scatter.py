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

import math

import bpy
import gpu
from bpy.props import EnumProperty, FloatProperty, PointerProperty, StringProperty
from bpy.types import Operator, Panel, PropertyGroup, UIList
from bpy_extras import view3d_utils
from gpu_extras.batch import batch_for_shader
from mathutils import Matrix, Vector
from mathutils.geometry import intersect_line_plane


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
    # A deleted object is kept alive by this pointer alone.
    if pinned is not None and context.view_layer.objects.get(pinned.name) != pinned:
        return None, None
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


HEAVY_FACES = 50000


def _item_faces(item):
    obs = [item.object] if item.object else (list(item.collection.all_objects) if item.collection else [])
    return sum(len(o.data.polygons) for o in obs if o.type == 'MESH')


def _faces_label(mod):
    counts = [_item_faces(i) for i in mod.scatter_items if not i.use_disabled]
    if not counts:
        return "0"
    avg = sum(counts) / len(counts)
    return "%.1fM" % (avg / 1e6) if avg >= 1e6 else ("%.0fk" % (avg / 1e3) if avg >= 1e3 else "%d" % avg)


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
        # Heavy items start with light stand-ins in the viewport (renders use the full items).
        if any(o.type == 'MESH' and len(o.data.polygons) > HEAVY_FACES for o in items):
            mod.display_mode = 'PROXY'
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
        ob, mod = current_scatter(context)
        index = mod.active_item_index
        if not 0 <= index < len(mod.scatter_items):
            return {'CANCELLED'}
        mod.item_remove(index=index)
        _reindex_stand_ins(ob, mod, lambda i: None if i == index else (i - 1 if i > index else i))
        return {'FINISHED'}


class SCATTER_OT_item_move(_ScatterOperator, Operator):
    """Move the active item up or down the list"""
    bl_idname = "scatter.item_move"
    bl_label = "Move Item"
    direction: EnumProperty(items=[('UP', "Up", ""), ('DOWN', "Down", "")])

    def execute(self, context):
        ob, mod = current_scatter(context)
        index = mod.active_item_index
        to = index + (-1 if self.direction == 'UP' else 1)
        if not (0 <= index < len(mod.scatter_items) and 0 <= to < len(mod.scatter_items)):
            return {'CANCELLED'}
        mod.item_move(index=index, direction=to - index)
        _reindex_stand_ins(ob, mod, {index: to, to: index}.get, keep_others=True)
        return {'FINISHED'}


class SCATTER_OT_area_add(_ScatterOperator, Operator):
    """Add the selected curves or meshes as areas"""
    bl_idname = "scatter.area_add"
    bl_label = "Add Areas"
    mode: EnumProperty(items=[('INCLUDE', "Include", "Items are placed inside"),
                              ('EXCLUDE', "Exclude", "No items inside")])

    @classmethod
    def description(cls, _context, properties):
        if properties.mode == 'EXCLUDE':
            return "Add the selected curves or meshes as exclude areas: no items inside them"
        return "Add the selected curves or meshes as include areas: items only inside them"

    @classmethod
    def poll(cls, context):
        ob, mod = current_scatter(context)
        if mod is None:
            return False
        if not any(o.type in {'CURVE', 'CURVES', 'MESH'} for o in _selected_others(context, ob)):
            cls.poll_message_set("Select curves or meshes to add them as areas "
                                 "(to paint, use Paint Include or Paint Exclude)")
            return False
        return True

    def execute(self, context):
        ob, mod = current_scatter(context)
        others = [o for o in _selected_others(context, ob)
                  if o.type in {'CURVE', 'CURVES', 'MESH'}]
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
# Painted areas
# ---------------------------------------------------------------------------

def _paint_hit(context, scatter_ob, mod, region, rv3d, mouse):
    """Where the mouse is, in the scatter object's space (on a surface, else on its XY plane)."""
    _refresh_after_undo(context)
    origin = view3d_utils.region_2d_to_origin_3d(region, rv3d, mouse)
    direction = view3d_utils.region_2d_to_vector_3d(region, rv3d, mouse)
    depsgraph = context.evaluated_depsgraph_get()
    best = None
    for surface in mod.scatter_surfaces:
        ob = surface.object
        if ob is None or not surface.enabled:
            continue
        ob_eval = ob.evaluated_get(depsgraph)
        if ob.mode == 'EDIT' or ob_eval.mode == 'EDIT' or getattr(ob.data, "is_editmode", False):
            # A mesh in Edit Mode is not safe to ray-cast (right after an undo its evaluated copy
            # can still point to edit data that is gone): use the scatter's plane there.
            continue
        inv = ob.matrix_world.inverted_safe()
        o = inv @ origin
        d = (inv.to_3x3() @ direction).normalized()
        hit, loc, _normal, _index = ob_eval.ray_cast(o, d)
        if hit:
            world = ob.matrix_world @ loc
            dist = (world - origin).length
            if best is None or dist < best[0]:
                best = (dist, world)
    if best is not None:
        world = best[1]
    else:
        mw = scatter_ob.matrix_world
        world = intersect_line_plane(origin, origin + direction, mw.translation,
                                     (mw.to_3x3() @ Vector((0, 0, 1))).normalized())
        if world is None:
            return None, None
    return scatter_ob.matrix_world.inverted_safe() @ world, world


# Running tools: clicking their button again stops them, and they let the sidebar and the
# other editors work while they run.
def _clean_matrix(m):
    """A transform an object can take: location, rotation and scale (no shear, no zero scale).
    Items of a scatter that is scaled unevenly, or to zero, can carry shear or a zero axis."""
    loc, rot, sca = m.decompose()
    sca = Vector([c if abs(c) > 1e-6 else 1e-6 for c in sca])
    return Matrix.LocRotScale(loc, rot.normalized(), sca)


_RUNNING = {}
_DRAW_HANDLES = {}


def _drop_draw_handle(key):
    handle = _DRAW_HANDLES.pop(key, None)
    if handle is not None:
        try:
            bpy.types.SpaceView3D.draw_handler_remove(handle, 'WINDOW')
        except (ValueError, RuntimeError):
            pass


def _running(key):
    """The running paint or place tool, or None. Blender can end a modal tool by itself (a file is
    opened, the window closes), which leaves a dead entry here: those are dropped."""
    op = _RUNNING.get(key)
    if op is None:
        return None
    try:
        op.properties  # Raises when the operator is gone.
    except ReferenceError:
        del _RUNNING[key]
        _drop_draw_handle(key)
        return None
    return op


# Set after an undo or redo: the evaluated copies of the objects are stale until the depsgraph
# updates, so the running tools refresh it before they look at the surfaces again.
_UNDONE = [False]


@bpy.app.handlers.persistent
def _after_undo(*_args):
    _UNDONE[0] = True


def _refresh_after_undo(context):
    """True when an undo happened since the last call (the view layer is updated then)."""
    if not _UNDONE[0]:
        return False
    _UNDONE[0] = False
    try:
        context.view_layer.update()
    except Exception:
        pass
    return True


@bpy.app.handlers.persistent
def _clear_running(*_args):
    for key in list(_DRAW_HANDLES):
        _drop_draw_handle(key)
    _RUNNING.clear()


def _viewport_mouse(area, region, event):
    """The mouse in the viewport's main region, or None when it is over the sidebar, toolbar,
    header or another editor (then the event is passed on, so those keep working)."""
    mx, my = event.mouse_x, event.mouse_y
    if not (area.x <= mx < area.x + area.width and area.y <= my < area.y + area.height):
        return None
    for r in area.regions:
        if r.type in {'UI', 'TOOLS', 'HEADER', 'TOOL_HEADER', 'ASSET_SHELF', 'ASSET_SHELF_HEADER'} \
                and r.width > 1 and r.height > 1 \
                and r.x <= mx < r.x + r.width and r.y <= my < r.y + r.height:
            return None
    x, y = mx - region.x, my - region.y
    if 0 <= x < region.width and 0 <= y < region.height:
        return (x, y)
    return None


def _redraw_sidebars(context):
    for a in context.screen.areas:
        if a.type == 'VIEW_3D':
            for r in a.regions:
                if r.type in {'UI', 'WINDOW'}:
                    r.tag_redraw()


def _paint_layer(mod):
    """The painted area to paint on: the active one if it is painted, else the first one."""
    areas = mod.scatter_areas
    i = mod.active_area_index
    if 0 <= i < len(areas) and areas[i].object is None:
        return i
    for k, a in enumerate(areas):
        if a.object is None:
            return k
    return None


def _draw_brush(op, context):
    try:
        _draw_brush_impl(op, context)
    except ReferenceError:
        pass  # Undo replaced the scatter; the next event looks it up again.


def _draw_brush_impl(op, context):
    if context.area != op.area or op.local is None or not op.refresh():
        return
    mw = op.scatter.matrix_world
    radius = op.radius_now(context)
    pts = []
    for k in range(49):
        a = k / 48 * math.tau
        p = op.local + Vector((math.cos(a), math.sin(a), 0.0)) * radius
        pts.append(mw @ p)
    if op.erasing:
        color = (0.95, 0.95, 0.95, 1.0)       # erase: back to no paint
    elif context.scene.scatter_paint_mode == 'EXCLUDE':
        color = (1.0, 0.35, 0.3, 1.0)
    else:
        color = (0.1, 0.85, 0.75, 1.0)
    shader = gpu.shader.from_builtin('POLYLINE_UNIFORM_COLOR')
    batch = batch_for_shader(shader, 'LINE_STRIP', {"pos": pts})
    gpu.state.blend_set('ALPHA')
    gpu.state.depth_test_set('NONE')
    shader.bind()
    shader.uniform_float("viewportSize", gpu.state.viewport_get()[2:])
    shader.uniform_float("lineWidth", 3.0 if op.resizing else 2.0)
    shader.uniform_float("color", color)
    batch.draw(shader)
    if op.resizing and op.resize_center is not None:
        c = mw @ op.resize_center
        batch = batch_for_shader(shader, 'LINES', {"pos": [c, mw @ op.local]})
        batch.draw(shader)
    gpu.state.blend_set('NONE')


class SCATTER_OT_paint(Operator):
    """Paint where the items go (Include) or where they do not (Exclude), on one paint layer: """ \
        """the latest stroke wins, so Include paints back over Exclude and the other way round. """ \
        """Ctrl erases. Size: F and move the mouse, [ and ], Ctrl+wheel or Brush Size. While """ \
        """painting, the other button switches the brush; the same button, Enter or right-click stops"""
    bl_idname = "scatter.paint"
    bl_label = "Paint Area"
    bl_options = {'REGISTER', 'UNDO'}

    new_area: EnumProperty(
        name="Brush",
        items=[('NONE', "Same Brush", "Paint with the current brush"),
               ('INCLUDE', "Include", "Paint where items go"),
               ('EXCLUDE', "Exclude", "Paint where no items go")],
        default='NONE', options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return current_scatter(context)[1] is not None and context.area and \
            any(a.type == 'VIEW_3D' for a in context.screen.areas)

    # The scene's Brush Size is the brush, so the sidebar and the shortcuts change the same value.
    def radius_now(self, context):
        return context.scene.scatter_brush_radius

    def refresh(self):
        """Look the scatter up again (undo replaces it). False when it is gone."""
        ob = bpy.data.objects.get(self.scatter_name)
        mod = ob.modifiers.get(self.mod_name) if ob is not None else None
        if mod is None or mod.type != 'SCATTER':
            return False
        self.scatter, self.mod = ob, mod
        return True

    def can_paint(self):
        return _paint_layer(self.mod) is not None

    def invoke(self, context, event):
        scene = context.scene
        running = _running('paint')
        if running is not None:
            # The tool is already on: the button of the current brush stops it, the other one
            # switches the brush.
            if self.new_area in {'NONE', scene.scatter_paint_mode} or not running.refresh():
                running.stop = True
            else:
                scene.scatter_paint_mode = self.new_area
                running._status(context)
            _redraw_sidebars(context)
            return {'CANCELLED'}
        self.scatter, self.mod = current_scatter(context)
        self.scatter_name, self.mod_name = self.scatter.name, self.mod.name
        if self.new_area != 'NONE':
            scene.scatter_paint_mode = self.new_area
        layer = _paint_layer(self.mod)
        if layer is None:
            self.mod.area_add(mode='INCLUDE')
        else:
            self.mod.active_area_index = layer
        self.area = context.area if context.area.type == 'VIEW_3D' else next(
            a for a in context.screen.areas if a.type == 'VIEW_3D')
        self.region = next(r for r in self.area.regions if r.type == 'WINDOW')
        self.rv3d = self.area.spaces.active.region_3d
        self.local = None
        self.last = None
        self.painting = False
        self.erasing = False
        self.resizing = False
        self.resize_center = None
        self.resize_start = None
        self.stop = False
        self.handle = bpy.types.SpaceView3D.draw_handler_add(
            _draw_brush, (self, context), 'WINDOW', 'POST_VIEW')
        _DRAW_HANDLES['paint'] = self.handle
        self._status(context)
        _RUNNING['paint'] = self
        context.window_manager.modal_handler_add(self)
        _redraw_sidebars(context)
        return {'RUNNING_MODAL'}

    def _status(self, context):
        context.workspace.status_text_set(
            "Paint " + context.scene.scatter_paint_mode.title() + ": drag   |   Ctrl: erase   |   F: size (%.2f)   |   [ ] or Ctrl+wheel: size   |   "
            "sidebar stays live   |   Enter / right-click: done" % self.radius_now(context))

    def _finish(self, context):
        if _DRAW_HANDLES.get('paint') is self.handle:
            _drop_draw_handle('paint')
        context.workspace.status_text_set(None)
        if _RUNNING.get('paint') is self:
            del _RUNNING['paint']
        self.area.tag_redraw()
        _redraw_sidebars(context)

    def _set_radius(self, context, value):
        context.scene.scatter_brush_radius = max(value, 0.01)
        self._status(context)
        _redraw_sidebars(context)

    def _dab(self, context):
        if not self.can_paint():
            return
        radius = self.radius_now(context)
        area = self.mod.scatter_areas[_paint_layer(self.mod)]
        if self.last is not None and (self.local.to_2d() - self.last).length < radius * 0.3:
            return
        area.dab_add(x=self.local.x, y=self.local.y, radius=radius, erase=self.erasing,
                     mode=context.scene.scatter_paint_mode)
        self.last = self.local.to_2d()

    def modal(self, context, event):
        if self.stop or not self.refresh():
            self._finish(context)
            return {'FINISHED'}
        self.area.tag_redraw()
        mouse = _viewport_mouse(self.area, self.region, event)

        if self.resizing:
            if mouse is not None:
                local, _w = _paint_hit(context, self.scatter, self.mod, self.region, self.rv3d, mouse)
                if local is not None:
                    self.local = local
                    self._set_radius(context, (local.to_2d() - self.resize_center.to_2d()).length)
            if event.value == 'PRESS' and event.type in {'LEFTMOUSE', 'RET', 'NUMPAD_ENTER', 'F', 'SPACE'}:
                self.resizing = False
                self.local = self.resize_center
            elif event.value == 'PRESS' and event.type in {'RIGHTMOUSE', 'ESC'}:
                self.resizing = False
                self.local = self.resize_center
                self._set_radius(context, self.resize_start)
            return {'RUNNING_MODAL'}

        if mouse is None:
            # Over the sidebar, a header or another editor: hide the brush and let it work.
            if self.local is not None:
                self.local = None
            if self.painting and event.type == 'LEFTMOUSE' and event.value == 'RELEASE':
                self.painting = False
                bpy.ops.ed.undo_push(message="Paint Scatter Area")
            if event.type in {'RET', 'NUMPAD_ENTER', 'ESC'} and event.value == 'PRESS':
                self._finish(context)
                return {'FINISHED'}
            self._status(context)
            return {'PASS_THROUGH'}

        if event.type in {'WHEELUPMOUSE', 'RIGHT_BRACKET'} and event.value == 'PRESS' and \
                (event.ctrl or event.type == 'RIGHT_BRACKET'):
            self._set_radius(context, self.radius_now(context) * 1.15)
            return {'RUNNING_MODAL'}
        if event.type in {'WHEELDOWNMOUSE', 'LEFT_BRACKET'} and event.value == 'PRESS' and \
                (event.ctrl or event.type == 'LEFT_BRACKET'):
            self._set_radius(context, self.radius_now(context) / 1.15)
            return {'RUNNING_MODAL'}
        if event.type in {'MIDDLEMOUSE', 'WHEELUPMOUSE', 'WHEELDOWNMOUSE', 'TRACKPADPAN',
                          'TRACKPADZOOM', 'MOUSEROTATE'}:
            return {'PASS_THROUGH'}
        if event.type == 'F' and event.value == 'PRESS' and self.local is not None and not self.painting:
            # Like the brushes in sculpt mode: move the mouse away from the brush center to size it.
            self.resizing = True
            self.resize_start = self.radius_now(context)
            self.resize_center = self.local.copy()
            return {'RUNNING_MODAL'}
        if event.type in {'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE', 'LEFTMOUSE', 'LEFT_CTRL', 'RIGHT_CTRL'}:
            self.erasing = event.ctrl
            self.local, _world = _paint_hit(context, self.scatter, self.mod, self.region,
                                            self.rv3d, mouse)
            if event.type == 'LEFTMOUSE':
                if event.value == 'PRESS' and self.local is not None:
                    self.painting = True
                    self.last = None
                elif event.value == 'RELEASE' and self.painting:
                    self.painting = False
                    bpy.ops.ed.undo_push(message="Paint Scatter Area")
            if self.painting and self.local is not None:
                self._dab(context)
            return {'RUNNING_MODAL'}
        if event.type in {'RET', 'NUMPAD_ENTER', 'RIGHTMOUSE', 'ESC'} and event.value == 'PRESS':
            self._finish(context)
            return {'FINISHED'}
        # Other keys (Ctrl+Z, view shortcuts, number keys) keep working.
        return {'PASS_THROUGH'}


class SCATTER_OT_paint_clear(_ScatterOperator, Operator):
    """Remove all the paint (include and exclude) of the paint layer"""
    bl_idname = "scatter.paint_clear"
    bl_label = "Clear Paint"

    def execute(self, context):
        _ob, mod = current_scatter(context)
        i = _paint_layer(mod)
        if i is None:
            return {'CANCELLED'}
        mod.scatter_areas[i].dabs_clear()
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# Materials and Make Real
# ---------------------------------------------------------------------------

TINT_LABEL = "Scatter Tint"


def _item_objects(mod):
    seen = []
    for item in mod.scatter_items:
        obs = [item.object] if item.object else (list(item.collection.all_objects) if item.collection else [])
        if item.lod_object:
            obs.append(item.lod_object)
        for ob in obs:
            if ob is not None and ob not in seen:
                seen.append(ob)
    return seen


def tint_material(mat):
    """Multiply the Base Color by the scatter tint. Returns True when it was added."""
    if mat is None or not mat.use_nodes or mat.node_tree is None:
        return False
    nt = mat.node_tree
    if any(n.label == TINT_LABEL for n in nt.nodes):
        return False
    bsdf = next((n for n in nt.nodes if n.type == 'BSDF_PRINCIPLED'), None)
    if bsdf is None:
        return False
    base = bsdf.inputs["Base Color"]
    attr = nt.nodes.new("ShaderNodeAttribute")
    attr.attribute_type = 'INSTANCER'
    attr.attribute_name = "scatter_color"
    attr.label = TINT_LABEL
    attr.location = (bsdf.location.x - 520, bsdf.location.y - 180)
    mix = nt.nodes.new("ShaderNodeMix")
    mix.data_type = 'RGBA'
    mix.blend_type = 'MULTIPLY'
    mix.label = TINT_LABEL
    mix.location = (bsdf.location.x - 260, bsdf.location.y - 60)
    if base.is_linked:
        nt.links.new(base.links[0].from_socket, mix.inputs["A"])
    else:
        mix.inputs["A"].default_value = base.default_value
    nt.links.new(attr.outputs["Color"], mix.inputs["B"])
    # Alpha is 1 on scattered items and 0 elsewhere: the source objects keep their color.
    nt.links.new(attr.outputs["Alpha"], mix.inputs["Factor"])
    nt.links.new(mix.outputs["Result"], base)
    return True


class SCATTER_OT_tint_materials(_ScatterOperator, Operator):
    """Make the materials of the items use the scatter tint (the scatter_color attribute)"""
    bl_idname = "scatter.tint_materials"
    bl_label = "Tint Materials"

    def execute(self, context):
        _ob, mod = current_scatter(context)
        done = 0
        for ob in _item_objects(mod):
            for slot in ob.material_slots:
                done += tint_material(slot.material)
        self.report({'INFO'}, "Tint added to %d material%s" % (done, "" if done == 1 else "s"))
        return {'FINISHED'}


class SCATTER_OT_make_real(_ScatterOperator, Operator):
    """Turn the scattered items into real objects (instances of the item data) and switch the """ \
        """scatter off"""
    bl_idname = "scatter.make_real"
    bl_label = "Make Real"

    def execute(self, context):
        ob, mod = current_scatter(context)
        for o in context.selected_objects:
            o.select_set(False)
        ob.select_set(True)
        context.view_layer.objects.active = ob
        before = set(context.scene.objects)
        # All the items, in full, whatever the viewport shows of them.
        saved = (mod.display_percent, mod.display_max, mod.display_mode)
        mod.display_percent, mod.display_max, mod.display_mode = 100.0, 2147483647, 'FULL'
        context.view_layer.update()
        try:
            result = bpy.ops.object.duplicates_make_real(use_base_parent=False, use_hierarchy=False)
        finally:
            mod.display_percent, mod.display_max, mod.display_mode = saved
        made = [o for o in context.scene.objects if o not in before]
        if result != {'FINISHED'} or not made:
            self.report({'WARNING'}, "Nothing to make real")
            return {'CANCELLED'}
        collection = bpy.data.collections.new(ob.name + " Real")
        context.scene.collection.children.link(collection)
        for o in made:
            for c in list(o.users_collection):
                c.objects.unlink(o)
            collection.objects.link(o)
        mod.show_viewport = False
        mod.show_render = False
        self.report({'INFO'}, "%d objects in %s; the scatter is switched off" % (len(made), collection.name))
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# Custom Edit: the items one by one
# ---------------------------------------------------------------------------

EDIT_PROP = "scatter_edit_item"


EDIT_OWNER = "scatter_edit_owner"


def edit_collection_name(scatter_ob):
    return scatter_ob.name + " Items (editing)"


def edit_collection(scatter_ob):
    """The collection with the items being edited of a scatter (also after either was renamed)."""
    for coll in bpy.data.collections:
        if coll.get(EDIT_OWNER) == scatter_ob:
            return coll
    coll = bpy.data.collections.get(edit_collection_name(scatter_ob))
    return coll if coll is not None and coll.get(EDIT_OWNER) is None else None


def _reindex_stand_ins(scatter_ob, mod, new_index, keep_others=False):
    """The objects being edited know their item by its index: keep it right when the list changes.
    The ones of a removed item go with it."""
    coll = edit_collection(scatter_ob) if mod.is_editing else None
    for o in list(coll.all_objects) if coll is not None else ():
        old = o.get(EDIT_PROP)
        if old is None:
            continue
        new = new_index(int(old))
        if new is not None:
            o[EDIT_PROP] = new
        elif not keep_others:
            bpy.data.objects.remove(o)


def freeze_items(context, scatter_ob, mod):
    """Store the generated items as hand placed ones."""
    saved = (mod.display_percent, mod.display_max, mod.display_mode)
    mod.display_percent, mod.display_max, mod.display_mode = 100.0, 2147483647, 'FULL'
    dg = context.evaluated_depsgraph_get()
    dg.update()
    geom = scatter_ob.evaluated_get(dg).evaluated_geometry()
    pc = geom.instances_pointcloud()
    mats = []
    if pc is not None and len(pc.points):
        tr = pc.attributes.get("instance_transform")
        it = pc.attributes.get("scatter_item")
        if tr is not None and it is not None:
            mats = [(Matrix(d.value), d2.value) for d, d2 in zip(tr.data, it.data)]
    del pc, geom
    mod.display_percent, mod.display_max, mod.display_mode = saved
    mod.custom_clear()
    for m, item in mats:
        mod.custom_add(matrix=m, item=item)
    mod.use_custom = True
    return len(mats)


def _item_stand_in(context, mod, index, collection):
    item = mod.scatter_items[index]
    if item.object is not None:
        ob = bpy.data.objects.new(item.object.name + " (item)", item.object.data)
        if item.object.type == 'EMPTY':
            ob.instance_type = item.object.instance_type
            ob.instance_collection = item.object.instance_collection
    else:
        ob = bpy.data.objects.new((item.collection.name if item.collection else "Item") + " (item)",
                                  None)
        ob.instance_type = 'COLLECTION'
        ob.instance_collection = item.collection
    ob[EDIT_PROP] = index
    collection.objects.link(ob)
    return ob


class SCATTER_OT_edit_items(_ScatterOperator, Operator):
    """Edit the items one by one: they become objects to move, rotate, scale, delete or """ \
        """duplicate (Shift+D); Finish stores them"""
    bl_idname = "scatter.edit_items"
    bl_label = "Edit Items"

    def execute(self, context):
        ob, mod = current_scatter(context)
        if mod.is_editing:
            return {'CANCELLED'}
        if not mod.use_custom:
            freeze_items(context, ob, mod)
        collection = bpy.data.collections.new(edit_collection_name(ob))
        collection[EDIT_OWNER] = ob
        context.scene.collection.children.link(collection)
        mw = ob.matrix_world
        for o in context.selected_objects:
            o.select_set(False)
        made = 0
        for custom in mod.custom_items:
            if not (0 <= custom.item < len(mod.scatter_items)):
                continue
            stand_in = _item_stand_in(context, mod, custom.item, collection)
            stand_in.matrix_world = _clean_matrix(mw @ Matrix(custom.matrix))
            made += 1
        mod.is_editing = True
        _remember(context.scene, ob)
        context.view_layer.objects.active = ob
        self.report({'INFO'}, "%d items to edit; click Finish when done" % made)
        return {'FINISHED'}


class SCATTER_OT_finish_items(Operator):
    """Store the edited items and remove the objects used to edit them"""
    bl_idname = "scatter.finish_items"
    bl_label = "Finish"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        _ob, mod = current_scatter(context)
        return mod is not None and mod.is_editing

    def execute(self, context):
        ob, mod = current_scatter(context)
        collection = edit_collection(ob)
        inv = ob.matrix_world.inverted_safe()
        n = len(mod.custom_items)
        if collection is None:
            # A copy of a scatter that is being edited, or the collection was deleted.
            self.report({'WARNING'}, "The objects being edited are gone: the items stay as they were")
        else:
            mod.custom_clear()
            n = 0
            for o in list(collection.all_objects):
                item = o.get(EDIT_PROP)
                if item is not None and 0 <= int(item) < len(mod.scatter_items):
                    mod.custom_add(matrix=inv @ o.matrix_world, item=int(item))
                    n += 1
                bpy.data.objects.remove(o)
            bpy.data.collections.remove(collection)
        mod.use_custom = True
        mod.is_editing = False
        for o in context.selected_objects:
            o.select_set(False)
        if ob.name in context.view_layer.objects:
            ob.select_set(True)
            context.view_layer.objects.active = ob
        if collection is not None:
            self.report({'INFO'}, "%d items stored" % n)
        return {'FINISHED'}


class SCATTER_OT_generated(_ScatterOperator, Operator):
    """Go back to the generated items (the ones placed by hand are forgotten)"""
    bl_idname = "scatter.back_to_generated"
    bl_label = "Back to Generated"

    def execute(self, context):
        _ob, mod = current_scatter(context)
        if mod.is_editing:
            self.report({'WARNING'}, "Finish editing first")
            return {'CANCELLED'}
        mod.use_custom = False
        mod.custom_clear()
        return {'FINISHED'}


class SCATTER_OT_place_items(Operator):
    """Click on the surfaces to place the active item (while editing items). Drag after the """ \
        """click to turn it, Ctrl+wheel to make the next ones bigger or smaller. Pick another """ \
        """item in the sidebar while placing; click the button again, Enter or right-click to stop"""
    bl_idname = "scatter.place_items"
    bl_label = "Place Items"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        _ob, mod = current_scatter(context)
        return mod is not None and mod.is_editing and len(mod.scatter_items) > 0

    def refresh(self):
        ob = bpy.data.objects.get(self.scatter_name)
        mod = ob.modifiers.get(self.mod_name) if ob is not None else None
        coll = bpy.data.collections.get(self.collection_name)
        if mod is None or coll is None or not mod.is_editing:
            return False
        self.scatter, self.mod, self.collection = ob, mod, coll
        return True

    def invoke(self, context, event):
        running = _running('place')
        if running is not None:
            running.stop = True
            _redraw_sidebars(context)
            return {'CANCELLED'}
        self.scatter, self.mod = current_scatter(context)
        self.collection = edit_collection(self.scatter)
        if self.collection is None:
            return {'CANCELLED'}
        self.scatter_name, self.mod_name = self.scatter.name, self.mod.name
        self.collection_name = self.collection.name
        self.area = context.area if context.area.type == 'VIEW_3D' else next(
            a for a in context.screen.areas if a.type == 'VIEW_3D')
        self.region = next(r for r in self.area.regions if r.type == 'WINDOW')
        self.rv3d = self.area.spaces.active.region_3d
        self.placed = 0
        self.scale = 1.0
        self.turning = None   # (object name, screen point, base matrix) while dragging after a click
        self.stop = False
        _RUNNING['place'] = self
        self._status(context)
        context.window_manager.modal_handler_add(self)
        _redraw_sidebars(context)
        return {'RUNNING_MODAL'}

    def _status(self, context):
        context.workspace.status_text_set(
            "Click: place the active item   |   drag: turn it   |   Ctrl+wheel: size (%.2f)   |   "
            "sidebar stays live   |   Enter / right-click: done" % self.scale)

    def _finish(self, context):
        context.workspace.status_text_set(None)
        if _RUNNING.get('place') is self:
            del _RUNNING['place']
        _redraw_sidebars(context)
        if self.placed:
            self.report({'INFO'}, "%d items placed" % self.placed)

    def modal(self, context, event):
        if self.stop or not self.refresh():
            self._finish(context)
            return {'FINISHED'}
        mouse = _viewport_mouse(self.area, self.region, event)

        if self.turning is not None:
            name, start, base = self.turning
            ob = bpy.data.objects.get(name)
            if event.type == 'LEFTMOUSE' and event.value == 'RELEASE' or ob is None:
                self.turning = None
                bpy.ops.ed.undo_push(message="Place Scatter Item")
                return {'RUNNING_MODAL'}
            if event.type in {'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE'}:
                dx, dy = event.mouse_x - start[0], event.mouse_y - start[1]
                if dx * dx + dy * dy > 64:
                    angle = math.atan2(dy, dx)
                    if event.ctrl:
                        angle = round(angle / math.radians(15)) * math.radians(15)
                    loc = base.translation.copy()
                    rest = base.copy()
                    rest.translation = (0, 0, 0)
                    up = (rest.to_3x3() @ Vector((0, 0, 1))).normalized()
                    ob.matrix_world = _clean_matrix(
                        Matrix.Translation(loc) @ Matrix.Rotation(angle, 4, up) @ rest)
            return {'RUNNING_MODAL'}

        if mouse is None:
            if event.type in {'RET', 'NUMPAD_ENTER', 'ESC'} and event.value == 'PRESS':
                self._finish(context)
                return {'FINISHED'}
            return {'PASS_THROUGH'}
        if event.ctrl and event.type in {'WHEELUPMOUSE', 'WHEELDOWNMOUSE'} and event.value == 'PRESS':
            self.scale = self.scale * 1.1 if event.type == 'WHEELUPMOUSE' else self.scale / 1.1
            self._status(context)
            return {'RUNNING_MODAL'}
        if event.type == 'LEFTMOUSE' and event.value == 'PRESS':
            local, world = _paint_hit(context, self.scatter, self.mod, self.region, self.rv3d, mouse)
            if world is not None:
                index = min(max(self.mod.active_item_index, 0), len(self.mod.scatter_items) - 1)
                ob = _item_stand_in(context, self.mod, index, self.collection)
                rot = self.scatter.matrix_world.to_3x3().normalized()
                ob.matrix_world = _clean_matrix(Matrix.Translation(world) @ rot.to_4x4()) @ \
                    Matrix.Diagonal((self.scale, self.scale, self.scale, 1.0))
                self.placed += 1
                self.turning = (ob.name, (event.mouse_x, event.mouse_y), ob.matrix_world.copy())
            return {'RUNNING_MODAL'}
        if event.type in {'RET', 'NUMPAD_ENTER', 'RIGHTMOUSE', 'ESC'} and event.value == 'PRESS':
            self._finish(context)
            return {'FINISHED'}
        return {'PASS_THROUGH'}


# ---------------------------------------------------------------------------
# Distribution patterns: built-in tileable maps, like the standard bitmaps of scatter tools in
# other DCCs. They are made here (filtered noise is periodic through the FFT, so every pattern
# tiles), packed into the file when used, and shown with thumbnails in a menu.
# ---------------------------------------------------------------------------

PATTERN_RES = 256
PATTERN_PREFIX = "Scatter Pattern: "


def _noise(seed, sx, sy=None, res=PATTERN_RES):
    """Tileable smooth noise, mean 0 and deviation 1; sx, sy are the grain sizes in pixels."""
    import numpy as np
    sy = sx if sy is None else sy
    rng = np.random.default_rng(seed)
    white = rng.standard_normal((res, res))
    fy = np.fft.fftfreq(res)[:, None]
    fx = np.fft.fftfreq(res)[None, :]
    g = np.exp(-2.0 * np.pi ** 2 * ((sx * fx) ** 2 + (sy * fy) ** 2))
    n = np.real(np.fft.ifft2(np.fft.fft2(white) * g))
    return (n - n.mean()) / (n.std() + 1e-9)


def _cover(n, fraction):
    """White on the given share of the pixels (the highest values of the noise)."""
    import numpy as np
    return (n >= np.quantile(n, 1.0 - fraction)).astype(np.float32)


def _rows(seed):
    import numpy as np
    y = np.arange(PATTERN_RES, dtype=np.float32)[:, None]
    wobble = 2.5 * _noise(seed, 40.0, 3.0)
    return (((y + wobble) % 32.0) < 16.0).astype(np.float32)


def _natural(seed):
    import numpy as np
    return np.clip(0.5 + 0.22 * _noise(seed, 18.0) + 0.12 * _noise(seed + 1, 4.0), 0.0, 1.0)


# key: (label, description, make(), size in meters, use as density map)
PATTERNS = {
    'DENSE': ("Dense", "Almost full, with small random gaps",
              lambda: _cover(_noise(11, 1.5), 0.8), 6.0, False),
    'SCATTERED': ("Scattered", "About half of the places, in small irregular grains",
                  lambda: _cover(_noise(12, 1.5), 0.45), 6.0, False),
    'VERY_SCATTERED': ("Very Scattered", "A few items here and there",
                       lambda: _cover(_noise(13, 1.0), 0.12), 8.0, False),
    'GROUPS': ("Small Groups", "Small groups with open ground between them",
               lambda: _cover(_noise(14, 6.0), 0.35), 16.0, False),
    'PATCHES': ("Large Patches", "Large irregular patches, half the ground covered",
                lambda: _cover(_noise(15, 16.0), 0.5), 40.0, False),
    'CLEARINGS': ("Clearings", "Full cover with a few open clearings",
                  lambda: 1.0 - _cover(_noise(16, 10.0), 0.18), 40.0, False),
    'BANDS': ("Random Bands", "Irregular bands along X",
              lambda: _cover(_noise(17, 40.0, 4.0), 0.5), 30.0, False),
    'ROWS': ("Rows", "Straight rows along X, like a field or a hedge line",
             lambda: _rows(18), 8.0, False),
    'NATURAL': ("Natural Density", "Density that rises and falls smoothly (a density map)",
                lambda: _natural(19), 20.0, True),
}

_pattern_cache = {}
_pattern_previews = None


def pattern_pixels(key):
    """The pattern as a float array (rows, columns), values 0..1."""
    if key not in _pattern_cache:
        _pattern_cache[key] = PATTERNS[key][2]()
    return _pattern_cache[key]


def pattern_icon(key):
    """A thumbnail icon for the menu (0 when previews are not available)."""
    global _pattern_previews
    try:
        import numpy as np
        from bpy.utils import previews
        if _pattern_previews is None:
            _pattern_previews = previews.new()
        if key not in _pattern_previews:
            img = pattern_pixels(key)[::4, ::4]
            rgba = np.repeat(img[:, :, None], 4, axis=2)
            rgba[:, :, 3] = 1.0
            prev = _pattern_previews.new(key)
            prev.icon_size = prev.image_size = img.shape[::-1]
            prev.image_pixels_float.foreach_set(rgba.astype(np.float32).ravel())
            prev.icon_pixels_float.foreach_set(rgba.astype(np.float32).ravel())
        return _pattern_previews[key].icon_id
    except Exception:
        return 0


def pattern_image(key):
    """The image of a pattern, made and packed into the file the first time."""
    import os
    import tempfile
    import numpy as np
    name = PATTERN_PREFIX + PATTERNS[key][0]
    img = bpy.data.images.get(name)
    if img is not None and img.get("scatter_pattern") == key and img.packed_file is not None:
        return img
    # Written as a PNG and loaded back, so the image is a packed file like any bitmap (a generated
    # image would be made blank again when the scatter reads it).
    pix = pattern_pixels(key)
    tmp = bpy.data.images.new("Scatter pattern tmp", PATTERN_RES, PATTERN_RES, alpha=False)
    rgba = np.repeat(pix[:, :, None], 4, axis=2)
    rgba[:, :, 3] = 1.0
    tmp.pixels.foreach_set(rgba.astype(np.float32).ravel())
    path = os.path.join(tempfile.gettempdir(), "scatter_pattern_%s.png" % key.lower())
    tmp.filepath_raw = path
    tmp.file_format = 'PNG'
    tmp.save()
    bpy.data.images.remove(tmp)
    loaded = bpy.data.images.load(path, check_existing=False)
    loaded.pack()
    loaded.filepath = "//" + os.path.basename(path)
    try:
        os.remove(path)
    except OSError:
        pass
    loaded.colorspace_settings.name = 'Non-Color'
    loaded["scatter_pattern"] = key
    if img is not None:
        img.user_remap(loaded)
        bpy.data.images.remove(img)
    loaded.name = name
    return loaded


def current_pattern(mod):
    img = mod.distribution_map
    if img is None:
        return 'NONE'
    key = img.get("scatter_pattern")
    return key if key in PATTERNS else 'IMAGE'


class SCATTER_OT_map_pattern(_ScatterOperator, Operator):
    """Use a built-in distribution pattern: white places items, black leaves gaps"""
    bl_idname = "scatter.map_pattern"
    bl_label = "Distribution Pattern"
    pattern: EnumProperty(
        name="Pattern",
        items=[('NONE', "Full", "No pattern: items everywhere in the areas")] +
              [(k, v[0], v[1]) for k, v in PATTERNS.items()])

    @classmethod
    def description(cls, _context, properties):
        if properties.pattern == 'NONE':
            return "No pattern: items everywhere in the areas"
        label, desc, _make, size, dens = PATTERNS[properties.pattern]
        return "%s. Repeats every %g m (Size)%s" % (desc, size, ", as a density map" if dens else "")

    def execute(self, context):
        _ob, mod = current_scatter(context)
        if self.pattern == 'NONE':
            mod.distribution_map = None
            return {'FINISHED'}
        _label, _desc, _make, size, dens = PATTERNS[self.pattern]
        old = current_pattern(mod)
        mod.distribution_map = pattern_image(self.pattern)
        mod.use_map_density = dens
        mod.map_threshold = 0.5
        if old not in PATTERNS:
            # Switching between patterns keeps a size the user set; a first pattern gets its own.
            mod.map_size = (size, size)
        else:
            k = mod.map_size[0] / PATTERNS[old][3]
            mod.map_size = (size * k, size * k)
        return {'FINISHED'}


class SCATTER_OT_fill_opposite(_ScatterOperator, Operator):
    """Make a second scatter that fills the opposite part of the pattern (its black areas) with """ \
        """the selected objects: a copy of this scatter with the same areas, surfaces and """ \
        """pattern, inverted"""
    bl_idname = "scatter.fill_opposite"
    bl_label = "Fill the Opposite Part"

    @classmethod
    def poll(cls, context):
        ob, mod = current_scatter(context)
        if mod is None or mod.distribution_map is None:
            return False
        if mod.is_editing:
            cls.poll_message_set("Finish editing the items first")
            return False
        return True

    def execute(self, context):
        ob, mod = current_scatter(context)
        items = _selected_others(context, ob)
        new = ob.copy()
        new.data = ob.data.copy()
        new.name = ob.name + " Opposite"
        for coll in ob.users_collection:
            coll.objects.link(new)
        nmod = new.modifiers[mod.name]
        nmod.use_map_invert = not mod.use_map_invert
        if nmod.use_custom:
            # Hand placed items belong to the first scatter: the copy starts from the generator.
            nmod.use_custom = False
            nmod.custom_clear()
        if items:
            while len(nmod.scatter_items):
                nmod.item_remove(index=len(nmod.scatter_items) - 1)
            for o in items:
                nmod.item_add(object=o)
        for o in context.selected_objects:
            o.select_set(False)
        new.select_set(True)
        context.view_layer.objects.active = new
        _remember(context.scene, new)
        if not items:
            self.report({'INFO'}, "Made with the same items: select objects first to use others, "
                        "or change them in Geometry")
        return {'FINISHED'}


class SCATTER_MT_map_patterns(bpy.types.Menu):
    bl_label = "Distribution Pattern"

    def draw(self, context):
        layout = self.layout
        layout.operator("scatter.map_pattern", text="Full", icon='SNAP_FACE').pattern = 'NONE'
        layout.separator()
        for key, (label, _desc, _make, _size, _dens) in PATTERNS.items():
            layout.operator("scatter.map_pattern", text=label,
                            icon_value=pattern_icon(key)).pattern = key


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
                  icon='BRUSH_DATA' if item.object is None else
                  ('REMOVE' if item.mode == 'EXCLUDE' else 'ADD'))
        if item.object is None:
            row.label(text="Include + Exclude")
        else:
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


# Set by viz_scatter_library and viz_ivy: their sections under New Scatter.
library_draw = None
ivy_draw = None


class VIEW3D_PT_scatter(Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Scatter"
    bl_label = "Scatter"

    def draw(self, context):
        layout = self.layout
        layout.operator("object.scatter_new", icon='ADD')
        if library_draw is not None:
            library_draw(layout, context)
        if ivy_draw is not None:
            ivy_draw(layout, context)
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


class VIEW3D_PT_scatter_items_editor(_ScatterPanel, Panel):
    bl_label = "Items Editor"
    bl_parent_id = "VIEW3D_PT_scatter"

    def draw(self, context):
        layout = self.layout
        _ob, mod = current_scatter(context)
        if mod.is_editing:
            layout.label(text="Move, rotate, scale, delete or duplicate the items.", icon='INFO')
            row = layout.row(align=True)
            on = _running('place') is not None
            row.operator("scatter.place_items", icon='PAUSE' if on else 'ADD',
                         text="Stop Placing" if on else "Place Items", depress=on)
            row.operator("scatter.finish_items", icon='CHECKMARK')
            layout.label(text="Place uses the active item (Geometry).")
        elif mod.use_custom:
            layout.label(text="%d items placed by hand." % len(mod.custom_items), icon='HAND')
            row = layout.row(align=True)
            row.operator("scatter.edit_items", icon='EDITMODE_HLT')
            row.operator("scatter.back_to_generated", icon='LOOP_BACK')
        else:
            layout.label(text="Generated items.")
            layout.operator("scatter.edit_items", icon='EDITMODE_HLT')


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
        if hasattr(bpy.types, "SCATTER_MT_library_models"):
            layout.menu("SCATTER_MT_library_models", icon='ASSET_MANAGER')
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
            row = box.row(heading="Own Direction")
            row.prop(item, "use_direction", text="")
            sub = row.row()
            sub.active = item.use_direction
            sub.prop(item, "direction", slider=True, text="")
            box.prop(item, "collision_radius")
            box.prop(item, "lod_object")
            box.prop(item, "cast_shadows")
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
        layout.prop(mod, "distribution_mode", expand=True)
        if mod.distribution_mode == 'PATH':
            box = layout.box()
            box.label(text="Along the include curves (Areas).", icon='CURVE_DATA')
            box.prop(mod, "use_path_vertices")
            col = box.column(align=True)
            col.active = not mod.use_path_vertices
            col.prop(mod, "path_spacing")
            col.prop(mod, "path_offset")
            col.prop(mod, "path_spacing_random")
            col = box.column(align=True)
            col.prop(mod, "path_rows")
            if mod.path_rows > 1:
                col.prop(mod, "path_row_spacing")
                col.prop(mod, "path_side", slider=True)
            col.prop(mod, "path_lateral")
            box.prop(mod, "use_path_align")
            box.prop(mod, "use_on_surfaces")
        elif mod.distribution_mode == 'REFERENCE':
            box = layout.box()
            box.prop(mod, "reference_collection")
            box.prop(mod, "use_reference_rotation")
            box.prop(mod, "use_reference_scale")
            box.prop(mod, "use_on_surfaces")
        uv = mod.surface_mode == 'UV'
        if mod.distribution_mode == 'AREA' and not uv:
            layout.row().prop(mod, "area_layout", expand=True)
        col = layout.column(align=True)
        if mod.distribution_mode == 'AREA':
            if uv or mod.area_layout == 'RANDOM':
                col.prop(mod, "density")
                col.prop(mod, "randomness")
            else:
                col.prop(mod, "grid_spacing", text="Spacing")
                col.prop(mod, "grid_row_offset", slider=True)
                col.prop(mod, "grid_angle")
                col.prop(mod, "grid_jitter", slider=True)
                col.prop(mod, "grid_offset", text="Offset")
                col.separator()
        col.prop(mod, "seed")
        col.prop(mod, "max_items")
        layout.separator()
        # Pattern: a built-in map from the menu (with its thumbnail), or any image.
        key = current_pattern(mod)
        label = "Full" if key == 'NONE' else (
            PATTERNS[key][0] if key in PATTERNS else "Image")
        row = layout.row()
        row.use_property_split = False
        split = row.split(factor=0.4)
        split.alignment = 'RIGHT'
        split.label(text="Pattern")
        split.menu("SCATTER_MT_map_patterns", text=label,
                   icon_value=pattern_icon(key) if key in PATTERNS else 0,
                   icon='NONE' if key in PATTERNS else ('SNAP_FACE' if key == 'NONE' else 'IMAGE_DATA'))
        if key in PATTERNS:
            row = layout.row()
            row.alignment = 'CENTER'
            row.template_icon(icon_value=pattern_icon(key), scale=6.0)
        layout.template_ID(mod, "distribution_map", new="image.new", open="image.open")
        if mod.distribution_map is not None:
            col = layout.column(align=True)
            col.prop(mod, "use_map_density")
            if not mod.use_map_density:
                col.prop(mod, "map_threshold")
            col.prop(mod, "use_map_invert")
            layout.operator("scatter.fill_opposite", icon='IMAGE_ALPHA')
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
        # Keep clear of other scatters (bushes around the trees of another scatter).
        layout.separator()
        layout.label(text="Avoid Other Scatters")
        row = layout.row()
        row.template_list("SCATTER_UL_avoids", "", mod, "scatter_avoids", mod, "active_avoid_index",
                          rows=2)
        col = row.column(align=True)
        col.operator("scatter.avoid_add", icon='ADD', text="")
        col.operator("scatter.avoid_remove", icon='REMOVE', text="")
        avoids = mod.scatter_avoids
        if 0 <= mod.active_avoid_index < len(avoids):
            a = avoids[mod.active_avoid_index]
            layout.prop(a, "object")
            layout.prop(a, "margin")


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
        layout.label(text="+ includes, x excludes the selected curves or meshes.")
        # Painting: one layer, two brushes. The latest stroke wins.
        on = _running('paint') is not None
        brush = context.scene.scatter_paint_mode
        col = layout.column(align=True)
        row = col.row(align=True)
        for mode, text in (('INCLUDE', "Paint Include"), ('EXCLUDE', "Paint Exclude")):
            active = on and brush == mode
            row.operator("scatter.paint", text=text, depress=active,
                         icon='PAUSE' if active else 'BRUSH_DATA').new_area = mode
        row = col.row(align=True)
        row.prop(context.scene, "scatter_brush_radius")
        row.operator("scatter.paint_clear", text="", icon='TRASH')
        if on:
            col.label(text="Drag: paint %s   Ctrl: erase   F: size" % brush.lower())
        areas = mod.scatter_areas
        layout.use_property_split = True
        if len(areas) and 0 <= mod.active_area_index < len(areas):
            area = areas[mod.active_area_index]
            if area.object is None:
                layout.label(text="Paint layer: %d dabs, the latest stroke wins." % area.dabs_num,
                             icon='BRUSH_DATA')
                box = layout.box()
                box.use_property_split = True
            else:
                box = layout.box()
                box.use_property_split = True
                box.prop(area, "object")
                box.prop(area, "mode")
                if area.object.type == 'MESH':
                    box.prop(area, "margin")
                else:
                    box.prop(area, "thickness")
                    box.prop(area, "side", slider=True)
                    box.prop(area, "use_force_open")
            # Include areas can have their own density, scale and items.
            if area.object is None or area.mode == 'INCLUDE':
                box.prop(area, "use_override", text="Own Density, Scale, Items")
                if area.use_override:
                    col = box.column(align=True)
                    col.prop(area, "density", slider=True)
                    col.prop(area, "scale")
                    col = box.column(heading="Items", align=True)
                    for i, it in enumerate(mod.scatter_items[:31]):
                        col.prop(area, "use_items", index=i, text=it.name)
                    if not any(area.use_items[:len(mod.scatter_items)]):
                        box.label(text="None ticked: all the items.", icon='INFO')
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
        layout.prop(mod, "surface_mode", expand=True)
        if mod.surface_mode == 'UV':
            layout.label(text="Over the surfaces by their UVs, along the normals.", icon='INFO')
        else:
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
        layout.separator()
        layout.prop(mod, "look_at")
        if mod.look_at == 'OBJECT':
            layout.prop(mod, "look_at_object")
        elif mod.look_at == 'CAMERA' and mod.camera is None:
            cam = context.scene.camera
            layout.label(text="Scene camera: %s" % (cam.name if cam else "none"), icon='CAMERA_DATA')


class VIEW3D_PT_scatter_camera(_ScatterPanel, Panel):
    bl_label = "Camera"
    bl_parent_id = "VIEW3D_PT_scatter"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        _ob, mod = current_scatter(context)
        layout.prop(mod, "camera")
        if mod.camera is None:
            cam = context.scene.camera
            layout.label(text="Scene camera: %s" % (cam.name if cam else "none"), icon='CAMERA_DATA')
        layout.prop(mod, "use_camera_viewport")
        layout.prop(mod, "use_camera_clip")
        sub = layout.column(align=True)
        sub.active = mod.use_camera_clip
        sub.prop(mod, "camera_expand")
        sub.prop(mod, "camera_back_offset")
        layout.prop(mod, "use_camera_far")
        sub = layout.column()
        sub.active = mod.use_camera_far
        sub.prop(mod, "camera_far")
        col = layout.column(heading="Distance")
        col.prop(mod, "use_distance_density", text="Density")
        col.prop(mod, "use_distance_scale", text="Scale")
        sub = layout.column(align=True)
        sub.active = mod.use_distance_density or mod.use_distance_scale
        sub.prop(mod, "distance_min")
        sub.prop(mod, "distance_max")
        if mod.use_distance_density:
            sub.prop(mod, "distance_density")
        if mod.use_distance_scale:
            sub.prop(mod, "distance_scale")
        layout.prop(mod, "use_lod")
        sub = layout.column()
        sub.active = mod.use_lod
        sub.prop(mod, "lod_distance")
        if mod.use_lod and not any(i.lod_object for i in mod.scatter_items):
            sub.label(text="Set LOD objects on the items (Geometry).", icon='INFO')


# ---------------------------------------------------------------------------
# Effects
# ---------------------------------------------------------------------------

_RULE_UNITS = {'OBJECT': "m", 'EDGE': "m", 'CAMERA': "m", 'ALTITUDE': "m", 'SLOPE': "°", 'NOISE': ""}


class SCATTER_OT_rule_add(_ScatterOperator, Operator):
    """Add an effect: what it reads at each item changes the items' density or scale"""
    bl_idname = "scatter.rule_add"
    bl_label = "Add Effect"
    input: EnumProperty(
        name="Input",
        items=[('OBJECT', "Distance to Object", "Near or far from an object, curve or mesh"),
               ('EDGE', "Distance to Edge", "Near or far from the area edges"),
               ('CAMERA', "Distance to Camera", "Near or far from the camera"),
               ('ALTITUDE', "Altitude", "Low or high"),
               ('SLOPE', "Slope", "Flat or steep ground"),
               ('NOISE', "Noise", "Smooth random patches")])
    target: EnumProperty(name="Changes", items=[('DENSITY', "Density", ""), ('SCALE', "Scale", "")])

    def execute(self, context):
        ob, mod = current_scatter(context)
        i = mod.rule_add(input=self.input, target=self.target)
        if self.input == 'OBJECT':
            others = [o for o in _selected_others(context, ob)]
            if others:
                mod.scatter_rules[i].object = others[0]
        return {'FINISHED'}


class SCATTER_OT_rule_remove(_ScatterOperator, Operator):
    """Remove the active effect"""
    bl_idname = "scatter.rule_remove"
    bl_label = "Remove Effect"

    def execute(self, context):
        _ob, mod = current_scatter(context)
        if 0 <= mod.active_rule_index < len(mod.scatter_rules):
            mod.rule_remove(index=mod.active_rule_index)
        return {'FINISHED'}


class SCATTER_OT_rule_move(_ScatterOperator, Operator):
    """Move the active effect up or down (they are applied in order)"""
    bl_idname = "scatter.rule_move"
    bl_label = "Move Effect"
    direction: EnumProperty(items=[('UP', "Up", ""), ('DOWN', "Down", "")])

    def execute(self, context):
        _ob, mod = current_scatter(context)
        mod.rule_move(index=mod.active_rule_index, direction=-1 if self.direction == 'UP' else 1)
        return {'FINISHED'}


class SCATTER_MT_rule_add(bpy.types.Menu):
    bl_label = "Add Effect"

    def draw(self, _context):
        layout = self.layout
        for target, text in (('DENSITY', "Density"), ('SCALE', "Scale")):
            layout.label(text=text)
            for key, label, icon in (('OBJECT', "by Distance to Object", 'OBJECT_DATA'),
                                     ('EDGE', "by Distance to Edge", 'MOD_EDGESPLIT'),
                                     ('CAMERA', "by Distance to Camera", 'CAMERA_DATA'),
                                     ('ALTITUDE', "by Altitude", 'SORT_DESC'),
                                     ('SLOPE', "by Slope", 'IPO_EASE_IN_OUT'),
                                     ('NOISE', "by Noise", 'FORCE_TURBULENCE')):
                op = layout.operator("scatter.rule_add", text=text + " " + label, icon=icon)
                op.input = key
                op.target = target
            if target == 'DENSITY':
                layout.separator()


class SCATTER_OT_avoid_add(_ScatterOperator, Operator):
    """Keep clear of the items of the selected scatters (or add an empty entry to fill in)"""
    bl_idname = "scatter.avoid_add"
    bl_label = "Avoid Scatter"

    def execute(self, context):
        ob, mod = current_scatter(context)
        others = [o for o in _selected_others(context, ob) if scatter_modifier(o) is not None]
        if not others:
            mod.avoid_add()
        for o in others:
            mod.avoid_add(object=o)
        return {'FINISHED'}


class SCATTER_OT_avoid_remove(_ScatterOperator, Operator):
    """Stop avoiding the active scatter"""
    bl_idname = "scatter.avoid_remove"
    bl_label = "Remove Avoided Scatter"

    def execute(self, context):
        _ob, mod = current_scatter(context)
        if 0 <= mod.active_avoid_index < len(mod.scatter_avoids):
            mod.avoid_remove(index=mod.active_avoid_index)
        return {'FINISHED'}


class SCATTER_UL_avoids(UIList):
    def draw_item(self, _context, layout, _data, item, _icon, _active_data, _active_prop, _index):
        row = layout.row(align=True)
        row.prop(item, "enabled", text="")
        row.label(text=item.object.name if item.object else "(pick a scatter)", icon='OUTLINER_OB_POINTCLOUD')


class SCATTER_UL_rules(UIList):
    def draw_item(self, _context, layout, _data, item, _icon, _active_data, _active_prop, _index):
        row = layout.row(align=True)
        row.prop(item, "enabled", text="")
        row.label(text=item.name, icon='MOD_SMOOTH' if item.target == 'SCALE' else 'STICKY_UVS_DISABLE')


# ---------------------------------------------------------------------------
# Animation: time-shifted variants of an animated item
# ---------------------------------------------------------------------------

def _anim_variants_collection(scatter):
    name = scatter.name + " Animation Variants"
    coll = bpy.data.collections.get(name)
    if coll is None:
        coll = bpy.data.collections.new(name)
        bpy.context.scene.collection.children.link(coll)
        coll.hide_viewport = True
        coll.hide_render = True
    return coll


def _offset_animation(idblock, offset, loop):
    """Play an ID's action `offset` frames later, through an NLA strip. True when it has one."""
    ad = idblock.animation_data
    if ad is None or ad.action is None:
        return False
    action = ad.action
    slot = ad.action_slot
    start, end = action.frame_range
    length = max(end - start, 1.0)
    ad.action = None
    track = ad.nla_tracks.new()
    track.name = "Scatter offset"
    if loop:
        # Starts whole loops early and repeats, so it is already playing at any frame.
        early = length * (math.ceil(offset / length) + 1)
        strip = track.strips.new(action.name, int(start + offset - early), action)
        strip.repeat = 200.0
    else:
        strip = track.strips.new(action.name, int(start + offset), action)
        strip.extrapolation = 'HOLD'
    if slot is not None or action.slots:
        try:
            # An action can hold the animation of several data-blocks: keep this one's.
            strip.action_slot = slot if slot is not None else action.slots[0]
        except Exception:
            pass
    return True


def _anim_source(ob):
    """The object an animation variant was made from, or None."""
    source = ob.get("scatter_anim_source") if ob is not None else None
    if isinstance(source, str):  # Files from before the source was stored as an object.
        source = bpy.data.objects.get(source)
    return source


def _make_variant(src, offset, loop, coll):
    """A copy of an animated object playing `offset` frames later. (object, found animation)."""
    var = src.copy()
    var.name = "%s +%df" % (src.name, offset)
    var["scatter_anim_source"] = src
    coll.objects.link(var)
    found = _offset_animation(var, offset, loop) if var.animation_data else False
    if var.data is not None and getattr(var.data, "shape_keys", None) is not None and \
            var.data.shape_keys.animation_data and var.data.shape_keys.animation_data.action:
        var.data = var.data.copy()
        found |= _offset_animation(var.data.shape_keys, offset, loop)
    for md in var.modifiers:
        if md.type == 'ARMATURE' and md.object is not None and md.object.animation_data:
            arm = md.object.copy()
            arm.name = "%s +%df" % (md.object.name, offset)
            arm["scatter_anim_source"] = src
            coll.objects.link(arm)
            found |= _offset_animation(arm, offset, loop)
            md.object = arm
        elif md.type == 'MESH_SEQUENCE_CACHE' and md.cache_file is not None:
            cf = md.cache_file.copy()
            cf.frame_offset = cf.frame_offset - offset
            md.cache_file = cf
            found = True
        elif md.type == 'WAVE':
            md.time_offset += offset
            found = True
    return var, found


class SCATTER_OT_anim_variants(_ScatterOperator, Operator):
    """Make time-shifted copies of the active item's animation and scatter them together, so """ \
        """the items do not all move in step (swaying plants, walking people, Alembic caches)"""
    bl_idname = "scatter.anim_variants"
    bl_label = "Make Animation Variants"

    count: bpy.props.IntProperty(name="Variants", default=6, min=2, max=32,
                                 description="Different starting times (the original is one)")
    spread: bpy.props.IntProperty(name="Offset Range", default=48, min=1, soft_max=500,
                                  subtype='TIME', description="Frames between the earliest and latest start")
    loop: bpy.props.BoolProperty(name="Loop", default=True,
                                 description="Repeat the animation (else it holds its first and last frames)")

    @classmethod
    def poll(cls, context):
        _ob, mod = current_scatter(context)
        if mod is None or not (0 <= mod.active_item_index < len(mod.scatter_items)):
            return False
        item = mod.scatter_items[mod.active_item_index]
        if item.object is None or "scatter_anim_source" in item.object:
            cls.poll_message_set("Select an item that is an object (not a variant)")
            return False
        return True

    def invoke(self, context, _event):
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        ob, mod = current_scatter(context)
        src = mod.scatter_items[mod.active_item_index].object
        _remove_variants(mod, src)
        # Entries move when the list grows: keep the index and a copy of the settings, never the
        # entry itself.
        index = next(i for i, it in enumerate(mod.scatter_items) if it.object == src)
        item = mod.scatter_items[index]
        settings = {attr: getattr(item, attr) for attr in (
            "scale", "z_offset", "collision_radius", "lod_object", "cast_shadows", "use_disabled",
            "use_direction", "direction")}
        share = item.probability / self.count
        item.probability = share
        coll = _anim_variants_collection(ob)
        found_any = False
        for k in range(1, self.count):
            offset = round(k * self.spread / (self.count - 1)) if self.count > 1 else 0
            var, found = _make_variant(src, offset, self.loop, coll)
            found_any |= found
            i = mod.item_add(object=var)
            new = mod.scatter_items[i]
            for attr, value in settings.items():
                setattr(new, attr, value)
            new.probability = share
        mod.active_item_index = index
        if not found_any:
            self.report({'WARNING'}, "No animation found on %s: the variants are still copies, "
                        "but play in step" % src.name)
        else:
            self.report({'INFO'}, "%d variants, %d frames apart" % (
                self.count, round(self.spread / max(self.count - 1, 1))))
        return {'FINISHED'}


def _remove_variants(mod, src):
    """Take out the variant items of `src`, give their share back and delete their objects."""
    total = 0.0
    gone = []
    for i in reversed(range(len(mod.scatter_items))):
        o = mod.scatter_items[i].object
        if o is not None and _anim_source(o) == src:
            total += mod.scatter_items[i].probability
            mod.item_remove(index=i)
            gone.append(o)
    for i, it in enumerate(mod.scatter_items):
        if it.object == src:
            it.probability += total
            mod.active_item_index = i
            break
    # Only the objects of this scatter: another one can have variants of the same item.
    gone += [md.object for o in gone for md in o.modifiers
             if md.type == 'ARMATURE' and _anim_source(md.object) == src]
    for o in set(gone):
        bpy.data.objects.remove(o)
    return total > 0.0


class SCATTER_OT_anim_variants_remove(_ScatterOperator, Operator):
    """Remove the animation variants of the active item"""
    bl_idname = "scatter.anim_variants_remove"
    bl_label = "Remove Animation Variants"

    def execute(self, context):
        _ob, mod = current_scatter(context)
        item = mod.scatter_items[mod.active_item_index]
        src = item.object
        if src is not None and "scatter_anim_source" in src:
            src = _anim_source(src)
        if src is None or not _remove_variants(mod, src):
            return {'CANCELLED'}
        return {'FINISHED'}


class VIEW3D_PT_scatter_effects(_ScatterPanel, Panel):
    bl_label = "Effects"
    bl_parent_id = "VIEW3D_PT_scatter"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        _ob, mod = current_scatter(context)
        row = layout.row()
        row.template_list("SCATTER_UL_rules", "", mod, "scatter_rules", mod, "active_rule_index",
                          rows=3)
        col = row.column(align=True)
        col.menu("SCATTER_MT_rule_add", icon='ADD', text="")
        col.operator("scatter.rule_remove", icon='REMOVE', text="")
        col.separator()
        col.operator("scatter.rule_move", icon='TRIA_UP', text="").direction = 'UP'
        col.operator("scatter.rule_move", icon='TRIA_DOWN', text="").direction = 'DOWN'
        rules = mod.scatter_rules
        if not (0 <= mod.active_rule_index < len(rules)):
            layout.label(text="Rules like: fewer items near a path, smaller on steep ground.")
            return
        rule = rules[mod.active_rule_index]
        layout.use_property_split = True
        layout.prop(rule, "target")
        layout.prop(rule, "input")
        if rule.input == 'OBJECT':
            layout.prop(rule, "object")
        elif rule.input == 'NOISE':
            layout.prop(rule, "noise_size")
        unit = _RULE_UNITS.get(rule.input, "")
        col = layout.column(align=True)
        col.prop(rule, "input_from", text="From" + (" (%s)" % unit if unit else ""))
        col.prop(rule, "value_from", text="  %s" % rule.target.title())
        col = layout.column(align=True)
        col.prop(rule, "input_to", text="To" + (" (%s)" % unit if unit else ""))
        col.prop(rule, "value_to", text="  %s" % rule.target.title())
        layout.label(text="Blends from From to To.", icon='INFO')


class VIEW3D_PT_scatter_animation(_ScatterPanel, Panel):
    bl_label = "Animation"
    bl_parent_id = "VIEW3D_PT_scatter"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        _ob, mod = current_scatter(context)
        items = mod.scatter_items
        if not (0 <= mod.active_item_index < len(items)):
            layout.label(text="Pick an item in Geometry.")
            return
        item = items[mod.active_item_index]
        src = item.object
        if src is not None and "scatter_anim_source" in src:
            src = _anim_source(src)
        n = sum(1 for i in items if src is not None and _anim_source(i.object) == src)
        layout.label(text="Item: %s" % (src.name if src else item.name), icon='OBJECT_DATA')
        if n:
            layout.label(text="%d variants with shifted timing" % (n + 1), icon='TIME')
            row = layout.row(align=True)
            row.operator("scatter.anim_variants", text="Remake", icon='FILE_REFRESH')
            row.operator("scatter.anim_variants_remove", text="Remove", icon='X')
        else:
            layout.operator("scatter.anim_variants", icon='TIME')
            layout.label(text="So animated items do not all move in step.")


class VIEW3D_PT_scatter_material(_ScatterPanel, Panel):
    bl_label = "Material"
    bl_parent_id = "VIEW3D_PT_scatter"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        _ob, mod = current_scatter(context)
        col = layout.column(align=True)
        col.prop(mod, "tint_color_a")
        col.prop(mod, "tint_color_b")
        layout.prop(mod, "tint_strength", slider=True)
        col = layout.column(align=True)
        col.prop(mod, "tint_hue", slider=True)
        col.prop(mod, "tint_saturation", slider=True)
        col.prop(mod, "tint_value", slider=True)
        layout.operator("scatter.tint_materials", icon='MATERIAL')
        layout.label(text="Or use the Attribute node: Instancer, scatter_color.", icon='INFO')


class VIEW3D_PT_scatter_display(_ScatterPanel, Panel):
    bl_label = "Display"
    bl_parent_id = "VIEW3D_PT_scatter"

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        _ob, mod = current_scatter(context)
        ob = _ob
        layout.prop(mod, "display_mode")
        if mod.display_mode == 'PROXY':
            layout.label(text="Light stand-ins: an item's LOD object, or its outline.",
                         icon='MESH_ICOSPHERE')
        layout.prop(mod, "display_percent")
        layout.prop(mod, "display_max")
        layout.label(text="Renders always use all items, in full.", icon='INFO')
        layout.separator()
        col = layout.column(heading="Shadows")
        col.prop(ob, "visible_shadow", text="Cast Shadows")
        sub = layout.column(heading="Near Camera")
        sub.active = ob.visible_shadow
        row = sub.row(align=True)
        row.prop(mod, "use_shadow_distance", text="")
        sub2 = row.row(align=True)
        sub2.active = mod.use_shadow_distance
        sub2.prop(mod, "shadow_distance", text="")
        layout.label(text="Items: %s faces each on average" % _faces_label(mod), icon='MEMORY')
        layout.separator()
        layout.operator("scatter.make_real", icon='DUPLICATE')


# ---------------------------------------------------------------------------
# Physics drop (the operators are C++: editors/physics/physics_drop.cc)
# ---------------------------------------------------------------------------

class PhysicsDropSettings(PropertyGroup):
    shape: EnumProperty(
        name="Shape", description="Collision shape of the falling objects",
        items=[('CONVEX_HULL', "Convex Hull", "Collide with the convex hull of the object"),
               ('BOX', "Box", "Collide with the bounding box"),
               ('SPHERE', "Sphere", "Collide as a sphere (rolls)")])
    friction: FloatProperty(
        name="Friction", description="How much the objects resist sliding",
        default=0.6, min=0.0, soft_max=1.0)
    bounciness: FloatProperty(
        name="Bounciness", description="How much the objects bounce off surfaces",
        default=0.0, min=0.0, soft_max=1.0)
    method: EnumProperty(
        name="Method", description="Spray over the brush, or place one copy per click (Tab switches)",
        items=[('SPRAY', "Spray", "Hold the mouse button to spray copies over the brush circle"),
               ('CLICK', "Click", "One copy per click")])
    brush_size: FloatProperty(
        name="Brush Size",
        description="Radius of the spray brush in pixels (F, Ctrl Wheel or [ ] change it while spraying)",
        default=60.0, min=2.0, max=2000.0, soft_max=500.0, subtype='PIXEL')
    lift: FloatProperty(
        name="Lift", description="Start the copies this far above the surface, 0 places them on it",
        default=0.0, min=0.0, soft_max=2.0, subtype='DISTANCE')
    rate: FloatProperty(
        name="Rate", description="Copies per second while the mouse button is held",
        default=10.0, min=0.1, max=200.0, soft_max=50.0)
    rotation: EnumProperty(
        name="Rotation", description="Start rotation of the copies", default='FULL',
        items=[('KEEP', "Keep", "Copies start with the rotation of their source"),
               ('YAW', "Random Turn", "Copies start turned randomly around Z"),
               ('FULL', "Random", "Copies start at any rotation")])
    random_scale: FloatProperty(
        name="Random Scale", description="Vary the size of the copies by up to this fraction",
        default=0.0, min=0.0, max=0.9, subtype='FACTOR')


def _drop_props(props, settings, spray):
    props.shape = settings.shape
    props.friction = settings.friction
    props.bounciness = settings.bounciness
    if spray:
        props.method = settings.method
        props.brush_size = settings.brush_size
        props.lift = settings.lift
        props.rate = settings.rate
        props.rotation = settings.rotation
        props.random_scale = settings.random_scale


class VIEW3D_PT_scatter_physics_drop(Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Scatter"
    bl_label = "Physics Drop"
    bl_parent_id = "VIEW3D_PT_scatter"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        settings = context.scene.physics_drop
        col = layout.column(align=True)
        _drop_props(col.operator("object.physics_drop", icon='SORT_ASC'), settings, False)
        _drop_props(col.operator("object.physics_drop_spray", icon='BRUSH_DATA'), settings, True)
        layout.label(text="Spray: hold LMB, F resizes the brush, Enter keeps.", icon='INFO')

        layout.use_property_split = True
        layout.use_property_decorate = False
        col = layout.column()
        col.prop(settings, "shape")
        col.prop(settings, "friction")
        col.prop(settings, "bounciness")
        col = layout.column(heading="Spray")
        col.prop(settings, "method", expand=True)
        sub = col.column()
        sub.active = settings.method == 'SPRAY'
        sub.prop(settings, "brush_size")
        sub.prop(settings, "rate")
        col.prop(settings, "lift")
        col.prop(settings, "rotation")
        col.prop(settings, "random_scale")


def rigid_body_menu_func(self, context):
    layout = self.layout
    layout.separator()
    layout.operator("object.physics_drop")
    layout.operator("object.physics_drop_spray")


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
    SCATTER_OT_paint,
    SCATTER_OT_paint_clear,
    SCATTER_OT_map_pattern,
    SCATTER_OT_fill_opposite,
    SCATTER_MT_map_patterns,
    SCATTER_OT_tint_materials,
    SCATTER_OT_edit_items,
    SCATTER_OT_finish_items,
    SCATTER_OT_generated,
    SCATTER_OT_place_items,
    SCATTER_OT_make_real,
    SCATTER_OT_rule_add,
    SCATTER_OT_rule_remove,
    SCATTER_OT_rule_move,
    SCATTER_MT_rule_add,
    SCATTER_UL_rules,
    SCATTER_OT_avoid_add,
    SCATTER_OT_avoid_remove,
    SCATTER_UL_avoids,
    SCATTER_OT_anim_variants,
    SCATTER_OT_anim_variants_remove,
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
    VIEW3D_PT_scatter_items_editor,
    VIEW3D_PT_scatter_camera,
    VIEW3D_PT_scatter_effects,
    VIEW3D_PT_scatter_animation,
    VIEW3D_PT_scatter_material,
    VIEW3D_PT_scatter_display,
    PhysicsDropSettings,
    VIEW3D_PT_scatter_physics_drop,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.scatter_target = PointerProperty(
        type=bpy.types.Object, name="Scatter",
        description="The scatter edited in the Scatter tab when the active object is not one")
    bpy.types.Scene.scatter_paint_mode = EnumProperty(
        name="Brush", items=[('INCLUDE', "Include", "Paint where items go"),
                             ('EXCLUDE', "Exclude", "Paint where no items go")])
    bpy.types.Scene.scatter_brush_radius = FloatProperty(
        name="Brush Size", description="Radius of the brush for painted scatter areas",
        default=2.0, min=0.01, soft_max=50.0, subtype='DISTANCE')
    bpy.types.Scene.physics_drop = PointerProperty(type=PhysicsDropSettings)
    bpy.types.VIEW3D_MT_add.append(add_menu_func)
    bpy.types.VIEW3D_MT_object_rigid_body.append(rigid_body_menu_func)
    bpy.app.handlers.load_pre.append(_clear_running)
    bpy.app.handlers.undo_post.append(_after_undo)
    bpy.app.handlers.redo_post.append(_after_undo)


def unregister():
    bpy.types.VIEW3D_MT_add.remove(add_menu_func)
    bpy.types.VIEW3D_MT_object_rigid_body.remove(rigid_body_menu_func)
    del bpy.types.Scene.physics_drop
    if _clear_running in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.remove(_clear_running)
    for handlers in (bpy.app.handlers.undo_post, bpy.app.handlers.redo_post):
        if _after_undo in handlers:
            handlers.remove(_after_undo)
    del bpy.types.Scene.scatter_target
    del bpy.types.Scene.scatter_brush_radius
    del bpy.types.Scene.scatter_paint_mode
    global _pattern_previews
    if _pattern_previews is not None:
        from bpy.utils import previews
        previews.remove(_pattern_previews)
        _pattern_previews = None
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
