# SPDX-FileCopyrightText: 2026 Mirror Visuals
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""BlenderViz: one short check per bug found while going through every feature (December 2026).

blender -b --factory-startup --python tests/python/bl_viz_regressions.py
Ends with "RESULT: ALL PASSED".
"""

import glob
import math
import os
import tempfile
import traceback

import bmesh
import bpy
import numpy as np
from mathutils import Vector

failed = []
C = bpy.context
TMP = tempfile.mkdtemp(prefix="viz_regressions_")


def check(name, ok, info=""):
    print("%s: %s (%s)" % ("PASS" if ok else "FAIL", name, info))
    if not ok:
        failed.append(name)


def near(a, b, eps=1e-3):
    return abs(a - b) <= eps


def reset():
    bpy.ops.wm.read_homefile(use_empty=True, use_factory_startup=True)
    return C.scene


def select(*obs):
    for o in C.scene.objects:
        o.select_set(o in obs)
    C.view_layer.objects.active = obs[-1]


def evaluated(ob):
    dg = C.evaluated_depsgraph_get()
    dg.update()
    return ob.evaluated_get(dg).data


def instances(ob):
    dg = C.evaluated_depsgraph_get()
    dg.update()
    return [i.matrix_world.translation.copy() for i in dg.object_instances
            if i.is_instance and i.parent and i.parent.original == ob]


def poly_curve(name, points, cyclic=False, bevel=0.0):
    cu = bpy.data.curves.new(name, 'CURVE')
    cu.dimensions = '3D'
    sp = cu.splines.new('POLY')
    sp.points.add(len(points) - 1)
    for q, p in zip(sp.points, points):
        q.co = (*p, 1)
    sp.use_cyclic_u = cyclic
    cu.bevel_depth = bevel
    ob = bpy.data.objects.new(name, cu)
    C.scene.collection.objects.link(ob)
    return ob


# Modelling.

def test_edit_mode_loose_edge_and_slots():
    reset()
    bpy.ops.mesh.primitive_cube_add()
    ob = C.object
    ob.modifiers.new("Edit Mode", 'EDIT_MODE')
    bpy.ops.object.edit_mode_tab()
    ob.data.materials.append(bpy.data.materials.new("A"))
    ob.data.materials.append(bpy.data.materials.new("B"))
    bm = bmesh.from_edit_mesh(ob.data)
    bm.verts.ensure_lookup_table()
    v = bm.verts[0]
    bm.edges.new((v, bm.verts.new(v.co + Vector((0, 0, -1)))))
    for f in bm.faces:
        f.material_index = 1
    bmesh.update_edit_mesh(ob.data)
    bpy.ops.object.edit_mode_tab()
    me = evaluated(ob)
    check("edit mode level keeps a loose edge", (len(me.vertices), len(me.edges)) == (9, 13),
          (len(me.vertices), len(me.edges)))
    check("edit mode level keeps new material slots", len(me.materials) == 2, len(me.materials))


def test_slice_split_fill():
    reset()
    bpy.ops.mesh.primitive_cube_add()
    ob = C.object
    plane = bpy.data.objects.new("P", None)
    plane.empty_display_type = 'PLANE'
    plane.location = (0, 0, .25)
    C.collection.objects.link(plane)
    C.view_layer.update()
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.select_all(action='SELECT')
    bpy.ops.mesh.slice_plane(mode='SPLIT', use_fill=True)
    bpy.ops.object.mode_set(mode='OBJECT')
    bm = bmesh.new()
    bm.from_mesh(ob.data)
    is_open = sum(len(e.link_faces) != 2 for e in bm.edges)
    volume = bm.calc_volume(signed=True)
    bm.free()
    check("split and fill closes both halves", is_open == 0 and near(volume, 8), (is_open, round(volume, 3)))


def test_cone_uvs():
    reset()
    bpy.ops.mesh.primitive_cone_add(vertices=32, depth=2)
    ob = C.object
    m = ob.modifiers.new("U", 'UVW_PROJECTION')
    m.map_type = 'CYLINDRICAL'
    m.gizmo_size = (2, 2, 2)
    m.use_cap = True
    me = evaluated(ob)
    uv = me.uv_layers.active.uv
    bad = 0
    for p in me.polygons:
        u = [uv[i].vector.x for i in p.loop_indices]
        bad += len(u) == 3 and max(u) - min(u) > 1.5 / 32
    check("no skewed faces at the tip of a cone", bad == 0, bad)


def test_outline_stays_on_wall():
    reset()
    cu = bpy.data.curves.new("c", 'CURVE')
    cu.dimensions = '3D'
    sp = cu.splines.new('BEZIER')
    sp.bezier_points.add(1)
    for bp, (left, co, right) in zip(sp.bezier_points, (((-1, 0, 0), (0, 0, 0), (.55, 0, 0)),
                                                       ((1, 0, .45), (1, 0, 1), (1, 0, 2)))):
        bp.handle_left_type = bp.handle_right_type = 'FREE'
        bp.handle_left, bp.co, bp.handle_right = left, co, right
    ob = bpy.data.objects.new("c", cu)
    C.collection.objects.link(ob)
    select(ob)
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.curve.select_all(action='SELECT')
    bpy.ops.curve.bezier_line_outline(distance=.2, interactive=False)
    y = [round(p.co.y, 3) for s in ob.data.splines for p in s.bezier_points]
    bpy.ops.object.mode_set(mode='OBJECT')
    check("the outline of an arc on a wall stays on the wall", len(y) == 4 and not any(y), y)


def test_floor_far_away():
    reset()
    for distance in (0, 3000):
        me = bpy.data.meshes.new("m")
        d = distance
        me.from_pydata([(d, -d, 0), (d + 3, -d, 0), (d + 3, 3 - d, 0), (d, 3 - d, 0)], [], [(0, 1, 2, 3)])
        ob = bpy.data.objects.new("f", me)
        C.collection.objects.link(ob)
        m = ob.modifiers.new("F", 'FLOOR_GENERATOR')
        m.length, m.width, m.height = .6, .12, 0
        m.grout_length = m.grout_width = m.bevel_height = 0
        area = sum(p.area for p in evaluated(ob).polygons)
        check("floor %d m from the origin is complete" % distance, near(area, 9, .02), round(area, 4))


# Scatter, physics, ivy.

def test_scatter_make_real():
    reset()
    bpy.ops.mesh.primitive_plane_add(size=10)
    ground = C.object
    bpy.ops.mesh.primitive_ico_sphere_add(subdivisions=2, radius=.1, location=(20, 0, 0))
    item = C.object
    select(item, ground)
    bpy.ops.object.scatter_new()
    m = C.object.modifiers[0]
    m.density = .5
    n = len(instances(C.object))
    m.display_mode = 'PROXY'
    m.display_percent = 30
    bpy.ops.scatter.make_real()
    real = bpy.data.collections["Scatter Real"].objects
    check("make real makes the items, not what the viewport shows",
          len(real) == n and all(len(o.data.vertices) == 42 for o in real), (len(real), n))


def test_physics_drop_children():
    reset()
    bpy.ops.mesh.primitive_plane_add(size=20)
    bpy.ops.mesh.primitive_cube_add(size=1, location=(0, 0, 3))
    a = C.object
    bpy.ops.mesh.primitive_cube_add(size=1, location=(0, 0, 2))
    b = C.object
    b.parent = a
    b.matrix_parent_inverse = a.matrix_world.inverted()
    C.view_layer.update()
    select(a)
    bpy.ops.object.physics_drop()
    C.view_layer.update()
    z = a.matrix_world.translation.z, b.matrix_world.translation.z
    check("children fall with their parent", near(z[0], 1.5, .03) and near(z[1], .5, .03), z)


def test_ivy_follows_wall():
    import viz_ivy
    reset()
    bpy.ops.mesh.primitive_plane_add(size=4, rotation=(math.pi / 2, 0, 0))
    wall = C.object
    C.view_layer.update()
    ivy = viz_ivy.new_ivy(C)
    viz_ivy.add_stroke(ivy, [(Vector((-1, 0, -1)), Vector((0, -1, 0))), (Vector((1, 0, 1)), Vector((0, -1, 0)))])

    def middle():
        return sum(v.co.y for v in ivy.data.vertices) / len(ivy.data.vertices)

    viz_ivy.grow(ivy)
    before = middle()
    for v in wall.data.vertices:
        v.co.z += .1
    wall.data.update()
    C.view_layer.update()
    viz_ivy.grow(ivy)
    check("ivy follows an edited wall", near(middle() - before, -.1, .03), round(middle() - before, 3))


# Traffic and people.

def test_traffic_roads():
    import viz_traffic as T
    for name, points, cyclic, bevel, want in (
            ("thick", [(-50, 0, 0), (50, 0, 0)], False, .5, 100),
            ("closed", [(-50, -50, 0), (50, -50, 0), (50, 50, 0), (-50, 50, 0)], True, 0, 400)):
        s = reset()
        s.frame_end = 40
        ob = poly_curve("A", points, cyclic, bevel)
        T._BUSY = True
        ob.traffic_road.enabled = True
        T._BUSY = False
        T.rebuild_all(s)
        length = ob.get("traffic_length", -1)
        check("road length on a %s curve" % name, near(length, want, 1), round(length, 1))


def test_people_upper_floor():
    import viz_people_paths as paths
    s = reset()
    walkers = bpy.data.collections.new("walker")
    paths.walkers_root().children.link(walkers)
    for i in range(4):
        me = bpy.data.meshes.new("w")
        me.from_pydata([(0, 0, 0), (.2, 0, 0), (0, .2, 0), (0, 0, 1.8)], [],
                       [(0, 1, 2), (0, 1, 3), (1, 2, 3), (0, 2, 3)])
        walkers.objects.link(bpy.data.objects.new("w%d" % i, me))
    walkers["people_frames"], walkers["people_speed"] = 4, 1.2
    walkers["people_person"], walkers["people_walker"] = "x", "k"
    me = bpy.data.meshes.new("b")
    v, f = [], []
    for z in (0, 3, 6, 9):
        n = len(v)
        v += [(100, 0, z), (110, 0, z), (110, 10, z), (100, 10, z)]
        f.append((n, n + 1, n + 2, n + 3))
    me.from_pydata(v, [], f)
    building = bpy.data.objects.new("building", me)
    s.collection.objects.link(building)
    line = poly_curve("p", [(101, 5, 3), (109, 5, 3)])
    C.view_layer.update()
    ob = paths.new_path(C, line, ground=building)
    z = sorted({round(p.z, 2) for p in instances(ob)})
    check("people on the first floor stay there", z == [3.0], z)


# Lights.

def pixels(path):
    img = bpy.data.images.load(path)
    a = np.empty(img.size[0] * img.size[1] * 4, 'f')
    img.pixels.foreach_get(a)
    a = a.reshape(img.size[1], img.size[0], 4)[..., 0]
    bpy.data.images.remove(img)
    return a


def light_scene():
    s = reset()
    s.render.engine = 'CYCLES'
    s.cycles.samples = 64
    s.cycles.use_denoising = False
    s.render.resolution_x = s.render.resolution_y = 32
    s.render.image_settings.file_format = 'OPEN_EXR'
    cam = bpy.data.objects.new("c", bpy.data.cameras.new("c"))
    cam.data.type = 'ORTHO'
    cam.data.ortho_scale = 8
    cam.location = (0, 0, 6)
    s.collection.objects.link(cam)
    s.camera = cam
    return s


def render(s, name):
    s.render.filepath = os.path.join(TMP, name + ".exr")
    bpy.ops.render.render(write_still=True)
    return pixels(s.render.filepath)


def test_mesh_light_kinds():
    def text():
        bpy.ops.object.text_add()
        C.object.data.extrude = .1

    def curve():
        bpy.ops.curve.primitive_bezier_circle_add()
        C.object.data.bevel_depth = .2

    for name, make in (("text", text), ("curve", curve), ("metaball", bpy.ops.object.metaball_add)):
        s = light_scene()
        make()
        ob = C.object
        ob.cycles.is_mesh_light = True
        ob.cycles.mesh_light_units = 'STRENGTH'
        ob.cycles.mesh_light_strength = 7
        a = render(s, "kind_" + name)
        check("mesh light on a %s" % name, float(a.max()) > 2, float(a.max()))
        ob.cycles.mesh_light_units = 'POWER'
        ob.update_tag()
        a = render(s, "power_" + name)
        check("mesh light with power on a %s" % name, float(a.max()) > .1, float(a.max()))


def test_mesh_light_instance():
    s = light_scene()
    bpy.ops.mesh.primitive_plane_add(size=1)
    ob = C.object
    ob.cycles.is_mesh_light = True
    ob.cycles.mesh_light_units = 'STRENGTH'
    ob.cycles.mesh_light_strength = 7
    lamp = bpy.data.collections.new("lamp")
    for c in list(ob.users_collection):
        c.objects.unlink(ob)
    lamp.objects.link(ob)
    e = bpy.data.objects.new("e", None)
    e.instance_type = 'COLLECTION'
    e.instance_collection = lamp
    s.collection.objects.link(e)
    a = render(s, "instance")
    check("mesh light in a collection instance", near(float(a.max()), 7, .05), float(a.max()))


def test_cylinder_light_scale():
    s = light_scene()
    bpy.ops.mesh.primitive_cube_add(size=20)
    me = C.object.data
    ma = bpy.data.materials.new("m")
    ma.node_tree.nodes["Principled BSDF"].inputs["Specular IOR Level"].default_value = 0
    me.materials.append(ma)
    s.camera.data.type = 'PANO'
    s.camera.location = (0, 0, -6)
    light = bpy.data.lights.new("L", 'AREA')
    light.shape = 'CYLINDER'
    light.shadow_soft_size, light.size, light.energy = .1, 1, 1000
    ob = bpy.data.objects.new("L", light)
    s.collection.objects.link(ob)
    a = float(np.median(render(s, "cylinder_1")))
    ob.scale = (3, 3, 3)
    b = float(np.median(render(s, "cylinder_3")))
    check("scaling a cylinder light keeps its power", a > 0 and near(b / a, 1, .1), (round(a, 3), round(b, 3)))


# Batch render, tours.

def test_batch_render():
    s = reset()
    p = s.bcr
    s.render.engine = 'CYCLES'
    s.cycles.samples = 1
    s.frame_set(37)
    s.render.resolution_x = s.render.resolution_y = 64
    cam = bpy.data.objects.new("c", bpy.data.cameras.new("c"))
    s.collection.objects.link(cam)
    s.camera = cam
    s.view_layers.new("Second")
    p.output_path = os.path.join(TMP, "batch") + os.sep
    p.use_date_folder = False
    bpy.ops.bcr.add_setup()
    t = p.setups[0]
    check("a new setup takes the scene's frame and size", (t.frame_single, t.res_x, t.res_y) == (37, 64, 64),
          (t.frame_single, t.res_x, t.res_y))
    t.view_layer_name = "Second"
    s.view_layers.remove(s.view_layers[0])
    check("a setup keeps its view layer when another one goes", t.view_layer_name == "Second", t.view_layer_name)
    s.view_layers[0].use_pass_z = True
    p.save_passes = True
    p.pass_format = 'OPEN_EXR_MULTILAYER'
    bpy.ops.bcr.batch_render()
    files = [os.path.basename(f) for f in glob.glob(p.output_path + "**/*.exr", recursive=True)]
    check("passes are saved without a compositor", sum("Passes" in f for f in files) == 1, files)


def test_tour():
    import viz_tour as vt
    reset()
    tree = bpy.data.node_groups.new("360 Tour", vt.TREE)
    for name, fmt, ext in (("a", 'PNG', "png"), ("b", 'OPEN_EXR', "exr")):
        img = bpy.data.images.new(name, 64, 32, float_buffer=fmt == 'OPEN_EXR')
        img.generated_color = (.5, .2, .1, 1)
        img.file_format = fmt
        path = os.path.join(TMP, "%s.%s" % (name, ext))
        img.save(filepath=path)
        tree.nodes.new(vt.NODE).image = bpy.data.images.load(path)
    out = os.path.join(TMP, "tour")
    vt.export_tour(tree, out, lambda kind, text: None)
    heads = []
    for f in glob.glob(out + "/**/*.jpg", recursive=True):
        with open(f, "rb") as h:
            heads.append(h.read(3) == b"\xff\xd8\xff")
    check("tour pictures are real JPEG files", len(heads) >= 2 and all(heads), heads)
    vt.ensure_tour_uid(tree)
    copy = tree.copy()
    first = tree.tour_uid
    vt.ensure_tour_uid(copy)
    vt.ensure_tour_uid(tree)
    check("a duplicated tour does not overwrite the original online",
          tree.tour_uid == first and copy.tour_uid != first)


for name, test in list(globals().items()):
    if name.startswith("test_"):
        try:
            test()
        except Exception as ex:
            traceback.print_exc()
            check(name, False, repr(ex))

print("RESULT: %s" % ("ALL PASSED" if not failed else "FAILED: %s" % failed))
if failed:
    raise SystemExit(1)
