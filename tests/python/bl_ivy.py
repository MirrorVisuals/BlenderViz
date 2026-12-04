# SPDX-License-Identifier: GPL-2.0-or-later
"""
Tests for the ivy (viz_ivy.py): growing from a stroke on a wall, staying out of the wall,
climbing, leaves, settings, moving the ivy, save and open.

  blender -b --factory-startup --python tests/python/bl_ivy.py
"""

import math
import os
import sys
import tempfile
import time
import traceback

import bpy
from mathutils import Vector

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "scripts",
                                "startup"))
import viz_ivy as V  # noqa: E402

failures = []
TMP = tempfile.mkdtemp(prefix="ivy_")


def check(cond, msg):
    print(("  ok    " if cond else "  FAIL  ") + msg, flush=True)
    if not cond:
        failures.append(msg)


def world_verts(ob):
    mw = ob.matrix_world
    return [mw @ v.co for v in ob.data.vertices]


def faces_of(ob, mat):
    return sum(1 for p in ob.data.polygons if p.material_index == mat)


try:
    print("Grow on a wall")
    bpy.ops.wm.read_factory_settings(use_empty=True)
    # A wall 6 m long, 0.3 m thick, 3 m high, on a ground plane; the wall's face is at y = -0.15.
    bpy.ops.mesh.primitive_cube_add(size=1, location=(0, 0, 1.5))
    wall = bpy.context.object
    wall.name = "Wall"
    wall.scale = (6, 0.3, 3)
    bpy.ops.object.transform_apply(scale=True)
    bpy.ops.mesh.primitive_plane_add(size=20)
    ivy = V.new_ivy(bpy.context)
    stroke = [(Vector((x * 0.1 - 2.0, -0.15, 0.3 + 0.05 * math.sin(x * 0.3))), Vector((0, -1, 0)))
              for x in range(41)]
    V.add_stroke(ivy, stroke)
    t0 = time.time()
    n = V.grow(ivy, bpy.context.evaluated_depsgraph_get())
    took = time.time() - t0
    stems, leaves = faces_of(ivy, 0), faces_of(ivy, 1)
    check(n > 5 and stems > 100 and leaves > 100,
          "a 4 m stroke grows %d stems, %d stem faces and %d leaf faces in %.2f s" % (n, stems, leaves, took))
    verts = world_verts(ivy)
    inside = [v for v in verts if -2.95 < v.x < 2.95 and -0.13 < v.y < 0.13 and 0.02 < v.z < 2.98]
    check(len(inside) == 0, "nothing grows inside the wall (%d of %d points inside)" % (len(inside), len(verts)))
    top = max(v.z for v in verts)
    check(top > 0.8, "the branches climb the wall (up to %.2f m from a stroke at 0.3 m)" % top)
    near = sum(1 for v in verts if v.y < -0.12 and v.y > -0.6) / max(len(verts), 1)
    check(near > 0.8, "the ivy holds to the wall's face (%.0f%% of points within 0.45 m)" % (near * 100))

    print("Settings")
    ivy.ivy.live = False
    before = len(ivy.data.polygons)
    V.grow(ivy)
    check(len(ivy.data.polygons) == before, "the same seed grows the same ivy (%d faces)" % before)
    ivy.ivy.live = True
    ivy.ivy.seed = 3
    check(len(ivy.data.polygons) != before, "changing a setting grows it again (Live Update)")
    ivy.ivy.leaves = False
    check(faces_of(ivy, 1) == 0 and faces_of(ivy, 0) > 0, "Leaves off: stems only")
    ivy.ivy.leaves = True
    l1 = faces_of(ivy, 1)
    ivy.ivy.leaf_density = 60.0
    l2 = faces_of(ivy, 1)
    check(1.6 < l2 / max(l1, 1) < 2.4, "twice the leaf density, about twice the leaves (%d -> %d)" % (l1, l2))
    ivy.ivy.leaf_density = 30.0
    ivy.ivy.length = 0.3
    short_top = max(v.z for v in world_verts(ivy))
    ivy.ivy.length = 2.5
    long_top = max(v.z for v in world_verts(ivy))
    check(long_top > short_top + 0.3, "longer branches reach higher (%.2f m -> %.2f m)" % (short_top, long_top))
    ivy.ivy.length = 1.2
    ivy.ivy.climb = 0.0
    ivy.ivy.climb = 0.45
    mats = [m.name for m in ivy.data.materials]
    check(mats == ["Ivy Stem", "Ivy Leaf"] and ivy.data.attributes.get("ivy_random") is not None,
          "stem and leaf materials, and a random value per leaf for its color")

    print("Hanging where nothing holds it")
    bpy.ops.mesh.primitive_cube_add(size=1, location=(0, 10, 2.0))
    ledge = bpy.context.object
    ledge.scale = (4, 0.4, 0.1)
    bpy.ops.object.transform_apply(scale=True)
    hang = V.new_ivy(bpy.context)
    hang.ivy.climb = 0.0
    V.add_stroke(hang, [(Vector((x * 0.1 - 1.5, 10.0, 2.05)), Vector((0, 0, 1))) for x in range(31)])
    V.grow(hang)
    low = min(v.z for v in world_verts(hang))
    check(low < 1.7, "on a ledge with nothing below, branches hang down (to %.2f m from 2.05 m)" % low)

    print("Move the ivy, save and open")
    c0 = sum(world_verts(ivy), Vector()) / len(ivy.data.vertices)
    ivy.location = (0, 0, 0.5)
    bpy.context.view_layer.update()
    V.grow(ivy)
    c1 = sum(world_verts(ivy), Vector()) / len(ivy.data.vertices)
    check(abs((c1 - c0).z - 0.5) < 0.25, "moving the ivy moves its strokes (%.2f m up)" % (c1 - c0).z)
    ivy.location = (0, 0, 0)
    bpy.context.view_layer.update()
    V.grow(ivy)
    ref = len(ivy.data.polygons)
    path = os.path.join(TMP, "ivy.blend")
    bpy.ops.wm.save_as_mainfile(filepath=path)
    bpy.ops.wm.open_mainfile(filepath=path)
    ivy = bpy.data.objects["Ivy"]
    check(ivy.ivy.is_ivy and len(ivy.get("ivy_strokes", [])) == 1 and len(ivy.data.polygons) == ref,
          "save and open keep the ivy, its stroke and settings")
    V.grow(ivy)
    check(len(ivy.data.polygons) == ref, "and it grows the same again after opening")
    bpy.ops.object.select_all(action='DESELECT')
    ivy.select_set(True)
    bpy.context.view_layer.objects.active = ivy
    bpy.ops.object.ivy_remove_stroke()
    check(len(ivy.data.polygons) == 0 and len(ivy.get("ivy_strokes", [])) == 0,
          "Remove Last Stroke removes it")
except Exception:
    check(False, "the test ran to the end:\n" + traceback.format_exc())

if failures:
    print("\n%d FAILED:" % len(failures))
    for f in failures:
        print("  " + f.splitlines()[0][:300])
    print("RESULT: FAILED")
    sys.exit(1)
print("\nRESULT: ALL PASSED")
