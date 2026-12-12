# SPDX-FileCopyrightText: 2026 Mirror Visuals
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""BlenderViz 360 Tour Editor: import a folder of panoramas, link them, place items, export.

blender -b --factory-startup --python tests/python/bl_viz_tour_editor.py -- <panorama folder> <output folder>
Ends with "RESULT: ALL PASSED".
"""

import bpy
import os
import sys
import json
import math

args = sys.argv[sys.argv.index("--") + 1:]
SRC, OUT = args[0], args[1]
failed = []


def check(name, ok, info=""):
    print("%s: %s %s" % ("PASS" if ok else "FAIL", name, info))
    if not ok:
        failed.append(name)


import viz_tour as vt

tree = bpy.data.node_groups.new("360 Tour", vt.TREE)
check("tree type", tree.bl_idname == vt.TREE and vt.VizTourTree.bl_label == "360 Tour Editor")

# Import every image of the folder (the operator needs a node editor, so do what it does).
names = sorted(f for f in os.listdir(SRC) if os.path.splitext(f)[1].lower() in vt.IMAGE_EXT)
nodes = []
for k, name in enumerate(names):
    n = tree.nodes.new(vt.NODE)
    n.image = bpy.data.images.load(os.path.join(SRC, name))
    n.title = bpy.path.display_name_from_filepath(name)
    nodes.append(n)
check("nodes", len(nodes) >= 3, [n.title for n in nodes])
check("unique uids", len({n.uid for n in nodes}) == len(nodes))

a, b, c = nodes[:3]
vt.connect(tree, a, b)
vt.connect(tree, a, c)
check("hotspots both ways", sorted(h.target for h in a.hotspots) == sorted([b.uid, c.uid])
      and [h.target for h in b.hotspots] == [a.uid] and [h.target for h in c.hotspots] == [a.uid])
check("socket per connection", len(a.outputs) == 3 and not a.outputs[-1].is_linked
      and len(b.inputs) == 2 and len(c.inputs) == 2, (len(a.outputs), len(b.inputs)))

lc = next(l for l in tree.links if l.to_node == c)
lc.from_socket.two_way = False
vt.sync_hotspots(tree)
check("one-way connection", len(c.hotspots) == 0 and c.uid in [h.target for h in a.hotspots])
lc.from_socket.two_way = True

tree.links.remove(next(l for l in tree.links if l.to_node == c))
vt.sync_hotspots(tree)
check("unlink removes hotspots", [h.target for h in a.hotspots] == [b.uid] and len(c.hotspots) == 0
      and len(a.outputs) == 2)
vt.connect(tree, c, a)
check("reverse connection", c.uid in [h.target for h in a.hotspots] and [h.target for h in c.hotspots] == [a.uid])

# Place a hotspot and an info point, a start view, plan pins and north.
a.hotspots[0].yaw, a.hotspots[0].pitch = 1.0, -0.3
inf = a.infos.add()
inf.title, inf.text, inf.yaw, inf.pitch = "Sofa", "<p>Wool</p>", -0.5, -0.2
a.start_yaw = 0.7

# Projection round trip of the 360 view.
class R:
    width, height = 1200, 700
tree.view_yaw, tree.view_pitch, tree.view_fov = 0.4, -0.1, math.radians(80)
p = vt.project(tree, R, 0.6, 0.05)
yaw, pitch = vt.unproject(tree, R, *p)
check("project / unproject", abs(yaw - 0.6) < 1e-6 and abs(pitch - 0.05) < 1e-6, (yaw, pitch))
check("behind is hidden", vt.project(tree, R, 0.4 + math.pi, 0.0) is None)

plan = bpy.data.images.new("plan", 400, 200)
tree.plan_image = plan
a.pin, a.pin_x, a.pin_y, a.north = True, 0.25, 0.5, 0.0
b.pin, b.pin_x, b.pin_y = True, 0.75, 0.5  # due east on the plan
d = vt.plan_direction(tree, a, b)
check("plan direction east = +90", abs(d - math.pi / 2) < 1e-6, d)
plan.filepath_raw = os.path.join(OUT, "_plan_src.png")
os.makedirs(OUT, exist_ok=True)
plan.file_format = 'PNG'
plan.save()

tree.title = "Editor Test"
tree.nodes.active = a
check("export", vt.export_tour(tree, OUT, lambda t, m: print(m)))
with open(os.path.join(OUT, "tour.json"), encoding="utf-8") as f:
    t = json.load(f)
first = t["nodes"][0]
check("start node first", first["name"] == a.title)
check("links exported", sorted(l["nodeId"] for l in first["links"]) ==
      sorted(n["id"] for n in t["nodes"] if n["name"] in (b.title, c.title)))
lk = next(l for l in first["links"] if l["position"]["yaw"] == 1.0)
check("hotspot position", lk["position"]["pitch"] == -0.3)
check("info exported", first["markers"][0]["tooltip"] == "Sofa" and first["markers"][0]["position"]["yaw"] == -0.5)
check("start view", first["data"]["startYaw"] == 0.7)
check("map pin", first["map"]["x"] == 100.0 and first["map"]["y"] == 100.0, first["map"])
check("unpinned node hidden on map", any(n["map"] is False for n in t["nodes"]))
check("files", all(os.path.isfile(os.path.join(OUT, n["panorama"])) and os.path.isfile(os.path.join(OUT, n["thumbnail"]))
                   for n in t["nodes"]) and os.path.isfile(os.path.join(OUT, "index.html")))

print("RESULT: ALL PASSED" if not failed else "RESULT: FAILED " + ", ".join(failed))
