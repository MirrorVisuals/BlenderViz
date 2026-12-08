# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: Apache-2.0

# Bezier Line, built in (scripts/startup/viz_bezier_line.py): it is loaded at startup without being
# enabled, its menu entries and key are there, the shapes and the edit tools work, and the old
# "bezier_line" extension is not loaded on top of it.
# ./blender.bin --background --factory-startup --python tests/python/bl_bezier_line.py
import os
import sys

import addon_utils
import bpy
from mathutils import Vector

failures = []


def check(cond, msg):
    print(("  ok    " if cond else "  FAIL  ") + msg)
    if not cond:
        failures.append(msg)


bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene

print("Loaded at startup")
check(bpy.ops.curve.bezier_line_draw.get_rna_type().identifier == "CURVE_OT_bezier_line_draw",
      "curve.bezier_line_draw (C)")
for idname in ("commit", "freehand", "circle", "arc", "rectangle", "ngon",
               "fillet", "chamfer", "refine", "outline"):
    check(hasattr(bpy.types, "CURVE_OT_bezier_line_" + idname) or ("bezier_line_" + idname) in dir(bpy.ops.curve),
          "operator curve.bezier_line_" + idname)
check(hasattr(bpy.types, "VIEW3D_PT_bezier_line") and hasattr(bpy.types, "VIEW3D_PT_bezier_line_edit"),
      "sidebar panels")
check(scene.bezier_line_settings is not None, "scene settings")
check("viz_bezier_line" not in bpy.context.preferences.addons, "not an add-on to enable")
draw_funcs = getattr(bpy.types.VIEW3D_MT_curve_add.draw, "_draw_funcs", [])
check(any(getattr(f, "__module__", "") == "viz_bezier_line" for f in draw_funcs), "Add > Curve menu entries")

print("Toolbar tool")
from bl_ui.space_toolsystem_toolbar import VIEW3D_PT_tools_active  # noqa: E402


def tool_ids(items):
    for item in items:
        if hasattr(item, "idname"):
            yield item.idname
        elif isinstance(item, tuple):
            yield from tool_ids(item)


object_tools = set(tool_ids(VIEW3D_PT_tools_active._tools['OBJECT']))
for tool in ("bezier_line", "bezier_line_curve", "bezier_line_circle", "bezier_line_arc", "bezier_line_rectangle", "bezier_line_ngon"):
    check("builtin." + tool in object_tools, "%s tool in the Object Mode toolbar" % tool)
group = next((item for item in VIEW3D_PT_tools_active._tools['OBJECT']
              if isinstance(item, tuple) and not hasattr(item, "idname")
              and any(getattr(t, "idname", "") == "builtin.bezier_line" for t in item)), None)
check(group is not None and len(group) == 6, "the Bezier Line tools are one toolbar group (a flyout)")
check(hasattr(bpy.types, "VIEW3D_PT_bezier_line_tool_settings"), "tool options popover")

print("Key in the default keymap")
path = os.path.join(bpy.utils.system_resource('SCRIPTS'),
                    "presets", "keyconfig", "keymap_data", "blender_default.py")
with open(path, encoding="utf-8") as f:
    data = f.read()
found = False
kc = bpy.context.window_manager.keyconfigs.default
km = kc.keymaps.get("Object Mode") if kc else None
if km is not None and len(km.keymap_items):
    found = any(k.idname == "curve.bezier_line_draw" and k.type == 'L' and k.shift and k.alt
                for k in km.keymap_items)
else:
    # No key configuration in background mode: read the keymap data itself.
    found = '("curve.bezier_line_draw", {"type": \'L\', "value": \'PRESS\', "shift": True, "alt": True}' in data
check(found, "Shift+Alt+L draws a line in Object Mode")
tool_km = kc.keymaps.get("3D View Tool: Object, Bezier Line") if kc else None
check((tool_km is not None and any(k.idname == "curve.bezier_line_draw" for k in tool_km.keymap_items))
      or '("Line", "curve.bezier_line_draw")' in data, "the tool's click keymap")
check(all('("' + label + '", "curve.bezier_line_' + op + '")' in data
          for label, op in (("Curve", "freehand"), ("Circle", "circle"), ("Arc", "arc"),
                            ("Rectangle", "rectangle"), ("NGon", "ngon"))),
      "click keymaps of the shape tools")
check(all("from_tool" in getattr(bpy.ops.curve, "bezier_line_" + op).get_rna_type().properties
          for op in ("freehand", "circle", "arc", "rectangle", "ngon")), "shape tools start with the click")

print("Line (what the C tool hands over)")


def new_curve(op, **props):
    before = set(bpy.data.objects)
    result = op(**props)
    new = [ob for ob in bpy.data.objects if ob not in before]
    return result, (new[0] if new else None)


bpy.ops.mesh.primitive_plane_add(size=4.0, location=(5.0, 0.0, 1.0))
floor = bpy.context.object
floor.name = "Floor"
square = [(4.0, -1.0, 1.0), (6.0, -1.0, 1.0), (6.0, 1.0, 1.0), (4.0, 1.0, 1.0)]
result, line = new_curve(
    bpy.ops.curve.bezier_line_commit,
    points=[{"name": "", "co": co, "object": "Floor", "normal": (0.0, 0.0, 1.0), "has_normal": True}
            for co in square],
    cyclic=True)
check(result == {'FINISHED'} and line is not None and line.type == 'CURVE', "line from points")
if line:
    spline = line.data.splines[0]
    check(spline.use_cyclic_u and len(spline.bezier_points) == 4, "closed, 4 points")
    check(all(p.handle_left_type == 'VECTOR' and p.handle_right_type == 'VECTOR'
              for p in spline.bezier_points), "straight segments (vector handles)")
    world = [line.matrix_world @ p.co for p in spline.bezier_points]
    check(all((a - Vector(b)).length < 1e-5 for a, b in zip(world, square)), "points where they were placed")
    check(bpy.context.object == line and line.select_get(), "the new line is active and selected")
result, _none = new_curve(bpy.ops.curve.bezier_line_commit, points=[{"name": "", "co": (0.0, 0.0, 0.0), "object": "",
                                                     "normal": (0.0, 0.0, 0.0), "has_normal": False}])
check(result == {'CANCELLED'}, "one point makes no line")

print("Shapes")


result, circle = new_curve(bpy.ops.curve.bezier_line_circle, radius=2.0)
check(result == {'FINISHED'} and circle is not None and circle.type == 'CURVE', "circle")
if circle:
    spline = circle.data.splines[0]
    check(spline.use_cyclic_u, "circle is closed")
    co = [circle.matrix_world @ p.co for p in spline.bezier_points]
    check(all(abs(v.length - 2.0) < 1e-4 for v in co), "circle points on the radius")

result, rect = new_curve(bpy.ops.curve.bezier_line_rectangle, width=4.0, height=2.0, from_center=True)
check(result == {'FINISHED'} and rect is not None, "rectangle")
if rect:
    points = rect.data.splines[0].bezier_points
    check(len(points) == 4, "rectangle has 4 corners (%d)" % len(points))
    xs = [(rect.matrix_world @ p.co).x for p in points]
    check(abs(max(xs) - min(xs) - 4.0) < 1e-4, "rectangle width 4")

result, ngon = new_curve(bpy.ops.curve.bezier_line_ngon, radius=1.0, sides=7)
check(result == {'FINISHED'} and ngon is not None and len(ngon.data.splines[0].bezier_points) == 7,
      "ngon with 7 sides")

print("Edit tools")
if rect:
    for ob in bpy.context.view_layer.objects:
        ob.select_set(False)
    bpy.context.view_layer.objects.active = rect
    rect.select_set(True)
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.curve.select_all(action='SELECT')
    result = bpy.ops.curve.bezier_line_fillet(amount=0.25, interactive=False)
    bpy.ops.object.mode_set(mode='OBJECT')
    count = len(rect.data.splines[0].bezier_points)
    check(result == {'FINISHED'} and count == 8, "fillet splits the 4 corners in two (%d points)" % count)

    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.curve.select_all(action='SELECT')
    result = bpy.ops.curve.bezier_line_outline(distance=0.5, interactive=False)
    bpy.ops.object.mode_set(mode='OBJECT')
    check(result == {'FINISHED'} and len(rect.data.splines) == 2,
          "outline adds a second spline (%d splines)" % len(rect.data.splines))

print("Live corners that reset after each drag")
import viz_bezier_line as _bl
check(not hasattr(_bl, "BEZIER_LINE_GGT_corner_panel"), "no floating panel: Fillet uses Blender's own redo panel")
import os as _os
for _name in ("blender_default.py", "industry_compatible_data.py"):
    _path = _os.path.join(bpy.utils.system_resource('SCRIPTS'), "presets", "keyconfig", "keymap_data", _name)
    _text = open(_path, encoding="utf-8").read()
    check("(\"curve.bezier_line_fillet\", {\"type\": 'B', \"value\": 'PRESS', \"ctrl\": True}" in _text,
          "Ctrl+B fillets in curve Edit Mode (%s)" % _name)
result, box = new_curve(bpy.ops.curve.bezier_line_rectangle, width=4.0, height=2.0, from_center=True)
if box:
    import viz_bezier_line as bl
    cfg = scene.bezier_line_settings
    cfg.fillet_measure = 'RADIUS'
    for ob in bpy.context.view_layer.objects:
        ob.select_set(False)
    bpy.context.view_layer.objects.active = box
    box.select_set(True)
    corners = [p.co.copy() for p in box.data.splines[0].bezier_points]
    bpy.ops.object.mode_set(mode='EDIT')

    def pts():
        return box.data.splines[0].bezier_points

    def select_near(co):
        bpy.ops.curve.select_all(action='DESELECT')
        best = min(pts(), key=lambda p: (p.co - co).length)
        best.select_control_point = True

    select_near(corners[0])
    check(abs(cfg.corner_fillet) < 1e-9, "Fillet reads 0")
    cfg.corner_fillet = 0.5
    check(len(pts()) == 5 and abs(cfg.corner_fillet - 0.5) < 1e-4,
          "while dragging: 0.5 rounds the corner (%d points, %.4f)" % (len(pts()), cfg.corner_fillet))
    cfg.corner_fillet = 0.2
    check(len(pts()) == 5 and abs(cfg.corner_fillet - 0.2) < 1e-4,
          "each step of one drag replaces the last (%d points, %.4f)" % (len(pts()), cfg.corner_fillet))
    bl.end_edit_session()
    check(abs(cfg.corner_fillet) < 1e-9 and len(pts()) == 5, "when the drag ends the value is 0 again, the corner stays round")
    check(bl.CORNER_KEY not in box.data, "nothing is remembered on the curve")
    select_near(corners[2])
    cfg.corner_chamfer = 0.3
    bl.end_edit_session()
    check(len(pts()) == 6 and abs(cfg.corner_chamfer) < 1e-9, "Chamfer on another corner, then 0 again (%d points)" % len(pts()))
    bpy.ops.curve.select_all(action='SELECT')
    r = bpy.ops.curve.bezier_line_fillet(amount=0.25, interactive=False)
    check(r == {'FINISHED'} and len(pts()) == 10 and bl.CORNER_KEY not in box.data,
          "Fillet operator rounds the two sharp corners, nothing remembered (%d points)" % len(pts()))
    bpy.ops.object.mode_set(mode='OBJECT')

print("Outline in the spline's own plane")
result, wall = new_curve(bpy.ops.curve.bezier_line_rectangle, width=4.0, height=2.0, from_center=True)
if wall:
    cfg = scene.bezier_line_settings
    cfg.outline_center = False
    cfg.outline_close_ends = True
    for ob in bpy.context.view_layer.objects:
        ob.select_set(False)
    bpy.context.view_layer.objects.active = wall
    wall.select_set(True)
    bpy.ops.object.mode_set(mode='EDIT')
    # stand the rectangle up in the XZ plane, as if drawn on a wall, with the object unrotated
    for q in wall.data.splines[0].bezier_points:
        for attr in ("co", "handle_left", "handle_right"):
            v = getattr(q, attr).copy()
            setattr(q, attr, Vector((v.x, 0.0, v.y)))
    bpy.ops.curve.select_all(action='SELECT')
    cfg.outline_live = 0.25
    sp = wall.data.splines
    ys = [abs(q.co.y) for s_ in sp for q in s_.bezier_points]
    zs = sorted({round(abs(q.co.z), 4) for s_ in sp for q in s_.bezier_points})
    check(len(sp) == 2 and max(ys) < 1e-4, "the outline stays in the wall's plane (%d splines, max y %.4f)" % (len(sp), max(ys)))
    check(zs == [1.0, 1.25] or zs == [0.75, 1.0], "offset by 0.25 within the wall (%s)" % zs)
    bl.end_edit_session()
    bpy.ops.object.mode_set(mode='OBJECT')

print("Live outline")
result, ring = new_curve(bpy.ops.curve.bezier_line_rectangle, width=4.0, height=2.0, from_center=True)
if ring:
    cfg = scene.bezier_line_settings
    cfg.outline_center = False
    cfg.outline_close_ends = True
    for ob in bpy.context.view_layer.objects:
        ob.select_set(False)
    bpy.context.view_layer.objects.active = ring
    ring.select_set(True)
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.curve.select_all(action='SELECT')
    check(abs(cfg.outline_live) < 1e-9, "Outline reads 0 before")
    cfg.outline_live = 0.5
    sp = ring.data.splines
    check(len(sp) == 2, "Outline 0.5 adds the offset copy (%d splines)" % len(sp))
    def width(s):
        xs = [p.co.x for p in s.bezier_points]
        return max(xs) - min(xs)
    widths = sorted(width(s) for s in sp)
    check(len(widths) == 2 and abs(widths[1] - widths[0] - 1.0) < 1e-4, "0.5 on each side (%s)" % widths)
    cfg.outline_live = 0.3
    widths = sorted(width(s) for s in ring.data.splines)
    check(len(widths) == 2 and abs(widths[1] - widths[0] - 0.6) < 1e-4 and abs(cfg.outline_live - 0.3) < 1e-6,
          "dragging on changes the same outline, not a new one (%s)" % widths)
    cfg.outline_center = True
    widths = sorted(width(s) for s in ring.data.splines)
    check(len(widths) == 2 and abs(widths[0] - 3.7) < 1e-4 and abs(widths[1] - 4.3) < 1e-4,
          "Center splits it both ways, live (%s)" % widths)
    check(not cfg.outline_close_ends, "Center switches Close Ends off")
    cfg.outline_close_ends = True
    check(not cfg.outline_center, "and Close Ends switches Center off")
    cfg.outline_close_ends = False
    cfg.outline_center = False
    cfg.outline_live = 0.0
    check(len(ring.data.splines) == 1 and abs(width(ring.data.splines[0]) - 4.0) < 1e-4, "0 removes it")
    bpy.ops.object.mode_set(mode='OBJECT')

print("The old extension is not loaded on top of it")
check(addon_utils.enable("bl_ext.user_default.bezier_line") is None, "enabling the extension is refused")
check(hasattr(bpy.types, "CURVE_OT_bezier_line_commit"), "built-in tool still there")

if failures:
    print("\n%d FAILED:" % len(failures))
    for f in failures:
        print("  " + f)
    print("RESULT: FAILED")
    sys.exit(1)
print("\nRESULT: ALL PASSED")
