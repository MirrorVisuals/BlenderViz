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

    print("The scene changes")
    ivy.ivy.live = False
    t0 = time.time()
    V.grow(ivy)
    again = time.time() - t0
    check(len(ivy.data.polygons) == stems + leaves, "growing again with nothing changed: same result in %.2f s" % again)
    wall.location.y = 0.2  # The wall moves back 0.2 m; the ivy's stroke stays.
    bpy.context.view_layer.update()
    V.grow(ivy)
    verts = world_verts(ivy)
    inside = [v for v in verts if -2.95 < v.x < 2.95 and 0.07 < v.y < 0.33 and 0.02 < v.z < 2.98]
    on_new = sum(1 for v in verts if -0.1 < v.y < 0.05) / len(verts)
    check(not inside and on_new > 0.3,
          "after the wall moved, the ivy grows on it where it is now (%.0f%% of points at its face)" % (on_new * 100))
    wall.location.y = 0.0
    bpy.context.view_layer.update()
    V.grow(ivy)
    ivy.ivy.live = True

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
    check(mats[:2] == ["Ivy Stem", "Ivy Leaf"] and ivy.data.attributes.get("ivy_random") is not None and
          ivy.data.attributes.get("ivy_color") is not None,
          "stem and leaf materials, a color and a random value per face")

    print("Leaves, stems, gravity")
    per_leaf = {}
    for shape in ('IVY', 'HEART', 'ROUND', 'LONG'):
        ivy.ivy.leaf_shape = shape
        per_leaf[shape] = faces_of(ivy, 1)
    check(all(v > 100 for v in per_leaf.values()), "every leaf shape grows leaves %s" % per_leaf)
    bpy.ops.mesh.primitive_cube_add(size=0.2, location=(0, 5, -5))
    my_leaf = bpy.context.object
    my_leaf.name = "My Leaf"
    my_mat = bpy.data.materials.new("My Leaf Material")
    my_leaf.data.materials.append(my_mat)
    ivy.ivy.leaf_object = my_leaf
    ivy.ivy.leaf_shape = 'CUSTOM'
    custom_faces = sum(1 for p in ivy.data.polygons if ivy.data.materials[p.material_index] == my_mat)
    check(custom_faces > 0 and custom_faces % 6 == 0,
          "Object leaves: a cube per leaf with its own material (%d cubes)" % (custom_faces // 6))
    ivy.ivy.leaf_shape = 'IVY'
    ivy.ivy.leaf_color_a = (1.0, 0.0, 0.0)
    ivy.ivy.leaf_color_b = (1.0, 0.0, 0.0)
    ivy.ivy.stem_color = (0.0, 0.0, 1.0)
    colors = ivy.data.attributes["ivy_color"].data
    leaf_red = all(abs(colors[p.index].color[0] - 1.0) < 1e-4 and colors[p.index].color[1] < 1e-4
                   for p in ivy.data.polygons if p.material_index == 1)
    stem_blue = all(colors[p.index].color[2] > 0.999 and colors[p.index].color[0] < 1e-4
                    for p in ivy.data.polygons if p.material_index == 0)
    check(leaf_red and stem_blue, "leaf colors A and B and the stem color color the faces")
    ivy.ivy.leaf_color_a = (0.012, 0.045, 0.008)
    ivy.ivy.leaf_color_b = (0.05, 0.11, 0.018)
    ivy.ivy.stem_color = (0.09, 0.055, 0.03)
    ivy.ivy.leaves = False
    z0 = sum(v.z for v in world_verts(ivy)) / len(ivy.data.vertices)
    ivy.ivy.gravity = 1.0
    z1 = sum(v.z for v in world_verts(ivy)) / len(ivy.data.vertices)
    check(z1 < z0 - 0.1, "Gravity pulls the branches down (average height %.2f m -> %.2f m)" % (z0, z1))
    ivy.ivy.gravity = 0.0
    ivy.ivy.leaves = True

    print("Flowers and fruit")
    ivy.ivy.fruit = 'FLOWERS'
    check(faces_of(ivy, 2) > 0 and faces_of(ivy, 4) > 0, "Flowers: petals and centers (%d petal faces)" % faces_of(ivy, 2))
    ivy.ivy.fruit = 'GRAPES'
    ivy.ivy.fruit_size = 0.15
    grape_faces = [p for p in ivy.data.polygons if p.material_index == 3]
    check(len(grape_faces) > 200, "Grapes: bunches (%d faces)" % len(grape_faces))
    ivy.ivy.fruit = 'BERRIES'
    check(faces_of(ivy, 3) > 0, "Berries")
    bpy.ops.mesh.primitive_cone_add(radius1=0.05, depth=0.2, location=(0, 6, -5))
    my_fruit = bpy.context.object
    ivy.ivy.fruit_object = my_fruit
    ivy.ivy.fruit = 'CUSTOM'
    n_cone = len(my_fruit.data.polygons)
    last = len(ivy.data.materials) - 1
    fruit_faces = sum(1 for p in ivy.data.polygons if p.material_index == last)
    check(fruit_faces > 0 and fruit_faces % n_cone == 0,
          "Object fruit: %d cones hanging from the stems" % (fruit_faces // n_cone))
    ivy.ivy.fruit_density = 0.0
    no_fruit = len(ivy.data.polygons)
    ivy.ivy.fruit_density = 2.0
    check(len(ivy.data.polygons) > no_fruit, "density 0: no fruit; 2 per meter: %d more faces" %
          (len(ivy.data.polygons) - no_fruit))
    ivy.ivy.fruit = 'NONE'
    ivy.ivy.leaf_object = None
    ivy.ivy.fruit_object = None
    bpy.data.objects.remove(my_leaf)
    bpy.data.objects.remove(my_fruit)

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
