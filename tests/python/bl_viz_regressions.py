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

def test_unwrap_base_edits():
    """Stored UVs stay on their faces when the mesh below is edited."""
    for tool in ("delete", "extrude", "inset"):
        reset()
        bpy.ops.mesh.primitive_grid_add(x_subdivisions=6, y_subdivisions=6)
        ob = C.object
        ob.modifiers.new("Unwrap", 'UNWRAP')
        bpy.ops.object.unwrap_quick(modifier="Unwrap", method='SMART')

        def face_uvs():
            me = evaluated(ob)
            uv = me.uv_layers[0].uv
            return {(tuple(round(x, 3) for x in p.center), round(p.area, 4)):
                    sorted(tuple(round(x, 3) for x in uv[i].vector) for i in p.loop_indices) for p in me.polygons}
        before = face_uvs()
        bpy.ops.object.mode_set(mode='EDIT')
        bpy.ops.mesh.select_all(action='DESELECT')
        bm = bmesh.from_edit_mesh(ob.data)
        bm.faces.ensure_lookup_table()
        for i in (14, 15, 16):
            bm.faces[i].select_set(True)
        bmesh.update_edit_mesh(ob.data)
        if tool == "delete":
            bpy.ops.mesh.delete(type='FACE')
        elif tool == "extrude":
            bpy.ops.mesh.extrude_region_move(TRANSFORM_OT_translate={"value": (0, 0, 1)})
        else:
            bpy.ops.mesh.inset(thickness=0.05)
        bpy.ops.object.mode_set(mode='OBJECT')
        after = face_uvs()
        kept = [k for k in before if k in after]
        moved = [k for k in kept if before[k] != after[k]]
        check("Unwrap keeps UVs after " + tool, len(kept) >= 33 and not moved, (len(kept), len(moved)))


def test_unwrap_all_new():
    """Closed surfaces without stored UVs are not squeezed into a point."""
    reset()
    bpy.ops.mesh.primitive_torus_add()
    ob = C.object
    ob.modifiers.new("Unwrap", 'UNWRAP')
    bpy.ops.object.unwrap_quick(modifier="Unwrap", method='SMART')
    ob.modifiers.new("Remesh", 'REMESH')
    ob.modifiers.move(1, 0)
    me = evaluated(ob)
    uv = np.empty(len(me.loops) * 2, np.float32)
    me.uv_layers[0].uv.foreach_get("vector", uv)
    uv = uv.reshape(-1, 2)
    flat = sum(np.ptp(uv[list(p.loop_indices)], axis=0).max() < 1e-6 for p in me.polygons)
    check("Unwrap new closed surface", flat < len(me.polygons) * 0.01, (flat, len(me.polygons)))


def test_uvw_projection():
    reset()
    bpy.ops.mesh.primitive_uv_sphere_add(segments=24, ring_count=12)
    ob = C.object
    mod = ob.modifiers.new("Map", 'UVW_PROJECTION')
    mod.map_type = 'SPHERICAL'
    for axis in 'XYZ':
        mod.axis = axis
        me = evaluated(ob)
        uv = me.uv_layers[0].uv
        width = max(max(u) - min(u) for u in ([uv[i].vector.x for i in p.loop_indices] for p in me.polygons))
        check("no face across the seam " + axis, width < 0.5, round(width, 3))
    reset()
    bpy.ops.mesh.primitive_cube_add()
    ob = C.object
    ob.scale = (-1.0, 1.0, 1.0)
    gizmo = bpy.data.objects.new("Gizmo", None)
    C.scene.collection.objects.link(gizmo)
    mod = ob.modifiers.new("Map", 'UVW_PROJECTION')
    mod.map_type = 'BOX'
    mod.gizmo_object = gizmo
    me = evaluated(ob)
    uv = me.uv_layers[0].uv
    # A mirrored object is seen from the back of its faces: clockwise UVs read the right way.
    signs = [(uv[p.loop_start + 1].vector - uv[p.loop_start].vector).cross(
        uv[p.loop_start + 2].vector - uv[p.loop_start].vector) for p in me.polygons]
    check("box on a mirrored object", max(signs) < 0.0, [round(x, 2) for x in signs])
    # Fit with a gizmo object on a rotated, stretched object.
    ob.scale = (3.0, 0.5, 1.0)
    ob.rotation_euler = (0.4, 0.0, 1.0)
    gizmo.rotation_euler = (0.0, 1.0, 2.0)
    mod.map_type = 'PLANAR'
    C.view_layer.update()
    select(ob)
    bpy.ops.object.uvw_projection_fit(modifier="Map")
    me = evaluated(ob)
    values = [x for d in me.uv_layers[0].uv for x in d.vector]
    check("fit with a gizmo object", min(values) > -1e-3 and max(values) < 1.001, (min(values), max(values)))


def test_slice_planes_and_neighbors():
    """Every piece is closed: several planes, hollow shapes, boxes side by side."""
    for name in ("hollow", "torus", "boxes"):
        reset()
        bm = bmesh.new()
        if name == "torus":
            bpy.ops.mesh.primitive_torus_add()
            bm.from_mesh(C.object.data)
            bpy.data.objects.remove(C.object)
        elif name == "hollow":
            bmesh.ops.create_cube(bm, size=2.0)
            inner = bmesh.ops.create_cube(bm, size=1.0)["verts"]
            bmesh.ops.reverse_faces(bm, faces=list({f for v in inner for f in v.link_faces}))
        else:
            for x in range(3):
                verts = bmesh.ops.create_cube(bm, size=1.0)["verts"]
                bmesh.ops.translate(bm, verts=verts, vec=(x - 1.0, 0.0, 0.0))
        volume = bm.calc_volume(signed=True)
        me = bpy.data.meshes.new(name)
        bm.to_mesh(me)
        bm.free()
        ob = bpy.data.objects.new(name, me)
        C.scene.collection.objects.link(ob)
        for rotation in ((0, 0, 0), (math.pi / 2, 0, 0), (0, math.pi / 2, 0)):
            plane = bpy.data.objects.new("Plane", None)
            plane.empty_display_type = 'PLANE'
            plane.rotation_euler = rotation
            C.scene.collection.objects.link(plane)
        C.view_layer.update()
        select(ob)
        bpy.ops.object.mode_set(mode='EDIT')
        bpy.ops.mesh.select_all(action='SELECT')
        bpy.ops.mesh.slice_plane(mode='SPLIT', use_fill=True)
        bpy.ops.object.mode_set(mode='OBJECT')
        bm = bmesh.new()
        bm.from_mesh(me)
        open_edges = sum(not e.is_manifold for e in bm.edges)
        check("slice in 8, " + name, open_edges == 0 and near(bm.calc_volume(signed=True), volume), open_edges)
        bm.free()


def test_line_tools_with_shape_keys():
    """Crashed when leaving Edit Mode; untouched points keep their shape."""
    for tool in ("fillet", "outline"):
        reset()
        cu = bpy.data.curves.new("Line", 'CURVE')
        cu.dimensions = '3D'
        sp = cu.splines.new('BEZIER')
        sp.bezier_points.add(3)
        for q, co in zip(sp.bezier_points, ((0, 0, 0), (2, 0, 0), (2, 2, 0), (0, 2, 0))):
            q.co = co
            q.handle_left_type = q.handle_right_type = 'VECTOR'
        sp.use_cyclic_u = True
        ob = bpy.data.objects.new("Line", cu)
        C.scene.collection.objects.link(ob)
        select(ob)
        ob.shape_key_add(name="Basis")
        for point in ob.shape_key_add(name="Up").data:
            point.co.z = 1.0
        bpy.ops.object.mode_set(mode='EDIT')
        if tool == "fillet":
            bpy.ops.curve.select_all(action='DESELECT')
            cu.splines[0].bezier_points[0].select_control_point = True
            bpy.ops.curve.bezier_line_fillet(amount=0.25, interactive=False)
        else:
            bpy.ops.curve.select_all(action='SELECT')
            bpy.ops.curve.bezier_line_outline(distance=0.25, interactive=False)
        bpy.ops.object.mode_set(mode='OBJECT')
        up = [round(p.co.z, 3) for p in cu.shape_keys.key_blocks["Up"].data]
        check("shape keys after " + tool, sum(z == 1.0 for z in up) >= 3, up)


def test_floor_too_many_boards():
    import time
    reset()
    bpy.ops.mesh.primitive_plane_add(size=200.0)
    mod = C.object.modifiers.new("Floor", 'FLOOR_GENERATOR')
    mod.length = mod.width = 0.001
    start = time.time()
    evaluated(C.object)
    check("too many boards stop at once", time.time() - start < 15.0, round(time.time() - start, 1))


def scatter_on_plane(density=10.0):
    bpy.ops.mesh.primitive_plane_add(size=20.0)
    ground = C.object
    bpy.ops.mesh.primitive_cube_add(size=0.1, location=(0, 0, -50))
    item = C.object
    ground.select_set(True)
    C.view_layer.objects.active = ground
    bpy.ops.object.scatter_new()
    ob = C.object
    mod = ob.modifiers["Scatter"]
    mod.density = density
    return ob, mod, item


def scatter_matrices(ob):
    C.view_layer.update()
    dg = C.evaluated_depsgraph_get()
    return [i.matrix_world.copy() for i in dg.object_instances
            if i.is_instance and i.parent and i.parent.original == ob]


def test_scatter_areas():
    reset()
    ob, mod, _item = scatter_on_plane()
    bpy.ops.mesh.primitive_cube_add(size=1.0)
    wall = C.object
    wall.scale = (12.0, 0.1, 3.0)
    mod.area_add(object=wall, mode='EXCLUDE')

    def nearest():
        return min(math.hypot(max(abs(m.translation.x) - 6.0, 0.0), max(abs(m.translation.y) - 0.05, 0.0))
                   for m in scatter_matrices(ob))
    mod.scatter_areas[0].margin = 1.0
    check("scatter margin around a thin wall", nearest() > 0.999, nearest())
    mod.scatter_areas[0].margin = 0.0
    mod.boundary = 'SIZE'
    mod.scale_min = mod.scale_max = (8.0, 8.0, 8.0)
    check("scatter size boundary around a mesh", nearest() > 0.399, nearest())


def test_scatter_uv_mirrored():
    reset()
    ob, mod, _item = scatter_on_plane()
    bpy.ops.mesh.primitive_uv_sphere_add()
    ball = C.object
    ball.scale = (-1.0, 1.0, 1.0)
    mod.scatter_surfaces[0].object = ball
    mod.surface_mode = 'UV'
    out = [m.to_3x3().col[2].dot(m.translation) for m in scatter_matrices(ob)]
    check("scatter UV mode faces out on mirrored objects", out and min(out) > 0.0, len(out))


def test_clone_align_mirrored():
    reset()
    for name, x, scale in (("A", 0, (1, 1, 1)), ("B", 5, (-1, 1, 1)), ("C", 9, (1, 1, 1))):
        bpy.ops.mesh.primitive_cube_add(location=(x, 0, 0))
        C.object.name = name
        C.object.scale = scale
    for source, dest in (("A", "B"), ("B", "C")):
        select(bpy.data.objects[source])
        bpy.ops.object.clone_align(sources=source, destinations=dest)
        up = C.object.matrix_world.to_3x3().col[2]
        check("clone %s on %s stays upright" % (source, dest), up.z > 0.99, tuple(up))
    parent = bpy.data.objects["C"]
    child = bpy.data.objects["A"]
    child.parent = parent
    C.view_layer.update()
    place = child.matrix_world.translation.copy()
    select(child)
    bpy.ops.object.clone_align(sources="A", destinations="C", destination_action='DELETE')
    C.view_layer.update()
    check("replace the parent of the source", near(C.object.matrix_world.translation.x, 9.0) and
          (child.matrix_world.translation - place).length < 1e-4, tuple(C.object.matrix_world.translation))


def test_physics_drop_nothing_below():
    reset()
    bpy.ops.mesh.primitive_plane_add(size=4.0)
    bpy.ops.mesh.primitive_cube_add(size=1.0, location=(9.0, 0.0, 2.0))
    away = C.object
    bpy.ops.mesh.primitive_cube_add(size=1.0, location=(0.0, 0.0, 2.0))
    ob = C.object
    away.select_set(True)
    bpy.ops.object.physics_drop()
    check("beside the ground it stays, the other one lands", near(away.location.z, 2.0, 1e-5) and
          near(ob.location.z, 0.5, 0.01), (away.location.z, ob.location.z))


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


def cycles_scene(samples=16, size=12):
    reset()
    s = bpy.context.scene
    s.render.engine = 'CYCLES'
    s.cycles.device = 'CPU'
    s.cycles.samples = samples
    s.cycles.use_denoising = s.cycles.use_adaptive_sampling = False
    s.render.resolution_x = s.render.resolution_y = size
    s.render.resolution_percentage = 100
    s.render.image_settings.file_format = 'OPEN_EXR'
    s.render.image_settings.color_depth = '32'
    s.world = bpy.data.worlds.new("W")
    s.world.node_tree.nodes["Background"].inputs[0].default_value = (0, 0, 0, 1)
    data = bpy.data.cameras.new("Cam")
    data.type = 'ORTHO'
    data.ortho_scale = 2.0
    s.camera = bpy.data.objects.new("Cam", data)
    s.camera.location = (0, 0, 20)
    s.collection.objects.link(s.camera)
    return s


def cycles_render():
    s = bpy.context.scene
    cycles_render.count = getattr(cycles_render, "count", 0) + 1
    s.render.filepath = os.path.join(TMP, "cycles_%d.exr" % cycles_render.count)
    bpy.ops.render.render(write_still=True)
    img = bpy.data.images.load(s.render.filepath)
    pixels = list(img.pixels)
    bpy.data.images.remove(img)
    n = len(pixels) // 4
    return [sum(pixels[c::4]) / n for c in range(3)]


def emission(name, color, strength=1.0):
    mat = bpy.data.materials.new(name)
    tree = mat.node_tree
    tree.nodes.remove(tree.nodes["Principled BSDF"])
    node = tree.nodes.new("ShaderNodeEmission")
    node.inputs[0].default_value = (*color, 1)
    node.inputs[1].default_value = strength
    tree.links.new(node.outputs[0], tree.nodes["Material Output"].inputs[0])
    return mat


def test_light_mix_names():
    s = cycles_scene()
    lamps = []
    for name in ("\u041b\u0430\u043c\u043f\u0430", "\u706f", "a.b", "a b"):
        lamps.append(bpy.data.objects.new(name, bpy.data.lights.new(name, 'POINT')))
        s.collection.objects.link(lamps[-1])
    bpy.ops.cycles.light_mix_scan()
    groups = [ob.lightgroup for ob in lamps]
    check("every lamp has a light group of its own, in any language", len(set(groups)) == 4 and all(groups), groups)
    bpy.ops.cycles.light_mix_scan()
    check("scanning again keeps them", groups == [ob.lightgroup for ob in lamps])


def test_light_mix_bake_shared():
    s = cycles_scene()
    a = bpy.data.objects.new("A", bpy.data.lights.new("L", 'POINT'))
    b = bpy.data.objects.new("B", a.data)
    vl = bpy.context.view_layer
    for ob in (a, b):
        s.collection.objects.link(ob)
        vl.lightgroups.add(name="G" + ob.name)
        ob.lightgroup = "G" + ob.name
    a.data.energy = 100
    vl.use_light_mix = True
    vl.lightgroups["GA"].mix_value = 0.25
    bpy.ops.cycles.light_mix_bake('EXEC_DEFAULT')
    check("bake lamps that share data in two groups", abs(a.data.energy - 25) < 1e-3 and abs(b.data.energy - 100) < 1e-3,
          (a.data.energy, b.data.energy))


def test_sections_many_floors():
    s = cycles_scene()
    bpy.ops.mesh.primitive_plane_add(size=6)
    bpy.context.object.data.materials.append(emission("Ground", (0, 1, 0)))
    bpy.ops.mesh.primitive_cube_add(size=4)
    slab = bpy.context.object
    slab.scale.z = 0.005
    slab.location.z = 1
    slab.data.materials.append(emission("Slab", (0, 0, 1)))
    for i in range(40):
        ob = slab.copy()
        ob.location.z = 1.1 + 0.1 * i
        s.collection.objects.link(ob)
    s.cursor.location = (0, 0, 0.5)
    bpy.ops.cycles.section_add()
    color = cycles_render()
    check("a section through a tower shows the ground", color[1] > 0.95, color)
    bpy.context.object.cycles.section_affect_lighting = False
    bpy.data.materials["Ground"].node_tree.nodes["Material Output"].inputs[0].links[0].from_node.inputs[1].default_value = 0
    white = bpy.data.materials.new("White")
    bpy.data.objects["Plane"].data.materials[0] = white
    sun = bpy.data.objects.new("Sun", bpy.data.lights.new("Sun", 'SUN'))
    sun.location.z = 9
    s.collection.objects.link(sun)
    color = cycles_render()
    check("and lets the light through without Keep Lighting", color[1] > 0.1, color)


def test_mesh_light_instance_power():
    s = cycles_scene(64)
    bpy.ops.mesh.primitive_plane_add(size=20)
    bpy.ops.mesh.primitive_uv_sphere_add(radius=0.05)
    bulb = bpy.context.object
    bulb.cycles.is_mesh_light = True
    bulb.cycles.mesh_light_power = 50
    coll = bpy.data.collections.new("Lamp")
    coll.objects.link(bulb)
    s.collection.objects.unlink(bulb)
    ob = bpy.data.objects.new("I", None)
    ob.instance_type = 'COLLECTION'
    ob.instance_collection = coll
    ob.location.z = 3
    s.collection.objects.link(ob)
    one = cycles_render()[0]
    ob.scale = (3, 3, 3)
    three = cycles_render()[0]
    check("a scaled instance of a Mesh Light keeps its power", one > 0 and abs(three / one - 1) < 0.1, (one, three))


def test_dome_light_deleted():
    s = cycles_scene()
    path = os.path.join(TMP, "dome.exr")
    img = bpy.data.images.new("H", 16, 8, float_buffer=True)
    img.filepath_raw = path
    img.file_format = 'OPEN_EXR'
    img.save()
    bpy.ops.object.dome_light_add(filepath=path)
    bpy.ops.object.select_all(action='DESELECT')
    dome = s.world.cycles.dome_object
    dome.select_set(True)
    bpy.ops.object.delete()
    bpy.ops.object.dome_light_add(filepath=path)
    dome = s.world.cycles.dome_object
    check("a new Dome Light after deleting it", dome is not None and dome.name in s.objects)


def test_batch_names():
    s = cycles_scene(1, 8)
    p = s.bcr
    p.output_path = os.path.join(TMP, "names") + os.sep
    p.use_date_folder = False
    for name in ("{Kitchen}", "Cam #1", "Cam #2"):
        s.camera.name = name
        s.camera = s.camera.copy()
        s.collection.objects.link(s.camera)
        s.camera.name = name
        bpy.ops.bcr.add_setup()
    bpy.ops.bcr.batch_render()
    files = glob.glob(p.output_path + "*.exr")
    check("cameras with # and {} in their names render", len(files) == 3 and all(t.status == "Done" for t in p.setups),
          (files, [t.status for t in p.setups]))


def test_dwg():
    import viz_dwg_import  # noqa: F401 (its libraries)
    import ezdxf
    from viz_dwg_import import importer
    reset()
    doc = ezdxf.new("R2010", setup=True)
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    x, y = 4.5e8, 5.6e9
    doc.layers.add("Doors", color=1)
    block = doc.blocks.new("Door")
    block.add_line((x, y), (x + 900, y))
    msp.add_line((x, y), (x + 5000, y))
    msp.add_blockref("Door", (1234, 100), dxfattribs={'layer': "Doors"})
    path = os.path.join(TMP, "far.dxf")
    doc.saveas(path)
    imp = importer.DXFImporter(ezdxf.readfile(path), importer.Settings(), "Far", source_dir=TMP)
    imp.run(bpy.context)
    dg = bpy.context.evaluated_depsgraph_get()
    found = [(i.matrix_world.copy(), i.object.original) for i in dg.object_instances
             if i.is_instance and i.object.type == 'MESH']
    check("a block shows once", len(found) == 1, len(found))
    if found:
        start = min((found[0][0] @ v.co for v in found[0][1].data.vertices), key=lambda c: c.x)
        want = (x + 1234 - imp.offset.x) / 1000
        check("blocks of a drawing in map coordinates are in place", abs(start.x - want) < 1e-3, (start.x, want))
        check("layer 0 in a block takes the layer of the insert",
              found[0][1].data.materials[0].name.startswith("DWG FF0000"), found[0][1].data.materials[0].name)


def test_tour_files():
    import viz_tour as vt
    reset()
    out = os.path.join(TMP, "tour_files")
    os.makedirs(os.path.join(out, "panos"))
    img = bpy.data.images.new("p", 64, 32)
    path = os.path.join(out, "panos", "p.jpg")
    img.file_format = 'JPEG'
    img.save(filepath=path)
    tree = bpy.data.node_groups.new("Tour", vt.TREE)
    a, b = tree.nodes.new(vt.NODE), tree.nodes.new(vt.NODE)
    a.image = b.image = bpy.data.images.load(path)
    way = tree.nodes.new("NodeReroute")
    vt.sync_hotspots(tree)
    tree.links.new(a.outputs[-1], way.inputs[0])
    tree.links.new(way.outputs[0], b.inputs[-1])
    vt.sync_hotspots(tree)
    check("a connection through a reroute makes hotspots", len(a.hotspots) == len(b.hotspots) == 1)
    said = []
    vt.export_tour(tree, out, lambda kind, text: said.append(text))
    check("exporting into the folder of the originals keeps them", os.path.isfile(path), said)
    blend = os.path.join(TMP, "tour.blend")
    bpy.ops.wm.save_as_mainfile(filepath=blend)
    bpy.ops.wm.open_mainfile(filepath=blend)
    check("a tour no editor shows is saved", "Tour" in bpy.data.node_groups)


def test_traffic_trams_cross_the_island():
    import viz_traffic as TR
    s = reset()
    s.render.fps = 30
    s.frame_start, s.frame_end = 1, 1500
    TR._BUSY = True
    for name, a, b, seed in (("A", (-110, 0), (110, 0), 30), ("B", (0, -110), (0, 110), 28)):
        ob = poly_curve(name, [(*a, 0), (*b, 0)])
        r = ob.traffic_road
        r.enabled, r.flow, r.tram, r.trams, r.seed = True, 6, True, 60, seed
    TR._BUSY = False
    j = TR.add_junction(bpy.context, Vector((0, 0, 0)))
    TR._BUSY = True
    j.traffic_junction.radius = 14
    TR._BUSY = False
    j.traffic_junction.kind = 'ROUNDABOUT'
    on = {}
    for c in TR.LAST["cars"]:
        if c.kind == "tram":
            for f in c.frames:
                # Is some of this straight tram over the middle of the island?
                if abs(math.cos(f[4])) > 0.99 and abs(f[1]) < c.L / 2 - 2 and abs(f[2]) < 3:
                    on.setdefault(f[0], set()).add("x")
                elif abs(math.sin(f[4])) > 0.99 and abs(f[2]) < c.L / 2 - 2 and abs(f[1]) < 3:
                    on.setdefault(f[0], set()).add("y")
    ways = set().union(*on.values()) if on else set()
    both = sum(len(v) == 2 for v in on.values())
    check("trams of two lines take turns on the island", ways == {"x", "y"} and not both, (sorted(ways), both))


def test_skp_unpainted_faces():
    import viz_skp_import  # noqa: F401 (its libraries)
    from viz_skp_import import importer
    import openskp
    reset()
    b = openskp.create()
    red = b.add_material("Red", (200, 0, 0))
    b.add_face([(0, 0, 0), (9, 0, 0), (9, 9, 0), (0, 9, 0)], material=red)
    b.add_face([(20, 0, 0), (29, 0, 0), (29, 9, 0), (20, 9, 0)])
    path = os.path.join(TMP, "faces.skp")
    b.save(path)
    importer.import_skp(bpy.context, path, importer.Settings())
    me = next(o.data for o in bpy.data.objects if o.type == 'MESH')
    painted = {p.center.x > 0.3: me.materials[p.material_index] for p in me.polygons}
    check("unpainted faces stay unpainted", painted[False] is not None and painted[True] is None, painted)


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
