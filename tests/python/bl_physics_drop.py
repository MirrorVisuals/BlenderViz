# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""
Physics drop (editors/physics/physics_drop.cc), non-interactive path.

  blender -b --factory-startup --python tests/python/bl_physics_drop.py
"""

import math
import sys

import bpy

failures = []


def check(name, ok, info=""):
    print("%s %s %s" % ("PASS" if ok else "FAIL", name, info))
    if not ok:
        failures.append(name)


def reset():
    bpy.ops.wm.read_factory_settings(use_empty=True)


def add_cube(loc, size=1.0, rot=(0.0, 0.0, 0.0)):
    bpy.ops.mesh.primitive_cube_add(size=size, location=loc, rotation=rot)
    return bpy.context.active_object


def select_only(objects):
    for ob in bpy.context.view_layer.objects:
        ob.select_set(ob in objects)
    bpy.context.view_layer.objects.active = objects[0]


def lowest_z(ob):
    return min((ob.matrix_world @ v.co).z for v in ob.data.vertices)


def test_lands_on_plane():
    reset()
    bpy.ops.mesh.primitive_plane_add(size=20.0)
    cube = add_cube((0.0, 0.0, 3.0), rot=(0.3, 0.5, 0.1))
    select_only([cube])
    bpy.ops.object.physics_drop()
    z = lowest_z(cube)
    check("lands_on_plane", abs(z) < 0.03, "lowest z %.4f" % z)
    # A cube at rest lies flat on a face.
    up = cube.matrix_world.to_3x3().normalized()
    flat = max(abs(c.z) for c in up.col)
    check("rests_flat", flat > 0.995, "max axis z %.4f" % flat)


def test_stack():
    reset()
    bpy.ops.mesh.primitive_plane_add(size=20.0)
    a = add_cube((0.0, 0.0, 2.0))
    b = add_cube((0.05, 0.0, 4.0))
    select_only([a, b])
    bpy.ops.object.physics_drop()
    check("stack_bottom", abs(lowest_z(a)) < 0.03, "a %.4f" % lowest_z(a))
    check("stack_top", abs(lowest_z(b) - 1.0) < 0.05, "b %.4f" % lowest_z(b))


def test_scaled_and_parented():
    reset()
    bpy.ops.mesh.primitive_plane_add(size=20.0)
    bpy.ops.object.empty_add(location=(1.0, 0.0, 0.0))
    parent = bpy.context.active_object
    parent.scale = (2.0, 2.0, 2.0)
    cube = add_cube((0.0, 0.0, 5.0))
    cube.parent = parent
    cube.matrix_parent_inverse = parent.matrix_world.inverted()
    cube.scale = (0.5, 0.5, 0.5)
    bpy.context.view_layer.update()
    select_only([cube])
    bpy.ops.object.physics_drop()
    bpy.context.view_layer.update()
    z = lowest_z(cube)
    check("scaled_parented", abs(z) < 0.03, "lowest z %.4f" % z)
    check("parent_kept", cube.parent == parent)


def test_lands_on_instance():
    """Instances (like scatter output) are collided with too."""
    reset()
    bpy.ops.mesh.primitive_plane_add(size=20.0)
    floor = bpy.context.active_object
    coll = bpy.data.collections.new("Floor")
    bpy.context.scene.collection.children.link(coll)
    for c in floor.users_collection:
        c.objects.unlink(floor)
    coll.objects.link(floor)
    bpy.context.view_layer.layer_collection.children["Floor"].exclude = True
    bpy.ops.object.collection_instance_add(collection="Floor", location=(0.0, 0.0, 1.0))
    cube = add_cube((0.0, 0.0, 4.0))
    select_only([cube])
    bpy.ops.object.physics_drop()
    z = lowest_z(cube)
    check("lands_on_instance", abs(z - 1.0) < 0.03, "lowest z %.4f" % z)


def test_undo_props():
    reset()
    bpy.ops.mesh.primitive_plane_add(size=20.0)
    cube = add_cube((0.0, 0.0, 3.0))
    select_only([cube])
    ret = bpy.ops.object.physics_drop(shape='SPHERE', friction=0.2, time_limit=1.0)
    check("props_run", ret == {'FINISHED'})


def main():
    test_lands_on_plane()
    test_stack()
    test_scaled_and_parented()
    test_lands_on_instance()
    test_undo_props()
    print("RESULT:", "ALL PASSED" if not failures else "FAILED " + ", ".join(failures))
    sys.exit(1 if failures else 0)


main()
