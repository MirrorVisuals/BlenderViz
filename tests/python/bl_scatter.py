# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: Apache-2.0

# Scatter (BlenderViz): the Scatter modifier and its sidebar. Items over surfaces and areas,
# distribution maps, altitude and slope limits, transforms, collisions, viewport display, the
# operators, and save / open / copy and paste / append.
# ./blender.bin --background --factory-startup --python tests/python/bl_scatter.py
import math
import os
import random
import sys
import tempfile
import traceback

import bpy
import numpy as np
from mathutils import Vector

failures = []
import faulthandler
faulthandler.enable()
try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass


def check(cond, msg):
    print(("  ok    " if cond else "  FAIL  ") + msg, flush=True)
    if not cond:
        failures.append(msg)


TMP = tempfile.mkdtemp(prefix="scatter_")


def instances(scatter, render=False):
    """[(item index, matrix_world)] of the evaluated scatter."""
    dg = bpy.context.evaluated_depsgraph_get()
    dg.update()
    out = []
    ev = scatter.evaluated_get(dg)
    for inst in dg.object_instances:
        if inst.is_instance and inst.parent and inst.parent.original == scatter:
            out.append((inst.instance_object.original.name if inst.instance_object else "?",
                        inst.matrix_world.copy()))
    return out


def instance_attr(scatter, name):
    dg = bpy.context.evaluated_depsgraph_get()
    ev = scatter.evaluated_get(dg)
    geom = ev.evaluated_geometry()
    inst = geom.instances_pointcloud() if hasattr(geom, "instances_pointcloud") else None
    if inst is None:
        return None
    attr = inst.attributes.get(name)
    return None if attr is None else [d.value for d in attr.data]


def make_tree(name, height=2.0, radius=0.5, loc=(0, 0, -50)):
    bpy.ops.mesh.primitive_cone_add(radius1=radius, depth=height, location=loc)
    ob = bpy.context.object
    ob.name = name
    # pivot at the base
    for v in ob.data.vertices:
        v.co.z += height / 2.0
    return ob


def make_terrain(size=20.0, cuts=40, bump=1.5):
    bpy.ops.mesh.primitive_grid_add(x_subdivisions=cuts, y_subdivisions=cuts, size=size)
    ob = bpy.context.object
    ob.name = "Terrain"
    for v in ob.data.vertices:
        v.co.z = bump * math.sin(v.co.x * 0.4) * math.cos(v.co.y * 0.3)
    ob.data.update()
    return ob


def terrain_height(terrain, x, y):
    hit, loc, _n, _i = terrain.ray_cast(Vector((x, y, 100.0)), Vector((0, 0, -1)))
    return loc.z if hit else None


def circle_curve(name, radius, center=(0, 0), closed=True):
    bpy.ops.curve.primitive_bezier_circle_add(radius=radius, location=(center[0], center[1], 3.0))
    ob = bpy.context.object
    ob.name = name
    ob.data.splines[0].use_cyclic_u = closed
    return ob


def new_scatter(surface, items):
    for o in bpy.context.selected_objects:
        o.select_set(False)
    for it in items:
        it.select_set(True)
    surface.select_set(True)
    bpy.context.view_layer.objects.active = surface
    r = bpy.ops.object.scatter_new()
    return r, bpy.context.object


try:
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene

    print("Built in")
    check(hasattr(bpy.types, "ScatterModifier"), "ScatterModifier type")
    check(hasattr(bpy.ops.object, "scatter_new") and hasattr(bpy.types, "VIEW3D_PT_scatter"),
          "New Scatter operator and the Scatter tab")

    terrain = make_terrain()
    tree = make_tree("Tree")
    bush = make_tree("Bush", height=0.6, radius=0.4)

    print("New Scatter from the selection")
    r, scatter = new_scatter(terrain, [tree, bush])
    mod = scatter.modifiers.get("Scatter")
    check(r == {'FINISHED'} and mod is not None and mod.type == 'SCATTER', "a scatter object with the modifier")
    check([s.object for s in mod.scatter_surfaces] == [terrain], "the active mesh is the surface")
    check(sorted(i.object.name for i in mod.scatter_items) == ["Bush", "Tree"], "the others are the items")
    check(scene.scatter_target == scatter, "it is the scatter the sidebar edits")

    mod.density = 0.5
    mod.seed = 1
    inst = instances(scatter)
    area = 20.0 * 20.0
    check(abs(len(inst) - area * mod.density) < area * mod.density * 0.15,
          "density 0.5/m² on 400 m² gives about 200 items (%d)" % len(inst))
    names = [n for n, _m in inst]
    check(set(names) == {"Tree", "Bush"} and abs(names.count("Tree") - names.count("Bush")) < 0.3 * len(names),
          "both items, about half each (%d trees, %d bushes)" % (names.count("Tree"), names.count("Bush")))
    errs = [abs(m.translation.z - terrain_height(terrain, m.translation.x, m.translation.y))
            for _n, m in inst if terrain_height(terrain, m.translation.x, m.translation.y) is not None]
    check(errs and max(errs) < 1e-3, "every item stands on the terrain (max error %.5f)" % (max(errs) if errs else -1))
    ups = [m.to_3x3().normalized().col[2] for _n, m in inst]
    check(all(u.z > 0.999 for u in ups), "Direction 1: items stand straight up")
    mod.direction = 0.0
    inst_n = instances(scatter)
    tilted = sum(1 for _n, m in inst_n if m.to_3x3().normalized().col[2].z < 0.99)
    check(tilted > len(inst_n) * 0.3, "Direction 0: items follow the slope of the terrain (%d tilted)" % tilted)
    mod.direction = 1.0

    print("Probability")
    mod.scatter_items[0].probability = 300.0
    mod.scatter_items[1].probability = 100.0
    first = mod.scatter_items[0].object.name
    names = [n for n, _m in instances(scatter)]
    share = names.count(first) / max(len(names), 1)
    check(0.65 < share < 0.85, "probability 300:100 gives about 75%% %s (%.2f)" % (first, share))
    mod.scatter_items[0].probability = 100.0

    print("Seed and stable positions")
    base = sorted((round(m.translation.x, 4), round(m.translation.y, 4)) for _n, m in instances(scatter))
    mod.seed = 2
    other = sorted((round(m.translation.x, 4), round(m.translation.y, 4)) for _n, m in instances(scatter))
    check(base != other, "another seed, another layout")
    mod.seed = 1

    print("Areas")
    inc = circle_curve("Garden", 5.0)
    idx = mod.area_add(object=inc, mode='INCLUDE')
    inst = instances(scatter)
    inside = all(math.hypot(m.translation.x, m.translation.y) <= 5.0 + 1e-3 for _n, m in inst)
    check(inst and inside, "include circle: all %d items inside it" % len(inst))
    check(abs(len(inst) - math.pi * 25 * 0.5) < math.pi * 25 * 0.5 * 0.3,
          "about density x area of the circle (%d)" % len(inst))
    before_exclude = {(round(m.translation.x, 4), round(m.translation.y, 4)) for _n, m in inst}
    exc = circle_curve("Pond", 2.0, center=(1.0, 1.0))
    mod.area_add(object=exc, mode='EXCLUDE')
    inst = instances(scatter)
    out = all(math.hypot(m.translation.x - 1.0, m.translation.y - 1.0) >= 2.0 - 1e-3 for _n, m in inst)
    check(out, "exclude circle: no items in the pond")
    after = {(round(m.translation.x, 4), round(m.translation.y, 4)) for _n, m in inst}
    check(after <= before_exclude, "excluding does not move the other items")
    mod.boundary = 'SIZE'
    inst = instances(scatter)
    # cones have radius 0.5 (tree) or 0.4 (bush), scaled 0.8-1.2
    ok = all(math.hypot(m.translation.x, m.translation.y) <= 5.0 - 0.3 for _n, m in inst)
    check(ok, "Boundary Size: items keep their radius inside the edge")
    mod.boundary = 'POINT'

    print("Open curve as a path")
    bpy.ops.curve.primitive_bezier_curve_add(location=(0, 0, 2))
    path = bpy.context.object
    path.name = "Path"
    path.scale = (4.0, 4.0, 1.0)
    mod.area_remove(index=0)
    mod.area_remove(index=0)
    mod.area_add(object=path, mode='INCLUDE')
    mod.scatter_areas[0].thickness = 1.0
    inst = instances(scatter)
    check(len(inst) > 0, "items along an open curve (%d)" % len(inst))
    mod.area_remove(index=0)

    print("Mesh as exclude area")
    bpy.ops.mesh.primitive_cube_add(size=4.0, location=(-5.0, -5.0, 0.0))
    house = bpy.context.object
    house.name = "House"
    mod.area_add(object=house, mode='EXCLUDE')
    inst = instances(scatter)
    inside_house = [m for _n, m in inst if abs(m.translation.x + 5) < 2 and abs(m.translation.y + 5) < 2]
    check(not inside_house, "no items under the house")
    mod.scatter_areas[0].margin = 1.0
    inst = instances(scatter)
    near = [m for _n, m in inst if abs(m.translation.x + 5) < 2.9 and abs(m.translation.y + 5) < 2.9]
    check(not near, "margin keeps them a meter away")
    mod.area_remove(index=0)

    print("Altitude and slope")
    mod.use_altitude_limit = True
    mod.altitude_min, mod.altitude_max = 0.0, 10.0
    inst = instances(scatter)
    check(inst and all(m.translation.z >= -1e-4 for _n, m in inst), "altitude limit: only above 0 (%d)" % len(inst))
    mod.use_altitude_limit = False
    mod.use_slope_limit = True
    mod.slope_min, mod.slope_max = 0.0, math.radians(10)
    inst = instances(scatter)
    n_flat = len(inst)
    mod.slope_max = math.radians(60)
    check(len(instances(scatter)) > n_flat, "a steeper limit allows more items (%d then %d)" % (n_flat, len(instances(scatter))))
    mod.use_slope_limit = False

    print("Transform")
    mod.scale_min = (2.0, 2.0, 2.0)
    mod.scale_max = (2.0, 2.0, 2.0)
    inst = instances(scatter)
    sizes = [m.to_scale().x for _n, m in inst]
    check(sizes and all(abs(s - 2.0) < 1e-4 for s in sizes), "scale 2")
    mod.global_scale = 0.5
    sizes = [m.to_scale().x for _n, m in instances(scatter)]
    check(sizes and all(abs(s - 1.0) < 1e-4 for s in sizes), "global scale 0.5 halves it")
    mod.global_scale = 1.0
    mod.scale_min, mod.scale_max = (0.8, 0.8, 0.8), (1.2, 1.2, 1.2)
    mod.rotate_min = (0, 0, 0)
    mod.rotate_max = (0, 0, 0)
    inst = instances(scatter)
    check(all(abs(m.to_euler().z) < 1e-4 for _n, m in inst), "no random rotation when the range is 0")
    mod.rotate_max = (0, 0, math.tau)
    mod.scatter_items[0].z_offset = 0.5
    name0 = mod.scatter_items[0].object.name
    inst = instances(scatter)
    off = [m.translation.z - terrain_height(terrain, m.translation.x, m.translation.y)
           for n, m in inst if n == name0]
    check(off and all(abs(o - 0.5 * m) < 0.61 for o, m in zip(off, [1.0] * len(off))) and min(off) > 0.39,
          "Z offset lifts that item (%.3f to %.3f)" % (min(off), max(off)))
    mod.scatter_items[0].z_offset = 0.0
    mod.translate_min = (-0.3, -0.3, 0)
    mod.translate_max = (0.3, 0.3, 0)
    inst = instances(scatter)
    errs = [abs(m.translation.z - terrain_height(terrain, m.translation.x, m.translation.y)) for _n, m in inst]
    check(max(errs) < 1e-3, "random translation still lands on the terrain")
    mod.translate_min = mod.translate_max = (0, 0, 0)

    print("Collisions")
    mod.density = 4.0
    mod.use_collisions = True
    inst = instances(scatter)
    pts = [m.translation for _n, m in inst]
    closest = min((pts[i] - pts[j]).length for i in range(len(pts)) for j in range(i + 1, min(i + 60, len(pts)))) if len(pts) > 1 else 0
    check(len(pts) > 10 and closest > 0.6, "collisions keep items apart (closest %.3f, %d items)" % (closest, len(pts)))
    mod.use_collisions = False
    mod.density = 0.5

    print("Disabled item leaves gaps")
    n_all = len(instances(scatter))
    mod.scatter_items[1].use_disabled = True
    inst = instances(scatter)
    check(0 < len(inst) < n_all and {n for n, _m in inst} == {mod.scatter_items[0].object.name},
          "only the enabled item, at its own share (%d of %d)" % (len(inst), n_all))
    mod.scatter_items[1].use_disabled = False

    print("Collection as an item")
    coll = bpy.data.collections.new("Rocks")
    # In the scene, as usual. (A collection outside the scene is evaluated as a temporary copy
    # whose Python handle a debug build with WITH_PYTHON_SAFETY reports at exit, the same as for
    # the Collection Info node.)
    scene.collection.children.link(coll)
    bpy.ops.mesh.primitive_ico_sphere_add(radius=0.3, location=(0, 0, -50))
    rock = bpy.context.object
    for c in rock.users_collection:
        c.objects.unlink(rock)
    coll.objects.link(rock)
    mod.item_add(collection=coll)
    n_items = len(mod.scatter_items)
    dg = bpy.context.evaluated_depsgraph_get()
    dg.update()
    got_rock = any([inst.is_instance and inst.object.original == rock for inst in dg.object_instances
                    if inst.parent and inst.parent.original == scatter])
    check(n_items == 3 and got_rock, "a collection is scattered too")
    mod.item_remove(index=2)

    print("Distribution map")
    img = bpy.data.images.new("Half", 64, 64)
    px = np.zeros((64, 64, 4), dtype=np.float32)
    px[:, 32:, :3] = 1.0     # right half white
    px[:, :, 3] = 1.0
    img.pixels.foreach_set(px.ravel())
    img.update()
    mod.distribution_map = img
    mod.map_size = (20.0, 20.0)
    inst = instances(scatter)
    check(inst and all(m.translation.x > -0.6 for _n, m in inst),
          "black half of the map: no items there (%d items)" % len(inst))
    mod.use_map_invert = True
    inst = instances(scatter)
    check(inst and all(m.translation.x < 0.6 for _n, m in inst), "inverted: only on the other half")
    mod.use_map_invert = False
    mod.distribution_map = None

    print("Clusters")
    def same_neighbour_share():
        inst = instances(scatter)
        pts = [(n, m.translation.to_2d()) for n, m in inst]
        same = 0
        for i, (n, p) in enumerate(pts):
            j = min((k for k in range(len(pts)) if k != i), key=lambda k: (pts[k][1] - p).length)
            same += pts[j][0] == n
        return same / max(len(pts), 1), len(pts)
    mod.density = 1.0
    random_share, n = same_neighbour_share()
    mod.diversity = 'CLUSTERS'
    mod.cluster_size = 4.0
    mod.cluster_roughness = 0.0
    mod.cluster_blur = 0.0
    mod.cluster_noise = 0.0
    cluster_share, n2 = same_neighbour_share()
    check(random_share < 0.7 and cluster_share > 0.85,
          "clusters: the nearest neighbour is mostly the same item (%.2f, random %.2f, %d items)" % (cluster_share, random_share, n2))
    check(abs(n2 - n) < 1, "clusters do not change where the items are, only which ones")
    names = [nm for nm, _m in instances(scatter)]
    check(len(set(names)) == 2 and min(names.count(x) for x in set(names)) > 0.2 * len(names),
          "both items still appear (%s)" % {x: names.count(x) for x in set(names)})
    mod.cluster_roughness = 1.0
    mod.cluster_blur = 0.6
    rough_share, _n = same_neighbour_share()
    check(0.6 < rough_share <= cluster_share + 1e-6,
          "roughness and blurry edge mix the borders (%.2f)" % rough_share)
    mod.cluster_noise = 1.0
    noise_share, _n = same_neighbour_share()
    check(noise_share < 0.7, "noise 1: back to random (%.2f)" % noise_share)
    mod.diversity = 'RANDOM'
    mod.density = 0.5

    print("Falloff")
    garden = circle_curve("Meadow", 6.0)
    mod.area_add(object=garden, mode='INCLUDE')
    mod.density = 4.0
    mod.scale_min, mod.scale_max = (1.0, 1.0, 1.0), (1.0, 1.0, 1.0)
    def ring_counts():
        inst = instances(scatter)
        inner = [m for _n, m in inst if math.hypot(m.translation.x, m.translation.y) < 2.9]
        ring = [m for _n, m in inst if 5.0 < math.hypot(m.translation.x, m.translation.y) <= 6.0]
        return inner, ring
    inner, ring = ring_counts()
    d_inner = len(inner) / (math.pi * 2.9 ** 2)
    d_ring = len(ring) / (math.pi * (36 - 25))
    check(d_ring > 0.7 * d_inner, "without falloff the edge is as dense as the middle (%.2f vs %.2f)" % (d_ring, d_inner))
    mod.use_falloff_density = True
    mod.falloff_include = 3.0
    inner, ring = ring_counts()
    d_inner2 = len(inner) / (math.pi * 2.9 ** 2)
    d_ring2 = len(ring) / (math.pi * (36 - 25))
    check(d_ring2 < 0.35 * d_inner2 and abs(d_inner2 - d_inner) < 0.15 * d_inner,
          "density falloff: few items at the edge, the middle unchanged (%.2f vs %.2f)" % (d_ring2, d_inner2))
    mod.falloff_strength = 0.0
    inner, ring = ring_counts()
    check(len(ring) / (math.pi * 11) > 0.7 * d_inner, "falloff affect 0: no falloff")
    mod.falloff_strength = 1.0
    mod.use_falloff_density = False
    mod.use_falloff_scale = True
    inner, ring = ring_counts()
    s_inner = sum(m.to_scale().x for m in inner) / max(len(inner), 1)
    s_ring = sum(m.to_scale().x for m in ring) / max(len(ring), 1)
    check(abs(s_inner - 1.0) < 1e-3 and s_ring < 0.4, "scale falloff: smaller at the edge (%.2f, middle %.2f)" % (s_ring, s_inner))
    mod.use_falloff_height_only = True
    inner, ring = ring_counts()
    check(ring and all(abs(m.to_scale().x - 1.0) < 1e-3 for m in ring) and
          sum(m.to_scale().z for m in ring) / len(ring) < 0.4, "affect height only: only the height shrinks")
    mod.use_falloff_height_only = False
    mod.use_falloff_scale = False
    pond = circle_curve("Puddle", 1.5)
    mod.area_add(object=pond, mode='EXCLUDE')
    mod.use_falloff_density = True
    mod.falloff_include = 0.0
    mod.falloff_exclude = 2.0
    inst = instances(scatter)
    near = [m for _n, m in inst if 1.5 < math.hypot(m.translation.x, m.translation.y) < 2.5]
    far = [m for _n, m in inst if 3.5 < math.hypot(m.translation.x, m.translation.y) < 5.0]
    d_near = len(near) / (math.pi * (2.5 ** 2 - 1.5 ** 2))
    d_far = len(far) / (math.pi * (5.0 ** 2 - 3.5 ** 2))
    check(d_near < 0.5 * d_far, "exclude falloff: fewer items close to the puddle (%.2f vs %.2f)" % (d_near, d_far))
    mod.use_falloff_density = False
    mod.area_remove(index=1)
    mod.area_remove(index=0)
    mod.density = 0.5
    mod.scale_min, mod.scale_max = (0.8, 0.8, 0.8), (1.2, 1.2, 1.2)

    print("Painted areas")
    mod.density = 4.0
    pi = mod.area_add(mode='INCLUDE')
    painted = mod.scatter_areas[pi]
    check(painted.object is None and painted.name == "Painted", "a painted area has no object")
    for k in range(9):                       # a stroke along X, radius 1
        painted.dab_add(x=-4.0 + k, y=0.0, radius=1.0)
    check(painted.dabs_num == 9, "dabs stored (%d)" % painted.dabs_num)
    def dist_to_stroke(m):
        x, y = m.translation.x, m.translation.y
        return math.hypot(x - min(max(x, -4.0), 4.0), y)
    inst = instances(scatter)
    check(len(inst) > 30 and all(dist_to_stroke(m) < 1.0 + 1e-3 for _n, m in inst),
          "items only on the painted stroke (%d)" % len(inst))
    painted.dab_add(x=0.0, y=0.0, radius=1.5, erase=True)
    inst = instances(scatter)
    check(all(math.hypot(m.translation.x, m.translation.y) > 1.5 - 1e-3 for _n, m in inst),
          "erasing takes the middle away")
    painted.dab_add(x=0.0, y=0.0, radius=0.6)
    inst = instances(scatter)
    mid = [m for _n, m in inst if math.hypot(m.translation.x, m.translation.y) < 0.6]
    check(mid, "painting again over the erased part brings items back (%d)" % len(mid))
    pe = mod.area_add(mode='EXCLUDE')
    mod.scatter_areas[pe].dab_add(x=3.0, y=0.0, radius=0.8)
    inst = instances(scatter)
    check(all(math.hypot(m.translation.x - 3.0, m.translation.y) > 0.8 - 1e-3 for _n, m in inst),
          "a painted exclude area keeps items away")
    mod.use_falloff_density = True
    mod.falloff_include = 0.8
    mod.falloff_exclude = 0.0
    inst = instances(scatter)
    edge = [m for _n, m in inst if dist_to_stroke(m) > 0.7]
    core = [m for _n, m in inst if dist_to_stroke(m) < 0.3]
    check(len(edge) < len(core), "falloff works from a painted edge too (%d at the edge, %d in the core)" % (len(edge), len(core)))
    mod.use_falloff_density = False
    paint_ref = sorted((round(m.translation.x, 4), round(m.translation.y, 4)) for _n, m in instances(scatter))
    path_paint = os.path.join(TMP, "paint.blend")
    bpy.ops.wm.save_as_mainfile(filepath=path_paint)
    bpy.ops.wm.open_mainfile(filepath=path_paint)
    scene = bpy.context.scene
    scatter = bpy.data.objects["Scatter"]
    mod = scatter.modifiers["Scatter"]
    terrain = bpy.data.objects["Terrain"]
    check(mod.scatter_areas[pi].dabs_num == 11 and
          sorted((round(m.translation.x, 4), round(m.translation.y, 4)) for _n, m in instances(scatter)) == paint_ref,
          "save and open: the paint and the items are the same")
    mod.scatter_areas[pi].dabs_clear()
    check(mod.scatter_areas[pi].dabs_num == 0, "Clear removes the paint")
    mod.area_remove(index=pe)

    print("Paint layer: include and exclude on one area, the latest stroke wins")
    layer = mod.scatter_areas[pi]
    def mid_count():
        return len([m for _n, m in instances(scatter)
                    if math.hypot(m.translation.x, m.translation.y) < 0.5])
    layer.dab_add(x=0.0, y=0.0, radius=3.0, mode='INCLUDE')
    n_inc = mid_count()
    check(n_inc > 0, "include paint places items (%d in the middle)" % n_inc)
    layer.dab_add(x=0.0, y=0.0, radius=1.0, mode='EXCLUDE')
    check(mid_count() == 0, "exclude paint on top takes them away")
    check(len(instances(scatter)) > 0, "the rest of the include paint keeps its items")
    layer.dab_add(x=0.0, y=0.0, radius=0.7, mode='INCLUDE')
    check(mid_count() > 0, "include paint over the exclude paint brings them back (%d)" % mid_count())
    layer.dab_add(x=0.0, y=0.0, radius=0.7, erase=True)
    check(mid_count() == 0, "erasing leaves no paint there")
    layer.dabs_clear()
    layer.dab_add(x=0.0, y=0.0, radius=1.0, mode='EXCLUDE')
    n_all = len(instances(scatter))
    check(n_all > 100 and mid_count() == 0,
          "exclude paint alone keeps items everywhere else (%d), not in the spot" % n_all)
    mod.area_remove(index=pi)

    print("Distribution patterns")
    import sys
    vs = sys.modules["viz_scatter"]
    with bpy.context.temp_override(object=scatter, active_object=scatter):
        full = len(instances(scatter))
        for key, (label, _d, _m, size, dens) in vs.PATTERNS.items():
            bpy.ops.scatter.map_pattern(pattern=key)
            img = mod.distribution_map
            white = float(vs.pattern_pixels(key).mean())
            n = len(instances(scatter))
            check(img is not None and img.packed_file is not None and abs(mod.map_size[0] - size) < 1e-4
                  and mod.use_map_density == dens and
                  # Patterns larger than the test terrain only show part of their tile.
                  (abs(n / full - white) < 0.08 if size <= 16 else 0 < n < full),
                  "%s: packed, %g m, %d%% of the items for %d%% white" % (label, size, 100 * n / full, 100 * white))
            mod.map_size = (size, size)
        bpy.ops.scatter.map_pattern(pattern='SCATTERED')
        mine = {(round(m.translation.x, 3), round(m.translation.y, 3)) for _n, m in instances(scatter)}
    bpy.ops.mesh.primitive_cube_add(size=0.1, location=(0, 0, -40))
    rock_name = bpy.context.object.name
    scatter = bpy.data.objects["Scatter"]
    for o in bpy.context.selected_objects:
        o.select_set(False)
    bpy.data.objects[rock_name].select_set(True)
    scatter.select_set(True)
    bpy.context.view_layer.objects.active = scatter
    r = bpy.ops.scatter.fill_opposite()
    opp = bpy.data.objects.get("Scatter Opposite")
    scatter = bpy.data.objects["Scatter"]
    mod = scatter.modifiers["Scatter"]
    check(r == {'FINISHED'} and opp is not None, "Fill the Opposite Part makes a second scatter")
    omod = opp.modifiers["Scatter"]
    theirs = {(round(m.translation.x, 3), round(m.translation.y, 3)) for _n, m in instances(opp)}
    check(omod.use_map_invert and not mod.use_map_invert and
          [i.object.name for i in omod.scatter_items] == [rock_name] and
          omod.distribution_map == mod.distribution_map and bpy.context.view_layer.objects.active == opp,
          "the copy uses the selected object and the inverted pattern, and is made active")
    check(not (mine & theirs) and len(mine) + len(theirs) == full,
          "the two fill the whole layout with no overlap (%d + %d = %d)" % (len(mine), len(theirs), full))
    bpy.data.objects.remove(opp)
    bpy.data.objects.remove(bpy.data.objects[rock_name])
    scatter = bpy.data.objects["Scatter"]
    mod = scatter.modifiers["Scatter"]
    bpy.context.view_layer.objects.active = scatter
    with bpy.context.temp_override(object=scatter, active_object=scatter):
        bpy.ops.scatter.map_pattern(pattern='NONE')
        check(mod.distribution_map is None and len(instances(scatter)) == full, "Full takes the pattern away")
    mod.density = 0.5

    print("Camera")
    from bpy_extras.object_utils import world_to_camera_view
    cam = bpy.data.objects.new("ScatterCam", bpy.data.cameras.new("ScatterCam"))
    scene.collection.objects.link(cam)
    cam.location = (0.0, -12.0, 3.0)
    cam.rotation_euler = (math.radians(80), 0.0, 0.0)
    mod.camera = cam
    mod.density = 1.0
    def pos_set(inst):
        return {(round(m.translation.x, 3), round(m.translation.y, 3)) for _n, m in inst}
    all_inst = instances(scatter)
    mod.use_camera_clip = True
    check(len(instances(scatter)) == len(all_inst), "camera clipping acts in renders only, by default")
    mod.use_camera_viewport = True
    inst = instances(scatter)
    seen = [m for _n, m in all_inst
            if (lambda v: 0.0 <= v.x <= 1.0 and 0.0 <= v.y <= 1.0 and v.z > 0.5)(world_to_camera_view(scene, cam, m.translation))]
    ok_kept = all((lambda v: -0.4 < v.x < 1.4 and -0.4 < v.y < 1.4 and v.z > 0)(world_to_camera_view(scene, cam, m.translation))
                  or (m.translation - cam.location).length <= mod.camera_back_offset + 1.5 for _n, m in inst)
    check(len(inst) < 0.8 * len(all_inst) and ok_kept,
          "limit to visibility: only what the camera sees, plus a margin (%d of %d)" % (len(inst), len(all_inst)))
    check(pos_set([("", m) for m in seen]) <= pos_set(inst), "everything in view is still there (%d seen)" % len(seen))
    behind = [m for _n, m in inst if world_to_camera_view(scene, cam, m.translation).z <= 0]
    check(all((m.translation - cam.location).length <= mod.camera_back_offset + 1.5 for m in behind),
          "behind the camera only within the back offset (%d)" % len(behind))
    mod.use_camera_clip = False
    mod.use_camera_far = True
    mod.camera_far = 8.0
    inst = instances(scatter)
    check(inst and all((m.translation - cam.location).length <= 8.0 + 1.5 for _n, m in inst),
          "far clipping (%d items)" % len(inst))
    mod.use_camera_far = False
    mod.use_distance_density = True
    mod.distance_min, mod.distance_max, mod.distance_density = 4.0, 14.0, 0.0
    inst = instances(scatter)
    check(inst and all((m.translation - cam.location).length <= 14.0 + 1e-3 for _n, m in inst),
          "distance density 0 at the end: nothing beyond it")
    near_all = sum(1 for _n, m in all_inst if (m.translation - cam.location).length < 4.0)
    near_now = sum(1 for _n, m in inst if (m.translation - cam.location).length < 4.0)
    check(near_all == near_now, "and everything before the start distance (%d)" % near_now)
    mod.use_distance_density = False
    mod.use_distance_scale = True
    mod.distance_scale = 0.5
    inst = instances(scatter)
    far = [m.to_scale().x for _n, m in inst if (m.translation - cam.location).length > 14.0]
    check(far and max(far) < 0.61, "distance scale: half size far away (max %.2f)" % max(far))
    mod.use_distance_scale = False
    bpy.ops.mesh.primitive_cube_add(size=0.5, location=(0, 0, -60))
    lod = bpy.context.object
    lod.name = "TreeLOD"
    first = mod.scatter_items[0]
    first.lod_object = lod
    mod.use_lod = True
    mod.lod_distance = 9.0
    inst = instances(scatter)
    far_names = {n for n, m in inst if (m.translation - cam.location).length > 9.5 and n in (first.object.name, "TreeLOD")}
    near_names = {n for n, m in inst if (m.translation - cam.location).length < 8.5 and n in (first.object.name, "TreeLOD")}
    check(far_names == {"TreeLOD"} and near_names == {first.object.name},
          "LOD: far %s, near %s" % (sorted(far_names), sorted(near_names)))
    mod.use_lod = False
    first.lod_object = None
    mod.use_camera_viewport = False
    mod.density = 0.5

    print("Material tint")
    geom = scatter.evaluated_get(bpy.context.evaluated_depsgraph_get()).evaluated_geometry()
    ipc = geom.instances_pointcloud() if hasattr(geom, "instances_pointcloud") else None
    cols = ipc.attributes.get("scatter_color") if ipc else None
    if cols is not None:
        vals = [tuple(d.color) for d in cols.data]
        check(vals and all(abs(v[3] - 1.0) < 1e-6 for v in vals) and len({round(v[0], 3) for v in vals}) > 5,
              "every item has its own tint (alpha 1)")
    del cols, ipc, geom
    print("Make Real")
    n_inst = len(instances(scatter))
    ref_pos = sorted((round(m.translation.x, 3), round(m.translation.y, 3)) for _n, m in instances(scatter))
    bpy.context.view_layer.objects.active = scatter
    r = bpy.ops.scatter.make_real()
    real = bpy.data.collections.get("Scatter Real")
    objs = list(real.objects) if real else []
    check(r == {'FINISHED'} and len(objs) == n_inst, "Make Real: one object per item (%d of %d)" % (len(objs), n_inst))
    check(sorted((round(o.matrix_world.translation.x, 3), round(o.matrix_world.translation.y, 3)) for o in objs) == ref_pos,
          "in the same places")
    check(not mod.show_viewport and not mod.show_render and len(instances(scatter)) == 0, "and the scatter is switched off")
    for o in objs:
        bpy.data.objects.remove(o)
    bpy.data.collections.remove(real)
    mod.show_viewport = mod.show_render = True

    print("Path mode")
    saved_rot = (tuple(mod.rotate_min), tuple(mod.rotate_max))
    mod.rotate_min = (0, 0, 0)
    mod.rotate_max = (0, 0, 0)
    cu = bpy.data.curves.new("Road", 'CURVE')
    cu.dimensions = '3D'
    sp = cu.splines.new('POLY')
    sp.points.add(4)
    road_pts = [(-8.0, 4.0, 3.0), (-4.0, 4.0, 3.0), (0.0, 4.0, 3.0), (4.0, 4.0, 3.0), (8.0, 4.0, 3.0)]
    for pt, co in zip(sp.points, road_pts):
        pt.co = (*co, 1.0)
    road = bpy.data.objects.new("Road", cu)
    scene.collection.objects.link(road)
    mod.distribution_mode = 'PATH'
    ri = mod.area_add(object=road, mode='INCLUDE')
    mod.path_spacing = 2.0
    inst = instances(scatter)
    check(len(inst) == 9, "spacing 2 on a 16 m road: 9 items (%d)" % len(inst))
    check(all(abs(m.translation.y - 4.0) < 1e-4 and abs(m.translation.z - 3.0) < 1e-4 for _n, m in inst),
          "on the road, at its height (not dropped)")
    mod.use_on_surfaces = True
    inst = instances(scatter)
    check(all(abs(m.translation.z - terrain_height(terrain, m.translation.x, m.translation.y)) < 1e-3 for _n, m in inst),
          "Drop on Surfaces: on the terrain")
    mod.use_on_surfaces = False
    mod.use_path_vertices = True
    inst = instances(scatter)
    got = sorted((round(m.translation.x, 3), round(m.translation.y, 3)) for _n, m in inst)
    check(got == sorted((round(x, 3), round(y, 3)) for x, y, _z in road_pts), "On Points: one item on every point of the curve (%d)" % len(inst))
    mod.use_path_vertices = False
    mod.path_rows = 3
    mod.path_row_spacing = 1.5
    inst = instances(scatter)
    ys = sorted({round(m.translation.y, 3) for _n, m in inst})
    check(len(inst) == 27 and ys == [2.5, 4.0, 5.5], "3 rows 1.5 m apart (%d items, rows at %s)" % (len(inst), ys))
    mod.path_rows = 1
    mod.path_lateral = 2.0
    inst = instances(scatter)
    check(inst and all(abs(abs(m.translation.y - 4.0) - 2.0) < 1e-3 for _n, m in inst), "side offset 2 m")
    mod.path_lateral = 0.0
    mod.use_path_align = True
    road.rotation_euler = (0.0, 0.0, math.radians(30))
    inst = instances(scatter)
    want = Vector((math.cos(math.radians(30)), math.sin(math.radians(30)), 0.0))
    check(inst and all(abs(m.to_3x3().normalized().col[0].dot(want)) > 0.999 for _n, m in inst),
          "Align to Path: X along the (rotated) road")
    road.rotation_euler = (0.0, 0.0, 0.0)
    mod.use_path_align = False
    mod.area_remove(index=ri)

    print("Reference mode")
    markers = bpy.data.collections.new("Markers")
    scene.collection.children.link(markers)
    marks = []
    for k, (x, y, rz, sc) in enumerate(((-5, -5, 0.3, 1.0), (5, -5, 1.2, 2.0), (-5, 5, 2.0, 0.5), (5, 5, 0.0, 1.5))):
        e = bpy.data.objects.new("Mark%d" % k, None)
        e.location = (x, y, 1.0)
        e.rotation_euler = (0.0, 0.0, rz)
        e.scale = (sc, sc, sc)
        markers.objects.link(e)
        marks.append(e)
    mod.distribution_mode = 'REFERENCE'
    mod.reference_collection = markers
    mod.scale_min, mod.scale_max = (1, 1, 1), (1, 1, 1)
    bpy.context.view_layer.update()
    inst = instances(scatter)
    got = sorted((round(m.translation.x, 3), round(m.translation.y, 3), round(m.translation.z, 3)) for _n, m in inst)
    check(got == sorted((float(e.location.x), float(e.location.y), 1.0) for e in marks), "one item on every marker (%d)" % len(inst))
    mod.use_reference_rotation = True
    mod.use_reference_scale = True
    inst = instances(scatter)
    ok = True
    for e in marks:
        m = min((m for _n, m in inst), key=lambda m: (m.translation - e.location).length)
        ok &= abs(m.to_euler().z - e.rotation_euler.z) < 1e-3 and abs(m.to_scale().x - e.scale.x) < 1e-3
    check(ok, "with the markers' rotation and scale")
    marks[0].location.x = -7.0
    bpy.context.view_layer.update()
    inst = instances(scatter)
    check(any(abs(m.translation.x + 7.0) < 1e-3 for _n, m in inst), "moving a marker moves its item")
    mod.use_on_surfaces = True
    inst = instances(scatter)
    check(all(abs(m.translation.z - terrain_height(terrain, m.translation.x, m.translation.y)) < 1e-3 for _n, m in inst),
          "Drop on Surfaces: markers' items on the terrain")
    mod.use_on_surfaces = False
    mod.use_reference_rotation = mod.use_reference_scale = False
    mod.reference_collection = None
    mod.distribution_mode = 'AREA'

    print("UV mode")
    bpy.ops.mesh.primitive_plane_add(size=4.0, location=(0.0, 12.0, 2.0), rotation=(math.radians(90), 0.0, 0.0))
    wall = bpy.context.object
    wall.name = "Wall"
    terrain_surface = mod.scatter_surfaces[0].object
    mod.surface_remove(index=0)
    mod.surface_add(object=wall)
    mod.surface_mode = 'UV'
    mod.density = 4.0
    inst = instances(scatter)
    check(abs(len(inst) - 64) < 64 * 0.25, "a 4 x 4 m wall at 4 per m²: about 64 items (%d)" % len(inst))
    normal = (wall.matrix_world.to_3x3() @ Vector((0, 0, 1))).normalized()
    check(inst and all(abs(m.translation.y - 12.0) < 1e-3 and abs(m.translation.x) <= 2.0 + 1e-3 and
                       abs(m.translation.z - 2.0) <= 2.0 + 1e-3 for _n, m in inst),
          "on the wall itself")
    check(all(m.to_3x3().normalized().col[2].dot(normal) > 0.999 for _n, m in inst),
          "standing out of the wall, along its normal")
    left = sum(1 for _n, m in inst if m.translation.x < 0)
    check(0.35 * len(inst) < left < 0.65 * len(inst), "spread over the whole wall (%d of %d on the left)" % (left, len(inst)))
    bpy.ops.mesh.primitive_uv_sphere_add(radius=2.0, location=(0.0, -14.0, 3.0))
    ball = bpy.context.object
    ball.name = "Ball"
    mod.surface_remove(index=0)
    mod.surface_add(object=ball)
    inst = instances(scatter)
    center = Vector((0.0, -14.0, 3.0))
    dist_err = max(abs((m.translation - center).length - 2.0) for _n, m in inst) if inst else 1.0
    out_ok = all(m.to_3x3().normalized().col[2].dot((m.translation - center).normalized()) > 0.95 for _n, m in inst)
    below = sum(1 for _n, m in inst if m.translation.z < 3.0)
    check(inst and dist_err < 0.05 and out_ok, "on a sphere, all round, pointing outwards (%d items, err %.3f)" % (len(inst), dist_err))
    check(0.2 * len(inst) < below < 0.8 * len(inst), "also under it (%d of %d)" % (below, len(inst)))
    mod.surface_mode = 'XY'
    mod.surface_remove(index=0)
    mod.surface_add(object=terrain_surface)
    mod.density = 0.5
    mod.rotate_min, mod.rotate_max = saved_rot
    mod.scale_min, mod.scale_max = (0.8, 0.8, 0.8), (1.2, 1.2, 1.2)
    for o in (wall, ball):
        bpy.data.objects.remove(o)

    print("Items one by one")
    gen = sorted((round(m.translation.x, 3), round(m.translation.y, 3)) for _n, m in instances(scatter))
    for o in bpy.context.selected_objects:
        o.select_set(False)
    bpy.context.view_layer.objects.active = scatter
    r = bpy.ops.scatter.edit_items()
    edit_coll = bpy.data.collections.get("Scatter Items (editing)")
    stand_ins = list(edit_coll.objects) if edit_coll else []
    check(r == {'FINISHED'} and mod.use_custom and mod.is_editing and len(stand_ins) == len(gen),
          "Edit Items: every item becomes an object to edit (%d of %d)" % (len(stand_ins), len(gen)))
    check(len(instances(scatter)) == 0, "while editing, the scatter shows nothing itself")
    check(sorted((round(o.matrix_world.translation.x, 3), round(o.matrix_world.translation.y, 3)) for o in stand_ins) == gen,
          "at the items' places")
    moved = stand_ins[0]
    moved.location = (moved.location.x + 0.5, moved.location.y, moved.location.z + 1.0)
    moved.rotation_euler = (0.0, 0.0, 1.0)
    moved.scale = (2.0, 2.0, 2.0)
    bpy.data.objects.remove(stand_ins[1])
    dup = stand_ins[2].copy()
    dup.location = (9.0, 9.0, 0.0)
    edit_coll.objects.link(dup)
    bpy.context.view_layer.update()
    want_moved = moved.matrix_world.copy()
    bpy.context.view_layer.objects.active = scatter
    r = bpy.ops.scatter.finish_items()
    inst = instances(scatter)
    check(r == {'FINISHED'} and not mod.is_editing and bpy.data.collections.get("Scatter Items (editing)") is None,
          "Finish removes the objects used to edit")
    check(len(mod.custom_items) == len(gen) and len(inst) == len(gen),
          "one deleted and one duplicated: the same count (%d)" % len(inst))
    check(any((m.translation - want_moved.translation).length < 1e-4 and abs(m.to_scale().x - 2.0) < 1e-4 and
              abs(m.to_euler().z - 1.0) < 1e-4 for _n, m in inst), "the moved item is where it was put, rotated and scaled")
    check(any(abs(m.translation.x - 9.0) < 1e-4 and abs(m.translation.y - 9.0) < 1e-4 for _n, m in inst), "and the duplicate is there")
    mod.density = 2.0
    check(len(instances(scatter)) == len(gen), "custom items do not change with the generator settings")
    path_custom = os.path.join(TMP, "custom.blend")
    bpy.ops.wm.save_as_mainfile(filepath=path_custom)
    bpy.ops.wm.open_mainfile(filepath=path_custom)
    scene = bpy.context.scene
    scatter = bpy.data.objects["Scatter"]
    mod = scatter.modifiers["Scatter"]
    terrain = bpy.data.objects["Terrain"]
    check(mod.use_custom and len(mod.custom_items) == len(gen) and len(instances(scatter)) == len(gen),
          "save and open keeps the hand placed items")
    bpy.context.view_layer.objects.active = scatter
    bpy.ops.scatter.back_to_generated()
    mod.density = 0.5
    check(not mod.use_custom and len(instances(scatter)) == len(gen), "Back to Generated")

    print("Viewport display")
    n_full = len(instances(scatter))
    mod.display_percent = 25.0
    n_part = len(instances(scatter))
    check(0.15 * n_full < n_part < 0.35 * n_full, "viewport density 25%% shows about a quarter (%d of %d)" % (n_part, n_full))
    mod.display_percent = 100.0
    mod.display_mode = 'BOUNDS'
    dg = bpy.context.evaluated_depsgraph_get()
    dg.update()
    boxes = [i for i in dg.object_instances if i.is_instance and i.parent and i.parent.original == scatter]
    check(len(boxes) == n_full, "boxes: one per item (%d)" % len(boxes))
    mod.display_mode = 'POINTS'
    dg.update()
    geom = scatter.evaluated_get(dg).evaluated_geometry()
    pc = geom.pointcloud
    n_pts = len(pc.points) if pc is not None else None
    check(n_pts == n_full, "points: one per item (%s)" % n_pts)
    del pc, geom
    mod.display_mode = 'PROXY'
    dg.update()
    proxies = [len(i.object.data.polygons) for i in dg.object_instances
               if i.is_instance and i.parent and i.parent.original == scatter and i.object.type == 'MESH']
    check(len(proxies) == n_full and max(proxies) <= 120,
          "proxy: one light stand-in per item (%d, at most %d faces)" % (len(proxies), max(proxies or [0])))
    mod.display_mode = 'FULL'

    print("Render uses everything")
    scene.render.engine = 'CYCLES'
    scene.cycles.samples = 4
    scene.render.resolution_x, scene.render.resolution_y = 64, 48
    cam_data = bpy.data.cameras.new("Cam")
    cam = bpy.data.objects.new("Cam", cam_data)
    scene.collection.objects.link(cam)
    cam.location = (0, -30, 18)
    cam.rotation_euler = (math.radians(60), 0, 0)
    scene.camera = cam
    sun = bpy.data.objects.new("Sun", bpy.data.lights.new("Sun", 'SUN'))
    scene.collection.objects.link(sun)
    mod.display_mode = 'POINTS'
    mod.display_percent = 10.0
    scene.render.filepath = os.path.join(TMP, "scatter.png")
    bpy.ops.render.render(write_still=True)
    img = bpy.data.images.load(scene.render.filepath)
    arr = np.array(img.pixels[:]).reshape(48, 64, 4)
    check(arr[..., :3].std() > 0.01, "the render shows the scattered trees")
    mod.display_mode = 'FULL'
    mod.display_percent = 100.0

    print("Tint in a render")
    bpy.ops.mesh.primitive_cube_add(size=0.6, location=(0.0, -6.0, 0.5))
    white = bpy.context.object
    white.name = "WhiteCube"
    wm = bpy.data.materials.new("White")
    wm.use_nodes = True
    wm.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value = (1, 1, 1, 1)
    white.data.materials.append(wm)
    tint_scatter_ob = bpy.data.objects.new("TintScatter", bpy.data.meshes.new("TintScatter"))
    scene.collection.objects.link(tint_scatter_ob)
    tm = tint_scatter_ob.modifiers.new("Scatter", 'SCATTER')
    tm.item_add(object=white)
    tm.surface_add(object=bpy.data.objects["Terrain"])
    tm.density = 0.3
    tm.tint_color_a = tm.tint_color_b = (1.0, 0.0, 0.0)
    tm.tint_hue = tm.tint_saturation = tm.tint_value = 0.0
    bpy.context.view_layer.objects.active = tint_scatter_ob
    for o in bpy.context.selected_objects:
        o.select_set(False)
    tint_scatter_ob.select_set(True)
    bpy.ops.scatter.tint_materials()
    check(any(n.label == "Scatter Tint" for n in wm.node_tree.nodes), "Tint Materials adds the tint nodes")
    scatter.modifiers["Scatter"].show_render = False
    cam2 = bpy.data.objects.new("TopCam", bpy.data.cameras.new("TopCam"))
    scene.collection.objects.link(cam2)
    cam2.data.type = 'ORTHO'
    cam2.data.ortho_scale = 21.0
    cam2.location = (0, 0, 30)
    cam2.rotation_euler = (0, 0, 0)
    scene.camera = cam2
    scene.render.engine = 'CYCLES'
    scene.cycles.samples = 4
    scene.render.resolution_x = scene.render.resolution_y = 128
    scene.view_settings.view_transform = 'Standard'
    scene.render.filepath = os.path.join(TMP, "tint.png")
    bpy.ops.render.render(write_still=True)
    img = bpy.data.images.load(scene.render.filepath)
    px = np.array(img.pixels[:]).reshape(128, 128, 4)
    # the white cube at (0, -6): pixel column 64, row (−6 + 10.5) / 21 * 128
    row = int((-6.0 + 10.5) / 21.0 * 128)
    cube_px = px[row - 1:row + 2, 63:66, :3].mean(axis=(0, 1))
    reds = ((px[..., 0] > 0.3) & (px[..., 1] < 0.5 * px[..., 0]) & (px[..., 2] < 0.5 * px[..., 0])).sum()
    check(reds > 20, "the scattered cubes render red (%d red pixels)" % reds)
    check(cube_px[1] > 0.6 * cube_px[0], "the original cube stays white (%s)" % np.round(cube_px, 2))
    bpy.data.objects.remove(tint_scatter_ob)
    bpy.data.objects.remove(white)
    scatter.modifiers["Scatter"].show_render = True

    print("Effects")
    import numpy as np
    bpy.ops.mesh.primitive_plane_add(size=30, location=(0, 0, 0))
    fx_ground = bpy.context.object
    fx_ground.name = "FX Ground"
    fx_tree = make_tree("FX Tree", height=1.0, radius=0.2)
    bpy.ops.object.select_all(action='DESELECT')
    fx_tree.select_set(True)
    fx_ground.select_set(True)
    bpy.context.view_layer.objects.active = fx_ground
    bpy.ops.object.scatter_new()
    fx = bpy.context.object
    fx.name = "FX Scatter"
    fmod = fx.modifiers["Scatter"]
    fmod.density = 4.0
    fmod.scale_min = fmod.scale_max = (1.0, 1.0, 1.0)
    base = instances(fx)
    bpy.ops.mesh.primitive_cube_add(size=1.0, location=(0, 0, 0))
    house = bpy.context.object
    house.name = "FX House"
    house.hide_render = True
    ri = fmod.rule_add(input='OBJECT', target='DENSITY')
    rule = fmod.scatter_rules[ri]
    rule.object = house
    rule.input_from, rule.input_to, rule.value_from, rule.value_to = 0.0, 6.0, 0.0, 1.0
    near_house = lambda m, r: max(abs(m.translation.x), abs(m.translation.y)) < r
    inst = instances(fx)
    n_near = sum(1 for _n, m in inst if near_house(m, 1.5))
    n_near0 = sum(1 for _n, m in base if near_house(m, 1.5))
    far = lambda lst: sum(1 for _n, m in lst if max(abs(m.translation.x), abs(m.translation.y)) > 8)
    check(rule.name == "Density by FX House", "an effect is named after what it does (%s)" % rule.name)
    check(n_near < 0.3 * n_near0 and far(inst) == far(base),
          "density by distance to an object: few items by the house (%d of %d), all far away" % (n_near, n_near0))
    rule.enabled = False
    check(len(instances(fx)) == len(base), "a disabled effect changes nothing")
    rule.enabled = True
    si = fmod.rule_add(input='NOISE', target='SCALE')
    srule = fmod.scatter_rules[si]
    srule.input_from, srule.input_to, srule.value_from, srule.value_to = 0.3, 0.7, 0.5, 2.0
    srule.noise_size = 5.0
    sizes = [m.to_scale().z for _n, m in instances(fx)]
    check(min(sizes) < 0.7 and max(sizes) > 1.5, "scale by noise: small and big patches (%.2f to %.2f)" % (min(sizes), max(sizes)))
    fmod.rule_move(index=si, direction=-1)
    check(fmod.scatter_rules[0].input == 'NOISE' and fmod.active_rule_index == 0, "effects can be reordered")
    fmod.rule_remove(index=0)
    check(len(fmod.scatter_rules) == 1, "an effect can be removed")
    rule = fmod.scatter_rules[0]   # entries move when the list changes: look them up again
    # an open curve as the object: fewer items along a path
    bpy.ops.curve.primitive_bezier_curve_add(location=(0, 8, 0))
    path = bpy.context.object
    path.data.splines[0].bezier_points[0].co = (-12, 0, 0)
    path.data.splines[0].bezier_points[1].co = (12, 0, 0)
    for bp in path.data.splines[0].bezier_points:
        bp.handle_left_type = bp.handle_right_type = 'VECTOR'
    path_name = path.name
    rule.object = path
    rule.input_to = 1.0
    strip = lambda lst: sum(1 for _n, m in lst if abs(m.translation.y - 8) < 0.25 and abs(m.translation.x) < 10)
    beside = lambda lst: sum(1 for _n, m in lst if 2.0 < abs(m.translation.y - 8) < 3.0 and abs(m.translation.x) < 10)
    on_path, on_path0 = strip(instances(fx)), strip(base)
    check(on_path < 0.3 * on_path0 and beside(instances(fx)) == beside(base),
          "density by distance to a curve: few items on the path (%d of %d), all beside it" % (on_path, on_path0))
    # save and open keep the effects
    fx_path = os.path.join(TMP, "effects.blend")
    ref = sorted((round(m.translation.x, 3), round(m.translation.y, 3)) for _n, m in instances(fx))
    bpy.ops.wm.save_as_mainfile(filepath=fx_path)
    bpy.ops.wm.open_mainfile(filepath=fx_path)
    fx = bpy.data.objects["FX Scatter"]
    fmod = fx.modifiers["Scatter"]
    check(len(fmod.scatter_rules) == 1 and fmod.scatter_rules[0].object == bpy.data.objects[path_name] and
          sorted((round(m.translation.x, 3), round(m.translation.y, 3)) for _n, m in instances(fx)) == ref,
          "save and open: the effects and the items are the same")
    fmod.rule_remove(index=0)

    print("Shadows")
    fmod = bpy.data.objects["FX Scatter"].modifiers["Scatter"]
    fx = bpy.data.objects["FX Scatter"]
    check(instance_attr(fx, "scatter_shadow") is None, "no shadow attribute while every item casts shadows")
    fmod.scatter_items[0].cast_shadows = False
    vals = instance_attr(fx, "scatter_shadow")
    check(vals is not None and len(vals) > 0 and max(vals) == 0.0, "an item set not to cast shadows is marked (%d)" % len(vals or []))
    fmod.scatter_items[0].cast_shadows = True
    bpy.ops.object.camera_add(location=(-14, 0, 2), rotation=(math.radians(85), 0, math.radians(-90)))
    fx_cam = bpy.context.object
    fmod.camera = fx_cam
    fmod.use_shadow_distance = True
    fmod.shadow_distance = 12.0
    vals = instance_attr(fx, "scatter_shadow")
    locs = [m.translation for _n, m in instances(fx)]
    ok = vals is not None and len(vals) == len(locs) and all(
        (v == 1.0) == ((loc - fx_cam.location).length <= 12.0) for v, loc in zip(vals, locs))
    check(ok and 0 < sum(vals) < len(vals),
          "shadow distance: items near the camera cast shadows, far ones not (%d of %d)" % (sum(vals or []), len(vals or [])))
    # Cycles: the ground is brighter where items cast no shadows
    scene = bpy.context.scene
    old_engine, old_cam = scene.render.engine, scene.camera
    scene.render.engine = 'CYCLES'
    scene.cycles.samples = 4
    scene.cycles.device = 'CPU'
    scene.render.resolution_x = scene.render.resolution_y = 48
    bpy.ops.object.camera_add(location=(0, 0, 40))
    top = bpy.context.object
    top.data.type = 'ORTHO'
    top.data.ortho_scale = 30
    scene.camera = top
    # Only this test's objects in the render (the scene holds the earlier tests' ones too).
    hidden = [o for o in scene.objects if not o.hide_render and not o.name.startswith("FX ")]
    for o in hidden:
        o.hide_render = True
    bpy.ops.object.light_add(type='SUN', rotation=(math.radians(50), 0, 0))
    sun = bpy.context.object
    sun.data.energy = 1.0
    scene.view_settings.view_transform = 'Standard'
    fmod.use_shadow_distance = False
    fx_tree_ob = bpy.data.objects["FX Tree"]
    fx_tree_ob.scale = (1, 1, 1)
    def ground_brightness():
        path_png = os.path.join(TMP, "shadow.png")
        scene.render.filepath = path_png
        bpy.ops.render.render(write_still=True)
        img = bpy.data.images.load(path_png, check_existing=False)
        px = np.array(img.pixels[:]).reshape(48, 48, 4)
        bpy.data.images.remove(img)

        return px[..., :3].mean(axis=2)
    with_sh = ground_brightness()
    fmod.scatter_items[0].cast_shadows = False
    no_sh = ground_brightness()
    check(no_sh.mean() > with_sh.mean() * 1.03,
          "Cycles: no shadows from items set not to cast them (%.3f vs %.3f)" % (no_sh.mean(), with_sh.mean()))
    fmod.scatter_items[0].cast_shadows = True
    fmod.camera = fx_cam
    fmod.use_shadow_distance = True
    fmod.shadow_distance = 14.0      # the camera is at x = -14: the left half keeps its shadows
    part = ground_brightness()
    # 48 pixels over 30 m: near = x -13.75..-3.75, y -5..5 (all within 14 m of the camera, and
    # their shadows too); far = x beyond 3.75 m (all further than 14 m).
    left = part[16:32, 2:18].mean() - with_sh[16:32, 2:18].mean()
    right = part[:, 30:].mean() - with_sh[:, 30:].mean()
    check(abs(left) < 0.01 and right > 0.01,
          "Cycles: shadows only near the camera (near %+.3f, far %+.3f)" % (left, right))
    scene.render.engine, scene.camera = old_engine, old_cam
    for o in hidden:
        o.hide_render = False
    bpy.context.view_layer.objects.active = fx
    for o in (top, sun, fx_cam):
        bpy.data.objects.remove(o)
    bpy.context.view_layer.update()

    print("Animation variants")
    bpy.ops.mesh.primitive_cube_add(size=0.5, location=(0, 0, -30))
    bob = bpy.context.object
    bob.name = "FX Bob"
    bob.shape_key_add(name="Basis")
    tall = bob.shape_key_add(name="Tall")
    for v in tall.data:
        if v.co.z > 0:
            v.co.z += 2.0
    tall.value = 0.0
    tall.keyframe_insert("value", frame=1)
    tall.value = 1.0
    tall.keyframe_insert("value", frame=41)
    fmod.use_shadow_distance = False
    fmod.item_add(object=bob)
    fmod.scatter_items[0].probability = 0.0
    fmod.active_item_index = 1
    fmod.scatter_items[1].probability = 60.0
    with bpy.context.temp_override(object=fx, active_object=fx):
        r = bpy.ops.scatter.anim_variants(count=4, spread=30, loop=False)
    names = [i.object.name for i in fmod.scatter_items if i.object]
    variants = [o for o in bpy.data.objects if o.get("scatter_anim_source") == "FX Bob"]
    probs = [i.probability for i in fmod.scatter_items[1:]]
    check(r == {'FINISHED'} and len(variants) == 3 and len(fmod.scatter_items) == 5 and
          abs(sum(probs) - 60.0) < 1e-3 and max(probs) - min(probs) < 1e-3,
          "4 variants share the item's probability (%s)" % [round(p, 1) for p in probs])
    scene.frame_set(35)
    dg = bpy.context.evaluated_depsgraph_get()
    heights = sorted(round(max(v.co.z for v in o.evaluated_get(dg).data.vertices), 2)
                     for o in [bob] + variants)
    check(len(set(heights)) == 4, "at frame 35 the variants are at different points of the animation (%s)" % heights)
    kinds = {}
    for n, m in instances(fx):
        kinds[n] = kinds.get(n, 0) + 1
    check(all(kinds.get(o.name, 0) > 10 for o in [bob] + variants),
          "all variants are scattered (%s)" % sorted(kinds.values()))
    with bpy.context.temp_override(object=fx, active_object=fx):
        bpy.ops.scatter.anim_variants_remove()
    check(len(fmod.scatter_items) == 2 and abs(fmod.scatter_items[1].probability - 60.0) < 1e-3 and
          not [o for o in bpy.data.objects if o.get("scatter_anim_source")],
          "removing the variants gives the share back and deletes them")
    for name in ("FX Scatter", "FX Ground", "FX Tree", "FX House", "FX Bob", path_name):
        if name in bpy.data.objects:
            bpy.data.objects.remove(bpy.data.objects[name])
    scatter = bpy.data.objects["Scatter"]
    mod = scatter.modifiers["Scatter"]
    scene = bpy.context.scene

    print("Path side, band side, area overrides, Look At, avoid")
    from mathutils import Vector as V
    bpy.ops.mesh.primitive_plane_add(size=40, location=(0, 0, 0))
    g2 = bpy.context.object
    g2.name = "SD Ground"
    sd_tree = make_tree("SD Tree", height=1.0, radius=0.2)
    sd_rock = make_tree("SD Rock", height=0.3, radius=0.3)

    def sd_scatter(name, items, density=2.0):
        o = bpy.data.objects.new(name, bpy.data.meshes.new(name))
        bpy.context.scene.collection.objects.link(o)
        m = o.modifiers.new("Scatter", 'SCATTER')
        m.surface_add(object=g2)
        for it in items:
            m.item_add(object=it)
        m.density = density
        m.scale_min = m.scale_max = (1.0, 1.0, 1.0)
        return o, m

    def straight_curve(name, y=0.0, cyclic=False, radius=None):
        cu = bpy.data.curves.new(name, 'CURVE')
        cu.dimensions = '3D'
        sp = cu.splines.new('POLY')
        if radius is None:
            sp.points.add(1)
            sp.points[0].co = (-15, y, 0, 1)
            sp.points[1].co = (15, y, 0, 1)
        else:
            sp.points.add(31)
            for k, pt in enumerate(sp.points):
                a = k * math.tau / 32
                pt.co = (radius * math.cos(a), radius * math.sin(a), 0, 1)
        sp.use_cyclic_u = cyclic or radius is not None
        o = bpy.data.objects.new(name, cu)
        bpy.context.scene.collection.objects.link(o)
        return o

    line = straight_curve("SD Path")
    po, pm = sd_scatter("SD PathScatter", [sd_tree])
    pm.distribution_mode = 'PATH'
    pm.area_add(object=line, mode='INCLUDE')
    pm.path_spacing = 2.0
    pm.path_rows = 3
    pm.path_row_spacing = 1.0
    pm.use_on_surfaces = False
    pm.rotate_max = (0, 0, 0)
    rows = lambda: sorted({round(m.translation.y, 2) for _n, m in instances(po)})
    pm.path_side = 0.0
    r0 = rows()
    pm.path_side = 1.0
    r1 = rows()
    pm.path_side = -1.0
    r_1 = rows()
    check(r0 == [-1.0, 0.0, 1.0] and r1 == [-2.0, -1.0, 0.0] and r_1 == [0.0, 1.0, 2.0],
          "path Side: centred %s, right %s, left %s" % (r0, r1, r_1))

    bo, bm = sd_scatter("SD BandScatter", [sd_tree], density=4.0)
    bi = bm.area_add(object=line, mode='INCLUDE')
    band = bm.scatter_areas[bi]
    band.thickness = 4.0
    ys = lambda: [m.translation.y for _n, m in instances(bo)]
    band.side = 0.0
    y0 = ys()
    bm.scatter_areas[bi].side = 1.0
    y1 = ys()
    bm.scatter_areas[bi].side = -1.0
    y_1 = ys()
    check(y0 and min(y0) > -2.01 and max(y0) < 2.01 and min(y1) > -4.01 and max(y1) < 0.01 and
          min(y_1) > -0.01 and max(y_1) < 4.01 and len(y1) > 0.8 * len(y0),
          "band Side: centred %.1f..%.1f, right %.1f..%.1f, left %.1f..%.1f" % (
              min(y0), max(y0), min(y1), max(y1), min(y_1), max(y_1)))

    # Per-area override: a small circle inside a big one, with its own density, scale and item.
    big = straight_curve("SD Big", radius=14.0)
    small = straight_curve("SD Small", radius=5.0)
    oo, om = sd_scatter("SD Override", [sd_tree, sd_rock], density=3.0)
    om.area_add(object=big, mode='INCLUDE')
    si = om.area_add(object=small, mode='INCLUDE')
    base = instances(oo)
    inner0 = [m for _n, m in base if m.translation.to_2d().length < 4.5]
    om.scatter_areas[si].use_override = True
    om.scatter_areas[si].density = 0.3
    om.scatter_areas[si].scale = 2.0
    om.scatter_areas[si].use_items[1] = True          # only the rock in the small circle
    inst = instances(oo)
    inner = [(n, m) for n, m in inst if m.translation.to_2d().length < 4.5]
    outer = [(n, m) for n, m in inst if 6.0 < m.translation.to_2d().length < 13.0]
    ratio = len(inner) / max(len(inner0), 1)
    check(inner and all(n == "SD Rock" for n, _m in inner) and 0.2 < ratio < 0.4 and
          all(abs(m.to_scale().z - 2.0) < 1e-3 for _n, m in inner) and
          {n for n, _m in outer} == {"SD Tree", "SD Rock"} and
          all(abs(m.to_scale().z - 1.0) < 1e-3 for _n, m in outer),
          "area override: only rocks, twice as big, %d%% of the items inside; both items outside" %
          (100 * ratio))

    # Look At: the items' -Y side faces the camera, or an object.
    bpy.ops.object.camera_add(location=(0, -30, 1))
    sd_cam = bpy.context.object
    lo, lm = sd_scatter("SD Look", [sd_tree], density=0.3)
    lm.camera = sd_cam
    lm.look_at = 'CAMERA'
    def facing(target):
        worst = 1.0
        for _n, m in instances(lo):
            front = -(m.to_3x3() @ V((0, 1, 0)))
            to = (target - m.translation)
            front.z = to.z = 0.0
            if front.length > 1e-6 and to.length > 1e-6:
                worst = min(worst, front.normalized().dot(to.normalized()))
        return worst
    w_cam = facing(sd_cam.location)
    bpy.ops.object.empty_add(location=(12, 12, 0))
    target = bpy.context.object
    lm.look_at = 'OBJECT'
    lm.look_at_object = target
    w_obj = facing(target.location)
    target.location = (-12, 5, 0)
    w_moved = facing(target.location)
    check(w_cam > 0.999 and w_obj > 0.999 and w_moved > 0.999,
          "Look At: the items face the camera (%.4f), an object (%.4f), and follow it (%.4f)" %
          (w_cam, w_obj, w_moved))

    # Avoid: grass keeps clear of the trees of another scatter.
    to_, tm = sd_scatter("SD Trees", [sd_tree], density=0.05)
    tm.scatter_items[0].collision_radius = 2.0
    go, gm = sd_scatter("SD Grass", [sd_rock], density=3.0)
    n_before = len(instances(go))
    gm.avoid_add(object=to_)
    trees = [m.translation.to_2d() for _n, m in instances(to_)]
    t_rad = instance_attr(to_, "scatter_radius")
    g_rad = instance_attr(go, "scatter_radius")
    grass = [m.translation.to_2d() for _n, m in instances(go)]
    worst = min(((g - t).length - tr - gr for g, gr in zip(grass, g_rad) for t, tr in zip(trees, t_rad)),
                default=1.0)
    check(trees and t_rad and abs(t_rad[0] - 2.0) < 1e-4 and len(grass) < n_before and worst >= -1e-3,
          "avoid: the grass keeps clear of %d trees (%d of %d left, closest gap %.3f m)" %
          (len(trees), len(grass), n_before, worst))
    gm.scatter_avoids[0].enabled = False
    check(len(instances(go)) == n_before, "a disabled avoid changes nothing")
    gm.scatter_avoids[0].enabled = True
    gm.scatter_avoids[0].margin = 1.0
    check(len(instances(go)) < len(grass), "the margin keeps more room")
    sd_path = os.path.join(TMP, "side.blend")
    ref = sorted((round(m.translation.x, 3), round(m.translation.y, 3)) for _n, m in instances(go))
    bpy.ops.wm.save_as_mainfile(filepath=sd_path)
    bpy.ops.wm.open_mainfile(filepath=sd_path)
    go = bpy.data.objects["SD Grass"]
    oo = bpy.data.objects["SD Override"]
    om = oo.modifiers["Scatter"]
    check(sorted((round(m.translation.x, 3), round(m.translation.y, 3)) for _n, m in instances(go)) == ref and
          go.modifiers["Scatter"].scatter_avoids[0].object.name == "SD Trees" and
          om.scatter_areas[1].use_override and om.scatter_areas[1].use_items[1] and
          not om.scatter_areas[1].use_items[0] and bpy.data.objects["SD Look"].modifiers["Scatter"].look_at == 'OBJECT',
          "save and open keep sides, overrides, Look At and avoid")
    for o in [o for o in bpy.data.objects if o.name.startswith("SD ")]:
        bpy.data.objects.remove(o)

    print("Grid layout")
    bpy.ops.mesh.primitive_plane_add(size=20, location=(0, 0, 0))
    gg = bpy.context.object
    gg.name = "GR Ground"
    gr_tree = make_tree("GR Tree", height=1.0, radius=0.2)
    gro = bpy.data.objects.new("GR Grid", bpy.data.meshes.new("GR Grid"))
    bpy.context.scene.collection.objects.link(gro)
    grm = gro.modifiers.new("Scatter", 'SCATTER')
    grm.surface_add(object=gg)
    grm.item_add(object=gr_tree)
    grm.area_layout = 'GRID'
    grm.grid_spacing = (2.0, 4.0)
    grm.max_items = 100000

    def grid_xy():
        return sorted((round(m.translation.x, 3), round(m.translation.y, 3)) for _n, m in instances(gro))

    pts = grid_xy()
    xs = sorted({p[0] for p in pts})
    ys = sorted({p[1] for p in pts})
    check(len(pts) == len(xs) * len(ys) and len(xs) in (10, 11) and len(ys) in (5, 6) and
          all(abs(b - a - 2.0) < 1e-3 for a, b in zip(xs, xs[1:])) and
          all(abs(b - a - 4.0) < 1e-3 for a, b in zip(ys, ys[1:])),
          "grid: %d columns 2 m apart and %d rows 4 m apart (%d items)" % (len(xs), len(ys), len(pts)))
    check(all(abs(x) <= 10.001 and abs(y) <= 10.001 for x, y in pts), "grid: only on the ground")
    grm.grid_row_offset = 0.5
    pts = grid_xy()
    rows = {}
    for x, y in pts:
        rows.setdefault(y, []).append(x)
    shifts = sorted({round(min(v) % 2.0, 3) for v in rows.values()})
    check(len(shifts) == 2 and abs(abs(shifts[1] - shifts[0]) - 1.0) < 1e-3,
          "row shift 0.5: every other row moves half a column (%s)" % shifts)
    grm.grid_row_offset = 0.0
    grm.grid_angle = math.radians(45)
    pts = grid_xy()
    p0 = min(pts, key=lambda p: p[0] ** 2 + p[1] ** 2)
    nb = sorted(((x - p0[0]) ** 2 + (y - p0[1]) ** 2, x - p0[0], y - p0[1]) for x, y in pts if (x, y) != p0)[0]
    check(abs(math.sqrt(nb[0]) - 2.0) < 1e-3 and abs(abs(nb[1]) - abs(nb[2])) < 1e-3,
          "angle 45: the nearest neighbour is 2 m away along the diagonal")
    grm.grid_angle = 0.0
    grm.grid_offset = (0.5, 0.25)
    pts2 = grid_xy()
    check(all(abs((x - 0.5) / 2.0 - round((x - 0.5) / 2.0)) < 1e-3 and
              abs((y - 0.25) / 4.0 - round((y - 0.25) / 4.0)) < 1e-3 for x, y in pts2),
          "offset moves the whole grid")
    grm.grid_offset = (0.0, 0.0)
    grm.grid_jitter = 0.5
    pts3 = grid_xy()
    check(all(abs(x / 2.0 - round(x / 2.0)) <= 0.251 for x, _y in pts3) and
          any(abs(x / 2.0 - round(x / 2.0)) > 0.01 for x, _y in pts3),
          "jitter moves the items, within a quarter of the spacing")
    grm.grid_jitter = 0.0
    grm.max_items = 20
    check(len(instances(gro)) <= 30, "Max Items widens the grid (%d items)" % len(instances(gro)))
    grm.max_items = 100000
    gr_path = os.path.join(TMP, "grid.blend")
    ref = grid_xy()
    bpy.ops.wm.save_as_mainfile(filepath=gr_path)
    bpy.ops.wm.open_mainfile(filepath=gr_path)
    gro = bpy.data.objects["GR Grid"]
    check(grid_xy() == ref and gro.modifiers["Scatter"].area_layout == 'GRID' and
          tuple(gro.modifiers["Scatter"].grid_spacing) == (2.0, 4.0),
          "save and open keep the grid")
    for o in [o for o in bpy.data.objects if o.name.startswith("GR ")]:
        bpy.data.objects.remove(o)
    scatter = bpy.data.objects["Scatter"]
    mod = scatter.modifiers["Scatter"]
    scene = bpy.context.scene

    print("Save, open, copy and paste")
    ref = sorted((n, tuple(round(c, 4) for c in m.translation)) for n, m in instances(scatter))
    path_blend = os.path.join(TMP, "scatter.blend")
    bpy.ops.wm.save_as_mainfile(filepath=path_blend)
    bpy.ops.wm.open_mainfile(filepath=path_blend)
    scatter = bpy.data.objects["Scatter"]
    got = sorted((n, tuple(round(c, 4) for c in m.translation)) for n, m in instances(scatter))
    check(got == ref, "save and open: the same %d items in the same places" % len(ref))
    for o in bpy.context.scene.objects:
        o.select_set(True)
    bpy.ops.view3d.copybuffer()
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.ops.view3d.pastebuffer()
    scatter = bpy.data.objects["Scatter"]
    got = sorted((n, tuple(round(c, 4) for c in m.translation)) for n, m in instances(scatter))
    check(got == ref, "copy and paste into another file: the same items")
    m2 = scatter.modifiers["Scatter"]
    check(all(s.object is not None and s.object.name in bpy.context.scene.objects for s in m2.scatter_surfaces),
          "the pasted scatter uses the pasted terrain")
    bpy.ops.view3d.pastebuffer()
    s2 = bpy.data.objects.get("Scatter.001")
    m3 = s2.modifiers["Scatter"] if s2 else None
    check(m3 is not None and m3.scatter_surfaces[0].object.name == "Terrain.001" and
          sorted(i.object.name for i in m3.scatter_items) == ["Bush.001", "Tree.001"],
          "a second paste uses its own pasted terrain and items")
    bpy.ops.wm.read_factory_settings(use_empty=True)
    with bpy.data.libraries.load(path_blend, link=False) as (src, dst):
        dst.objects = ["Scatter"]
    for o in dst.objects:
        bpy.context.scene.collection.objects.link(o)
    scatter = bpy.data.objects["Scatter"]
    m4 = scatter.modifiers["Scatter"]
    check(m4.scatter_surfaces[0].object is not None and len(m4.scatter_items) == 2,
          "appending the scatter brings its terrain and items along")
    dg = bpy.context.evaluated_depsgraph_get()
    dg.update()

    print("Own direction per item")
    bpy.ops.mesh.primitive_plane_add(size=20.0, location=(0.0, 0.0, 0.0), rotation=(math.radians(30), 0.0, 0.0))
    slope = bpy.context.object
    slope.name = "Slope"
    slope_normal = (slope.matrix_world.to_3x3() @ Vector((0, 0, 1))).normalized()
    tree_d = make_tree("Dir Tree", height=2.0, radius=0.3)
    rock_d = make_tree("Dir Rock", height=0.4, radius=0.4)
    od = bpy.data.objects.new("Dir Scatter", bpy.data.meshes.new("Dir Scatter"))
    bpy.context.scene.collection.objects.link(od)
    dm = od.modifiers.new("Scatter", 'SCATTER')
    dm.surface_add(object=slope)
    dm.item_add(object=tree_d)
    dm.item_add(object=rock_d)
    dm.density = 1.0
    dm.rotate_min = dm.rotate_max = (0.0, 0.0, 0.0)
    dm.direction = 1.0
    rock_item = next(it for it in dm.scatter_items if it.object == rock_d)
    check(not rock_item.use_direction and abs(rock_item.direction - 1.0) < 1e-6,
          "a new item follows the scatter's Direction (own direction off, 1 when turned on)")
    rock_item.use_direction = True
    rock_item.direction = 0.0

    def ups(name):
        return [m.to_3x3().normalized().col[2] for n, m in instances(od) if n == name]
    t_up, r_up = ups("Dir Tree"), ups("Dir Rock")
    check(t_up and all(u.dot(Vector((0, 0, 1))) > 0.999 for u in t_up),
          "trees stand straight up on the slope (%d)" % len(t_up))
    check(r_up and all(u.dot(slope_normal) > 0.999 for u in r_up),
          "rocks with their own Direction 0 lie along the slope (%d)" % len(r_up))
    rock_item.direction = 0.5
    r_half = ups("Dir Rock")
    want = (slope_normal * 0.5 + Vector((0, 0, 1)) * 0.5).normalized()
    check(r_half and all(u.dot(want) > 0.999 for u in r_half), "Direction 0.5: half way")
    rock_item.use_direction = False
    check(all(u.dot(Vector((0, 0, 1))) > 0.999 for u in ups("Dir Rock")),
          "turned off again: the scatter's Direction (straight up)")

    print("A scatter inside its own item collection")
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    bpy.ops.mesh.primitive_plane_add(size=6)
    ground = bpy.context.object
    loop_items = bpy.data.collections.new("Loop Items")
    scene.collection.children.link(loop_items)
    cube = make_tree("Loop Cube", 0.2, 0.1, (0, 0, 0))
    scene.collection.objects.unlink(cube)
    loop_items.objects.link(cube)

    def loop_scatter(name):
        ob = bpy.data.objects.new(name, bpy.data.meshes.new(name))
        scene.collection.objects.link(ob)
        m = ob.modifiers.new("Scatter", 'SCATTER')
        m.surface_add(object=ground)
        m.item_add(collection=loop_items)
        m.density = 1
        return ob

    first = loop_scatter("Loop A")
    outside = len([n for n, _m in instances(first) if n == "Loop Cube"])
    loop_items.objects.link(first)
    names = [n for n, _m in instances(first)]
    check(outside > 5 and names.count("Loop Cube") == outside and "Loop A" not in names,
          "it leaves itself out, the other items stay (%d of %d)" % (names.count("Loop Cube"), outside))
    second = loop_scatter("Loop B")
    loop_items.objects.link(second)
    counts = [[n for n, _m in instances(ob)].count("Loop Cube") for ob in (first, second)]
    check(counts == [outside, outside], "two scatters in their own collection (%s)" % counts)
    bpy.context.view_layer.objects.active = first
    for ob in scene.objects:
        ob.select_set(ob == first)
    bpy.ops.object.convert(target='MESH', keep_original=True)
    check(first.modifiers and len([ob for ob in scene.objects if not ob.modifiers]) > 2,
          "converted with Keep Original")
    pair = [loop_scatter("Pair A"), loop_scatter("Pair B")]
    for ob, other in (pair, pair[::-1]):
        ob.modifiers[0].item_add(object=other)
    check(all(len(instances(ob)) > 0 for ob in pair), "two scatters with each other as items")
except Exception:
    check(False, "the test ran to the end:\n" + traceback.format_exc())

if failures:
    print("\n%d FAILED:" % len(failures))
    for f in failures:
        print("  " + f.splitlines()[0][:300])
    print("RESULT: FAILED")
    sys.exit(1)
print("\nRESULT: ALL PASSED")
