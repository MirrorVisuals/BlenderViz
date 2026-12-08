# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: Apache-2.0

# Bezier Line, built in: C++ operators (editors/curve/editcurve_bezier_*.cc) with their settings in
# ToolSettings.bezier_line, and the UI in scripts/startup/viz_bezier_line.py. Its menu entries and keys
# are there, the shapes and the edit tools work, and the old "bezier_line" extension is not loaded.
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
for idname in ("freehand", "circle", "arc", "rectangle", "ngon",
               "fillet", "chamfer", "refine", "outline"):
    check(hasattr(bpy.types, "CURVE_OT_bezier_line_" + idname) or ("bezier_line_" + idname) in dir(bpy.ops.curve),
          "operator curve.bezier_line_" + idname)
check(hasattr(bpy.types, "VIEW3D_PT_bezier_line") and hasattr(bpy.types, "VIEW3D_PT_bezier_line_edit"),
      "sidebar panels")
check(scene.tool_settings.bezier_line is not None, "tool settings")
check(not hasattr(scene, "bezier_line_settings"), "no Python settings on the scene")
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


bpy.ops.mesh.primitive_plane_add(size=4.0, location=(5.0, 0.0, 1.0), rotation=(0.0, 0.0, 0.3))
floor = bpy.context.object
floor.name = "Floor"
ts = scene.tool_settings.bezier_line
ts.origin_mode, ts.align_mode = 'SURFACE', 'OBJECT'
result, line = new_curve(bpy.ops.curve.bezier_line_rectangle, width=2.0, height=2.0, center=(5.0, 0.0, 1.0),
                         anchor_name="Floor")
check(result == {'FINISHED'} and line is not None and line.type == 'CURVE', "curve object from a shape")
if line:
    spline = line.data.splines[0]
    check(spline.use_cyclic_u and len(spline.bezier_points) == 4, "closed, 4 points")
    check(all(p.handle_left_type == 'VECTOR' and p.handle_right_type == 'VECTOR'
              for p in spline.bezier_points), "straight segments (vector handles)")
    world = sorted(tuple(round(c, 4) for c in line.matrix_world @ p.co) for p in spline.bezier_points)
    check(world == sorted([(4.0, -1.0, 1.0), (6.0, -1.0, 1.0), (6.0, 1.0, 1.0), (4.0, 1.0, 1.0)]),
          "points where they were placed (%s)" % world)
    check(bpy.context.object == line and line.select_get(), "the new curve is active and selected")
    check(all(abs(a - b) < 1e-5 for ra, rb in zip(line.matrix_world.to_3x3(), floor.matrix_world.to_3x3())
              for a, b in zip(ra, rb)), "Align: Surface Object takes the floor's axes")
ts.parent_to_surface = True
result, child = new_curve(bpy.ops.curve.bezier_line_circle, radius=0.5, center=(5.0, 0.0, 1.0), anchor_name="Floor")
check(child is not None and child.parent == floor, "Parent to Surface Object")
ts.parent_to_surface = False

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

print("Fillet and chamfer")
import viz_bezier_line as _bl
check(not hasattr(_bl, "BEZIER_LINE_GGT_corner_panel"), "no floating panel: Fillet uses Blender's own redo panel")
for _name in ("blender_default.py", "industry_compatible_data.py"):
    _path = os.path.join(bpy.utils.system_resource('SCRIPTS'), "presets", "keyconfig", "keymap_data", _name)
    _text = open(_path, encoding="utf-8").read()
    check("(\"curve.bezier_line_fillet\", {\"type\": 'B', \"value\": 'PRESS', \"ctrl\": True}" in _text,
          "Ctrl+B fillets in curve Edit Mode (%s)" % _name)
result, box = new_curve(bpy.ops.curve.bezier_line_rectangle, width=4.0, height=2.0, from_center=True)
if box:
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
    r = bpy.ops.curve.bezier_line_fillet(amount=0.5, interactive=False)
    check(r == {'FINISHED'} and len(pts()) == 5, "Fillet rounds one corner (%d points)" % len(pts()))
    select_near(corners[2])
    r = bpy.ops.curve.bezier_line_chamfer(amount=0.3, interactive=False)
    check(r == {'FINISHED'} and len(pts()) == 6, "Chamfer cuts another (%d points)" % len(pts()))
    straight = [p for p in pts() if p.handle_left_type == 'VECTOR' and p.handle_right_type == 'VECTOR']
    check(len(straight) >= 3, "the cut and the untouched corners stay straight")
    bpy.ops.curve.select_all(action='SELECT')
    r = bpy.ops.curve.bezier_line_fillet(amount=0.25, measure='DISTANCE', interactive=False)
    check(r == {'FINISHED'} and len(pts()) == 10,
          "Fillet by distance rounds the two sharp corners and the chamfer's two (%d points)" % len(pts()))
    bpy.ops.object.mode_set(mode='OBJECT')

print("Outline in the spline's own plane")
result, wall = new_curve(bpy.ops.curve.bezier_line_rectangle, width=4.0, height=2.0, from_center=True)
if wall:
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
    bpy.ops.curve.bezier_line_outline(distance=0.25, center=False, close_ends=True, interactive=False)
    sp = wall.data.splines
    ys = [abs(q.co.y) for s_ in sp for q in s_.bezier_points]
    zs = sorted({round(abs(q.co.z), 4) for s_ in sp for q in s_.bezier_points})
    check(len(sp) == 2 and max(ys) < 1e-4, "the outline stays in the wall's plane (%d splines, max y %.4f)" % (len(sp), max(ys)))
    check(zs == [1.0, 1.25] or zs == [0.75, 1.0], "offset by 0.25 within the wall (%s)" % zs)
    bpy.ops.object.mode_set(mode='OBJECT')

print("Outline both ways")
result, ring = new_curve(bpy.ops.curve.bezier_line_rectangle, width=4.0, height=2.0, from_center=True)
if ring:
    for ob in bpy.context.view_layer.objects:
        ob.select_set(False)
    bpy.context.view_layer.objects.active = ring
    ring.select_set(True)
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.curve.select_all(action='SELECT')
    bpy.ops.curve.bezier_line_outline(distance=0.6, center=True, interactive=False)
    bpy.ops.object.mode_set(mode='OBJECT')

    def width(s):
        xs = [p.co.x for p in s.bezier_points]
        return max(xs) - min(xs)
    widths = sorted(width(s) for s in ring.data.splines)
    check(len(widths) == 2 and abs(widths[0] - 3.4) < 1e-4 and abs(widths[1] - 4.6) < 1e-4,
          "Center: 0.3 each way (%s)" % widths)

print("The old extension is not loaded on top of it")
check(addon_utils.enable("bl_ext.user_default.bezier_line") is None, "enabling the extension is refused")
check("bezier_line_draw" in dir(bpy.ops.curve), "built-in tool still there")

if failures:
    print("\n%d FAILED:" % len(failures))
    for f in failures:
        print("  " + f)
    print("RESULT: FAILED")
    sys.exit(1)
print("\nRESULT: ALL PASSED")
