# SPDX-FileCopyrightText: 2026 Mirror Visuals
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""BlenderViz 360 Tour: two rooms with a doorway, three cameras, an info point and a highlight.

blender -b --factory-startup --python tests/python/bl_viz_tour.py -- <output folder>
Ends with "RESULT: ALL PASSED".
"""

import bpy
import os
import sys
import json
import math

OUT = sys.argv[sys.argv.index("--") + 1] if "--" in sys.argv else os.path.join(os.environ.get("TEMP", "/tmp"), "viz_tour")
failed = []


def check(name, ok, info=""):
    print("%s: %s %s" % ("PASS" if ok else "FAIL", name, info))
    if not ok:
        failed.append(name)


def mat(name, col, emit=0.0):
    m = bpy.data.materials.new(name)
    b = m.node_tree.nodes["Principled BSDF"]
    b.inputs["Base Color"].default_value = (*col, 1)
    if emit:
        b.inputs["Emission Color"].default_value = (*col, 1)
        b.inputs["Emission Strength"].default_value = emit
    m.diffuse_color = (*col, 1)
    return m


def box(name, loc, size, m):
    bpy.ops.mesh.primitive_cube_add(location=loc)
    o = bpy.context.object
    o.name, o.scale = name, (size[0] / 2, size[1] / 2, size[2] / 2)
    o.data.materials.append(m)
    return o


bpy.ops.wm.read_factory_settings(use_empty=True)
sc = bpy.context.scene
wall, floor = mat("wall", (0.8, 0.78, 0.72)), mat("floor", (0.45, 0.3, 0.2))
box("Floor", (6, 3, -0.05), (12, 6, 0.1), floor)
box("Ceiling", (6, 3, 2.85), (12, 6, 0.1), wall)
box("W_S", (6, -0.05, 1.4), (12, 0.1, 2.8), wall)
box("W_N", (6, 6.05, 1.4), (12, 0.1, 2.8), wall)
box("W_W", (-0.05, 3, 1.4), (0.1, 6, 2.8), wall)
box("W_E", (12.05, 3, 1.4), (0.1, 6, 2.8), wall)
box("Mid_a", (6, 1.0, 1.4), (0.1, 2.0, 2.8), wall)
box("Mid_b", (6, 4.5, 1.4), (0.1, 3.0, 2.8), wall)  # doorway y 2..3, 2 m high
box("Mid_top", (6, 2.5, 2.4), (0.1, 1.0, 0.8), wall)
box("Sofa", (2, 5, 0.4), (2.5, 0.9, 0.8), mat("sofa", (0.1, 0.3, 0.6)))
# Orientation probe: red emissive sphere straight +X of the first camera, at eye height.
bpy.ops.mesh.primitive_uv_sphere_add(radius=0.25, location=(5.0, 2.5, 1.6))
bpy.context.object.data.materials.append(mat("red", (1, 0, 0), 3))
for x in (3, 9):
    bpy.ops.object.light_add(type='POINT', location=(x, 3, 2.5))
    bpy.context.object.data.energy = 300


def cam(name, loc, rotz):
    c = bpy.data.objects.new(name, bpy.data.cameras.new(name))
    sc.collection.objects.link(c)
    c.location, c.rotation_euler = loc, (math.radians(90), 0, math.radians(rotz))
    c.select_set(True)
    return c


cams = [cam("A_Living", (3, 2.5, 1.6), 0), cam("B_Kitchen", (9, 2.5, 1.6), 90), cam("C_Corner", (1, 1, 1.6), -45)]
bpy.ops.viz_tour.add_selected()
cams[0].viz_tour.title = "Living Room"
check("order", [c.viz_tour.order for c in cams] == [0, 1, 2])

sc.cursor.location = (2, 5.5, 1.2)
bpy.ops.viz_tour.add_marker(kind='INFO')
bpy.context.object.viz_tour.title = "Sofa"
sc.cursor.location = (11.94, 3, 1.4)
bpy.ops.viz_tour.add_marker(kind='HL')
h = bpy.context.object
h.rotation_euler, h.scale = (0, 0, math.radians(90)), (2, 1, 1.2)
h.viz_tour.title = "Feature wall"

p = sc.viz_tour
p.output_dir, p.resolution, p.samples, p.tour_title = OUT, '1024', 16, "Test Tour"
sc.cycles.device = 'CPU'
check("export", bpy.ops.viz_tour.render_export() == {'FINISHED'})

with open(os.path.join(OUT, "tour.json"), encoding="utf-8") as f:
    t = json.load(f)
nodes = {n["id"]: n for n in t["nodes"]}
check("nodes", list(nodes) == ["living-room", "b_kitchen", "c_corner"], list(nodes))
links = {k: sorted(l["nodeId"] for l in n["links"]) for k, n in nodes.items()}
check("links through doorway", links["living-room"] == ["b_kitchen", "c_corner"], links)
check("no link through wall", links["b_kitchen"] == ["living-room"], links)
lk = next(l for l in nodes["b_kitchen"]["links"] if l["nodeId"] == "living-room")["position"]
check("hotspot on floor", abs(lk["yaw"] + math.pi / 2) < 1e-3 and abs(lk["pitch"] - math.atan2(-1.58, 6)) < 1e-3, lk)
check("info seen from living room", [m["id"] for m in nodes["living-room"]["markers"]] == ["info-0"])
check("highlight seen from kitchen", [m["id"] for m in nodes["b_kitchen"]["markers"]] == ["hl-0"])
check("start yaw", abs(nodes["b_kitchen"]["data"]["startYaw"] + math.pi / 2) < 1e-3)

# Panorama orientation: the red probe at yaw +90 degrees lands at u = 0.75 on the horizon.
img = bpy.data.images.load(os.path.join(OUT, "panos", "living-room.jpg"))
W, H = img.size
px = img.pixels[:]
reds = [(i % W, i // W) for i in range(W * H) if px[i * 4] - max(px[i * 4 + 1], px[i * 4 + 2]) > 0.3]
u = sum(x for x, _ in reds) / max(len(reds), 1) / W
v = sum(y for _, y in reds) / max(len(reds), 1) / H
check("panorama orientation", reds and abs(u - 0.75) < 0.02 and abs(v - 0.5) < 0.03, "u=%.3f v=%.3f" % (u, v))

# Plan: the middle wall is cut (dark), the doorway is open (floor colour).
plan = bpy.data.images.load(os.path.join(OUT, "floorplan.png"))
PW, PH = plan.size
pp = plan.pixels[:]
ma, mb = nodes["living-room"]["map"], nodes["b_kitchen"]["map"]  # cameras at x 3 and 9, y 2.5
scale = (mb["x"] - ma["x"]) / 6.0


def at(x, y):
    px_x = int(ma["x"] + (x - 3) * scale)
    px_y = int(ma["y"] - (y - 2.5) * scale)  # image rows go down, Blender's pixel rows go up
    i = px_x + (PH - 1 - px_y) * PW
    return pp[i * 4:i * 4 + 3]


check("plan wall cut", max(at(6.0, 1.0)) < 0.2, at(6.0, 1.0))
check("plan doorway open", max(at(6.0, 2.5)) > 0.2, at(6.0, 2.5))
check("viewer", os.path.getsize(os.path.join(OUT, "index.html")) > 1000)

print("RESULT: ALL PASSED" if not failed else "RESULT: FAILED " + ", ".join(failed))
