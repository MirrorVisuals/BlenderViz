# SPDX-FileCopyrightText: 2026 BlenderViz
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""
Stress test for the Scatter tool, run in a real window (not in the test suite):

  blender --enable-event-simulate scene.blend --python scatter_stress.py -- --seed 1 --steps 400

It builds a scene that uses every scatter feature, then performs random actions one after the
other while the viewport redraws: settings changes, paint and place with simulated mouse input,
undo and redo, deleting objects the scatter depends on, editing the terrain, save and reopen, copy
and paste, frame changes, rendered view, renders. Each action is written to the log before it runs,
so a crash names the action that caused it; Python errors are counted, not fatal.
"""

import faulthandler
import math
import os
import random
import sys
import time
import traceback

import bpy
from bpy_extras import view3d_utils
from mathutils import Euler, Quaternion, Vector

argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
SEED = int(argv[argv.index("--seed") + 1]) if "--seed" in argv else 1
STEPS = int(argv[argv.index("--steps") + 1]) if "--steps" in argv else 300
OUT = argv[argv.index("--out") + 1] if "--out" in argv else os.path.dirname(os.path.abspath(__file__))
PLANTS = "--plants" in argv
LOG = os.path.join(OUT, "scatter_stress_%d.log" % SEED)
_log_file = open(LOG, "w", buffering=1)
faulthandler.enable(file=_log_file)
rng = random.Random(SEED)
errors = []
counts = {}
T0 = time.time()


def log(*a):
    _log_file.write("%7.2f  " % (time.time() - T0) + " ".join(str(x) for x in a) + "\n")
    _log_file.flush()


# ---------------------------------------------------------------------------
# The scene
# ---------------------------------------------------------------------------

def win_area():
    win = bpy.context.window_manager.windows[0]
    area = next(a for a in win.screen.areas if a.type == 'VIEW_3D')
    region = next(r for r in area.regions if r.type == 'WINDOW')
    return win, area, region


def override():
    win, area, region = win_area()
    return bpy.context.temp_override(window=win, area=area, region=region)


def link(ob):
    bpy.context.scene.collection.objects.link(ob)
    return ob


def make_mesh(name, verts, faces):
    me = bpy.data.meshes.new(name)
    me.from_pydata(verts, [], faces)
    me.update()
    return link(bpy.data.objects.new(name, me))


def make_terrain():
    n, size = 40, 40.0
    verts = [((i / n - 0.5) * size, (j / n - 0.5) * size,
              1.2 * math.sin(i * 0.35) * math.cos(j * 0.27)) for j in range(n + 1) for i in range(n + 1)]
    faces = [(j * (n + 1) + i, j * (n + 1) + i + 1, (j + 1) * (n + 1) + i + 1, (j + 1) * (n + 1) + i)
             for j in range(n) for i in range(n)]
    ob = make_mesh("Terrain", verts, faces)
    ob.data.uv_layers.new(name="UVMap")
    return ob


def make_cone(name, h, r, z=-50.0):
    verts = [(r * math.cos(a * math.tau / 8), r * math.sin(a * math.tau / 8), 0) for a in range(8)]
    verts.append((0, 0, h))
    faces = [(a, (a + 1) % 8, 8) for a in range(8)] + [tuple(reversed(range(8)))]
    ob = make_mesh(name, verts, faces)
    ob.location.z = z
    return ob


def make_curve(name, points, cyclic):
    cu = bpy.data.curves.new(name, 'CURVE')
    cu.dimensions = '3D'
    sp = cu.splines.new('POLY')
    sp.points.add(len(points) - 1)
    for p, co in zip(sp.points, points):
        p.co = (co[0], co[1], co[2], 1.0)
    sp.use_cyclic_u = cyclic
    return link(bpy.data.objects.new(name, cu))


def build_scene():
    for o in list(bpy.data.objects):
        bpy.data.objects.remove(o)
    scene = bpy.context.scene
    make_terrain()
    make_cone("Tree", 3.0, 0.8)
    make_cone("Grass", 0.4, 0.1)
    rock = make_cone("Rock", 0.5, 0.5)
    rock.scale = (1, 1, 0.5)
    bush = bpy.data.collections.get("Bush") or bpy.data.collections.new("Bush")
    if bush.name not in scene.collection.children:
        scene.collection.children.link(bush)
    for k in range(2):
        b = make_cone("Bush%d" % k, 1.0, 0.6, z=0.0)
        b.location.x = k * 0.7
        scene.collection.objects.unlink(b)
        bush.objects.link(b)
    bush.hide_render = bush.hide_viewport = False
    lod = make_cone("TreeLOD", 3.0, 0.8)
    lod.location.z = -60
    # an animated item: shape key
    anim = make_cone("Swayer", 2.0, 0.3)
    anim.shape_key_add(name="Basis")
    k = anim.shape_key_add(name="Sway")
    k.data[8].co.x += 1.0
    k.value = 0.0
    k.keyframe_insert("value", frame=1)
    k.value = 1.0
    k.keyframe_insert("value", frame=24)
    make_curve("Garden", [(math.cos(a) * 12, math.sin(a) * 12, 3) for a in
                          [i * math.tau / 24 for i in range(24)]], True)
    make_curve("Pond", [(math.cos(a) * 3 + 2, math.sin(a) * 3, 3) for a in
                        [i * math.tau / 12 for i in range(12)]], True)
    make_curve("Path", [(-18, -5, 2), (-5, 0, 2), (5, 2, 2), (18, -3, 2)], False)
    house = make_mesh("House", [(-1, -1, 0), (1, -1, 0), (1, 1, 0), (-1, 1, 0),
                                (-1, -1, 2), (1, -1, 2), (1, 1, 2), (-1, 1, 2)],
                      [(0, 1, 2, 3), (4, 7, 6, 5), (0, 4, 5, 1), (1, 5, 6, 2), (2, 6, 7, 3), (3, 7, 4, 0)])
    house.location = (-6, 6, 0)
    marks = bpy.data.collections.get("Markers") or bpy.data.collections.new("Markers")
    if marks.name not in scene.collection.children:
        scene.collection.children.link(marks)
    for i in range(6):
        e = bpy.data.objects.new("Mark%d" % i, None)
        e.location = (rng.uniform(-15, 15), rng.uniform(-15, 15), 1)
        e.rotation_euler.z = rng.uniform(0, 6)
        marks.objects.link(e)
    cam = link(bpy.data.objects.new("Cam", bpy.data.cameras.new("Cam")))
    cam.location = (0, -35, 15)
    cam.rotation_euler = (math.radians(68), 0, 0)
    scene.camera = cam
    sun = link(bpy.data.objects.new("Sun", bpy.data.lights.new("Sun", 'SUN')))
    sun.rotation_euler = (0.6, 0.2, 0.3)
    scene.render.engine = 'CYCLES'
    scene.cycles.samples = 2
    scene.cycles.preview_samples = 2
    scene.cycles.device = 'CPU'
    scene.render.resolution_x, scene.render.resolution_y = 96, 64
    scene.frame_start, scene.frame_end = 1, 48
    if PLANTS:
        # Real plants instead of the cones: the stand-in names stay, so every action uses them.
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import scatter_plants
        plants = scatter_plants.load_plants(per_kind=2, log=log)
        for name, kind in (("Tree", "tree"), ("Grass", "grass"), ("Rock", "rock"), ("Swayer", "flower")):
            if plants.get(kind):
                old = ob(name)
                real = plants[kind][0]
                if old is not None:
                    if name == "Swayer" and old.data.shape_keys:
                        continue   # keep the animated stand-in
                    bpy.data.objects.remove(old)
                real.name = name
        bush = bpy.data.collections.get("Bush")
        for extra in plants.get("bush", []) + plants.get("flower", [])[1:]:
            bush.objects.link(extra)
            extra.location.x = len(bush.objects) * 0.8
    new_scatter()


def ob(name):
    return bpy.data.objects.get(name)


def new_scatter():
    """A scatter from the selection, as a user makes one."""
    terrain = ob("Terrain") or make_terrain()
    tree = ob("Tree") or make_cone("Tree", 3.0, 0.8)
    layer = bpy.context.view_layer.objects
    if tree.name in layer and terrain.name in layer:
        with override():
            bpy.ops.object.select_all(action='DESELECT')
            tree.select_set(True)
            terrain.select_set(True)
            bpy.context.view_layer.objects.active = terrain
            bpy.ops.object.scatter_new()
        sc = bpy.context.view_layer.objects.active
    else:
        # Library plants are not in the view layer, so they cannot be selected.
        sc = link(bpy.data.objects.new("Scatter", bpy.data.meshes.new("Scatter")))
        m = sc.modifiers.new("Scatter", 'SCATTER')
        m.surface_add(object=terrain)
        m.item_add(object=tree)
        bpy.context.view_layer.objects.active = sc
    sc.modifiers[0].density = 0.5
    return sc


def scatters():
    return [o for o in bpy.data.objects if any(m.type == 'SCATTER' for m in o.modifiers)]


MAX_SCATTERS = 120


def too_many():
    """The scene stops growing here: past this, the viewport's GPU buffers run out (as in any
    Blender with millions of instances), which is not what this test is about."""
    if len(scatters()) > MAX_SCATTERS:
        log("    (scene full: %d scatters)" % len(scatters()))
        return True
    return False


def current():
    """(scatter object, modifier) to act on; makes one when none is left."""
    lst = scatters()
    if not lst:
        log("    (no scatter left: making one)")
        new_scatter()
        lst = scatters()
    sc = rng.choice(lst)
    mod = next(m for m in sc.modifiers if m.type == 'SCATTER')
    if sc.name in bpy.context.view_layer.objects:
        bpy.context.view_layer.objects.active = sc
        bpy.context.scene.scatter_target = sc
    return sc, mod


def some_object(types=None):
    cands = [o for o in bpy.data.objects if types is None or o.type in types]
    return rng.choice(cands) if cands else None


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------

def a_settings():
    sc, mod = current()
    choices = [
        ("density", lambda: rng.choice([0.01, 0.2, 1.0, 3.0, 8.0])),
        ("randomness", lambda: rng.random()),
        ("seed", lambda: rng.randint(0, 99999)),
        ("max_items", lambda: rng.choice([0, 1, 100, 200000])),
        ("boundary", lambda: rng.choice(['POINT', 'SIZE'])),
        ("display_mode", lambda: rng.choice(['FULL', 'PROXY', 'BOUNDS', 'POINTS'])),
        ("display_percent", lambda: rng.choice([0.0, 5.0, 50.0, 100.0])),
        ("display_max", lambda: rng.choice([0, 10, 500000])),
        ("diversity", lambda: rng.choice(['RANDOM', 'CLUSTERS'])),
        ("cluster_size", lambda: rng.choice([0.0, 0.5, 5.0, 50.0])),
        ("cluster_roughness", lambda: rng.random()),
        ("cluster_blur", lambda: rng.random()),
        ("distribution_mode", lambda: rng.choice(['AREA', 'AREA', 'PATH', 'REFERENCE'])),
        ("surface_mode", lambda: rng.choice(['XY', 'XY', 'UV'])),
        ("path_spacing", lambda: rng.choice([0.05, 0.5, 3.0, 100.0])),
        ("path_rows", lambda: rng.choice([1, 3, 20])),
        ("path_row_spacing", lambda: rng.choice([0.0, 1.0, 4.0])),
        ("path_spacing_random", lambda: rng.random()),
        ("direction", lambda: rng.uniform(-1, 1)),
        ("global_scale", lambda: rng.choice([0.0, 0.1, 1.0, 5.0])),
        ("collision_scale", lambda: rng.choice([0.0, 1.0, 3.0])),
        ("falloff_include", lambda: rng.choice([0.0, 2.0, 10.0])),
        ("falloff_exclude", lambda: rng.choice([0.0, 2.0, 10.0])),
        ("shadow_distance", lambda: rng.choice([0.0, 10.0, 50.0])),
        ("camera_far", lambda: rng.choice([0.0, 20.0, 500.0])),
        ("distance_min", lambda: rng.choice([0.0, 20.0, 80.0])),
        ("distance_max", lambda: rng.choice([0.0, 20.0, 200.0])),
        ("lod_distance", lambda: rng.choice([0.0, 30.0])),
        ("map_size", lambda: (rng.choice([0.01, 1.0, 20.0]), rng.choice([0.01, 1.0, 20.0]))),
        ("map_rotation", lambda: rng.uniform(-7, 7)),
        ("map_threshold", lambda: rng.random()),
        ("tint_strength", lambda: rng.random()),
        ("scale_min", lambda: tuple(rng.choice([-1.0, 0.0, 0.5, 1.0]) for _ in range(3))),
        ("scale_max", lambda: tuple(rng.choice([0.0, 1.0, 2.0]) for _ in range(3))),
        ("rotate_max", lambda: tuple(rng.uniform(-7, 7) for _ in range(3))),
        ("translate_max", lambda: tuple(rng.uniform(-3, 3) for _ in range(3))),
        ("path_side", lambda: rng.choice([-1.0, -0.5, 0.0, 1.0])),
        ("look_at", lambda: rng.choice(['NONE', 'CAMERA', 'OBJECT'])),
        ("area_layout", lambda: rng.choice(['RANDOM', 'GRID'])),
        ("grid_spacing", lambda: (rng.choice([0.05, 0.5, 2.0, 7.0]), rng.choice([0.05, 1.0, 3.0]))),
        ("grid_angle", lambda: rng.uniform(-7.0, 7.0)),
        ("grid_row_offset", lambda: rng.choice([0.0, 0.33, 0.5, 1.0])),
        ("grid_jitter", lambda: rng.random()),
        ("grid_offset", lambda: (rng.uniform(-50, 50), rng.uniform(-50, 50))),
        ("look_at_object", lambda: rng.choice([None, ob("House"), ob("Cam"), some_object()])),
    ]
    flags = ["use_collisions", "use_limit_altitude", "use_limit_slope", "use_lock_scale",
             "use_map_density", "use_map_invert", "use_surfaces_as_area", "use_falloff_density",
             "use_falloff_scale", "use_camera_clip", "use_camera_viewport", "use_camera_far",
             "use_distance_density", "use_distance_scale", "use_lod", "use_path_vertices",
             "use_path_align", "use_reference_rotation", "use_reference_scale", "use_on_surfaces",
             "use_shadow_distance"]
    for _ in range(rng.randint(1, 4)):
        if rng.random() < 0.4:
            f = rng.choice(flags)
            if hasattr(mod, f):
                setattr(mod, f, not getattr(mod, f))
                log("    %s.%s = %s" % (sc.name, f, getattr(mod, f)))
        else:
            name, val = rng.choice(choices)
            if hasattr(mod, name):
                v = val()
                setattr(mod, name, v)
                log("    %s.%s = %s" % (sc.name, name, v))
    if mod.distribution_mode == 'REFERENCE' and rng.random() < 0.5:
        mod.reference_collection = bpy.data.collections.get(rng.choice(["Markers", "Bush"]))
    if rng.random() < 0.2:
        mod.camera = rng.choice([None, ob("Cam"), some_object()])
    if mod.density * 1600 > 20000 and mod.distribution_mode == 'AREA':
        mod.density = 3.0   # keep each evaluation quick


def a_items():
    sc, mod = current()
    r = rng.random()
    items = mod.scatter_items
    if r < 0.35 or not len(items):
        name = rng.choice(["Tree", "Grass", "Rock", "Swayer", "House", "Cam", "Sun", "Path"])
        if rng.random() < 0.2 and bpy.data.collections.get("Bush"):
            i = mod.item_add(collection=bpy.data.collections["Bush"])
            log("    add item Bush (collection)")
        elif ob(name):
            i = mod.item_add(object=ob(name))
            log("    add item", name)
        else:
            mod.item_add()
            log("    add empty item")
    elif r < 0.55:
        i = rng.randrange(len(items))
        log("    remove item", i)
        mod.item_remove(index=i)
    elif r < 0.65:
        mod.item_move(index=rng.randrange(len(items)), direction=rng.choice([-1, 1]))
        log("    move item")
    else:
        it = items[rng.randrange(len(items))]
        attr, v = rng.choice([("probability", rng.choice([0.0, 1.0, 100.0])),
                              ("scale", rng.choice([0.0, 0.5, 3.0])),
                              ("z_offset", rng.uniform(-2, 2)),
                              ("collision_radius", rng.choice([0.0, 0.5, 4.0])),
                              ("use_disabled", rng.random() < 0.3),
                              ("cast_shadows", rng.random() < 0.6),
                              ("lod_object", rng.choice([None, ob("TreeLOD"), some_object(), sc])),
                              ("object", rng.choice([None, ob("Rock"), some_object()]))])
        try:
            setattr(it, attr, v)
            log("    item %s.%s = %s" % (it.name, attr, v))
        except Exception as e:
            log("    (refused: %s)" % str(e).splitlines()[0][:80])


def a_areas():
    sc, mod = current()
    r = rng.random()
    areas = mod.scatter_areas
    if r < 0.35:
        name = rng.choice(["Garden", "Pond", "Path", "House", "Terrain", "Rock"])
        if ob(name):
            mod.area_add(object=ob(name), mode=rng.choice(['INCLUDE', 'EXCLUDE']))
            log("    add area", name)
    elif r < 0.5 and len(areas):
        i = rng.randrange(len(areas))
        log("    remove area", i)
        mod.area_remove(index=i)
    elif r < 0.75:
        i = next((k for k, a in enumerate(areas) if a.object is None), None)
        if i is None:
            i = mod.area_add(mode='INCLUDE')
        for _ in range(rng.randint(1, 30)):
            areas[i].dab_add(x=rng.uniform(-20, 20), y=rng.uniform(-20, 20),
                             radius=rng.choice([0.0, 0.3, 2.0, 8.0]), erase=rng.random() < 0.2,
                             mode=rng.choice(['AREA', 'INCLUDE', 'EXCLUDE']))
        log("    dabs on area", i, "->", areas[i].dabs_num)
    elif len(areas):
        a = areas[rng.randrange(len(areas))]
        attr, v = rng.choice([("side", rng.choice([-1.0, 0.3, 1.0])),
                              ("use_override", rng.random() < 0.6),
                              ("density", rng.random()), ("scale", rng.choice([0.0, 0.5, 2.0])),
                              ("use_items", None),
                              ("enabled", rng.random() < 0.7), ("thickness", rng.choice([0.0, 1.0, 6.0])),
                              ("margin", rng.choice([0.0, 1.0])), ("use_force_open", rng.random() < 0.5),
                              ("mode", rng.choice(['INCLUDE', 'EXCLUDE']))])
        if attr == "use_items":
            k = rng.randrange(31)
            a.use_items[k] = not a.use_items[k]
            log("    area %s.use_items[%d] toggled" % (a.name, k))
        else:
            setattr(a, attr, v)
            log("    area %s.%s = %s" % (a.name, attr, v))


def a_surfaces():
    sc, mod = current()
    if rng.random() < 0.5 or not len(mod.scatter_surfaces):
        o = rng.choice([ob("Terrain"), ob("House"), ob("Rock"), some_object()])
        if o is not None:
            mod.surface_add(object=o)
            log("    add surface", o.name)
    else:
        i = rng.randrange(len(mod.scatter_surfaces))
        mod.surface_remove(index=i)
        log("    remove surface", i)


def a_rules():
    sc, mod = current()
    rules = mod.scatter_rules
    r = rng.random()
    if r < 0.4 or not len(rules):
        i = mod.rule_add(input=rng.choice(['OBJECT', 'EDGE', 'CAMERA', 'ALTITUDE', 'SLOPE', 'NOISE']),
                         target=rng.choice(['DENSITY', 'SCALE']))
        if rules[i].input == 'OBJECT':
            rules[i].object = rng.choice([ob("House"), ob("Path"), ob("Pond"), ob("Terrain"),
                                          ob("Cam"), some_object(), None])
        log("    add effect", rules[i].name)
    elif r < 0.55:
        i = rng.randrange(len(rules))
        log("    remove effect", i)
        mod.rule_remove(index=i)
    elif r < 0.65:
        mod.rule_move(index=rng.randrange(len(rules)), direction=rng.choice([-1, 1]))
        log("    move effect")
    else:
        rule = rules[rng.randrange(len(rules))]
        attr, v = rng.choice([("input_from", rng.choice([0.0, 5.0, -10.0])),
                              ("input_to", rng.choice([0.0, 5.0, 1e6])),
                              ("value_from", rng.choice([0.0, 1.0, 3.0, -1.0])),
                              ("value_to", rng.choice([0.0, 1.0, 3.0])),
                              ("noise_size", rng.choice([0.001, 1.0, 100.0])),
                              ("enabled", rng.random() < 0.8),
                              ("input", rng.choice(['OBJECT', 'EDGE', 'CAMERA', 'ALTITUDE', 'SLOPE', 'NOISE'])),
                              ("object", rng.choice([None, some_object()]))])
        try:
            setattr(rule, attr, v)
            log("    effect %s.%s = %s" % (rule.name, attr, v))
        except Exception as e:
            log("    (refused: %s)" % str(e).splitlines()[0][:80])


def a_avoid():
    """Keep clear of other scatters, mutual ones too (a dependency cycle)."""
    sc, mod = current()
    others = [o for o in scatters() if o != sc]
    if rng.random() < 0.6 and others:
        o = rng.choice(others)
        i = mod.avoid_add(object=o)
        mod.scatter_avoids[i].margin = rng.choice([0.0, 0.5, 3.0])
        log("    %s avoids %s" % (sc.name, o.name))
        if rng.random() < 0.3:
            omod = next(m for m in o.modifiers if m.type == 'SCATTER')
            omod.avoid_add(object=sc)
            log("    and %s avoids %s (a cycle)" % (o.name, sc.name))
    elif len(mod.scatter_avoids):
        i = rng.randrange(len(mod.scatter_avoids))
        if rng.random() < 0.5:
            mod.avoid_remove(index=i)
            log("    remove avoid", i)
        else:
            mod.scatter_avoids[i].enabled = not mod.scatter_avoids[i].enabled
            log("    toggle avoid", i)


_LIBRARY_DIR = []


def _library():
    """The setups library, with the user's setups in a folder of this run."""
    import tempfile
    import viz_scatter_library as L
    if not _LIBRARY_DIR:
        _LIBRARY_DIR.append(tempfile.mkdtemp(prefix="scatter_stress_setups_"))
        L.user_setups_dir = lambda: _LIBRARY_DIR[0]
        L._reload_previews()
    return L


def a_library():
    """Setups: make one on the terrain (downloading in the background when its models are not
    there yet), save scatters as a setup, apply a setup's settings, add a library model."""
    L = _library()
    win, area, region = win_area()
    wm = bpy.context.window_manager
    setups = L.setups()
    r = rng.random()
    if r < 0.4 and setups and not too_many():
        s = rng.choice(setups)
        terrain = ob("Terrain") or make_terrain()
        for o in bpy.context.selected_objects:
            o.select_set(False)
        terrain.select_set(True)
        curves = [o for o in bpy.data.objects if o.type == 'CURVE']
        if curves and rng.random() < 0.5:
            rng.choice(curves).select_set(True)
        bpy.context.view_layer.objects.active = terrain
        with override():
            res = bpy.ops.scatter.setup_apply('EXEC_DEFAULT', setup=s["key"])
        log("    setup %s: %s (missing %s)" % (s["name"], res, L.missing_models(s)))
    elif r < 0.6:
        sc, mod = current()
        for o in bpy.context.selected_objects:
            o.select_set(False)
        sc.select_set(True)
        bpy.context.view_layer.objects.active = sc
        with override():
            res = bpy.ops.scatter.setup_save('EXEC_DEFAULT', name="Stress %d" % rng.randrange(5),
                                             use_thumbnail=rng.random() < 0.5)
        log("    save setup from %s: %s" % (sc.name, res))
    elif r < 0.8 and setups:
        sc, mod = current()
        bpy.context.view_layer.objects.active = sc
        s = rng.choice(L.setups())
        wm.scatter_setup = s["key"]
        layer = str(rng.randrange(len(s["layers"])))
        with override():
            res = bpy.ops.scatter.setup_apply_settings('EXEC_DEFAULT', layer=layer)
        log("    settings of %s layer %s onto %s: %s" % (s["name"], layer, sc.name, res))
    else:
        sc, mod = current()
        bpy.context.view_layer.objects.active = sc
        small = [m for m in L.MODELS if m not in {"fir_tree_01", "pine_tree_01", "jacaranda_tree",
                                                 "pine_sapling_medium", "island_tree_01",
                                                 "island_tree_02", "island_tree_03"}]
        m = rng.choice(small)
        with override():
            res = bpy.ops.scatter.library_add_model('EXEC_DEFAULT', model=m)
        log("    add model %s to %s: %s" % (m, sc.name, res))


def a_ivy():
    """Ivy: strokes over whatever is under them, settings, moving, removing strokes."""
    import viz_ivy as V
    ivies = [o for o in bpy.data.objects if o.ivy.is_ivy]
    r = rng.random()
    if r < 0.4 or not ivies:
        ob_ivy = rng.choice(ivies) if ivies and rng.random() < 0.5 else V.new_ivy(bpy.context)
        dg = bpy.context.evaluated_depsgraph_get()
        x0, y0 = rng.uniform(-20, 20), rng.uniform(-20, 20)
        ang = rng.uniform(0, math.tau)
        pts = []
        for k in range(rng.randrange(2, 40)):
            x = x0 + math.cos(ang) * k * 0.15
            y = y0 + math.sin(ang) * k * 0.15
            hit, loc, normal, _i, _o, _m = bpy.context.scene.ray_cast(dg, (x, y, 60), (0, 0, -1))
            if hit:
                pts.append((loc, normal))
        if len(pts) >= 2:
            V.add_stroke(ob_ivy, pts)
        n = V.grow(ob_ivy, dg)
        log("    ivy %s: %d strokes, %d stems, %d faces" % (ob_ivy.name, len(ob_ivy.get("ivy_strokes", [])),
                                                         n, len(ob_ivy.data.polygons)))
    elif r < 0.75:
        ob_ivy = rng.choice(ivies)
        key, value = rng.choice([
            ("length", rng.choice([0.0, 0.3, 1.2, 4.0])), ("branches", rng.choice([0.0, 4.0, 15.0])),
            ("sub_branches", rng.random()), ("climb", rng.random()), ("cling", rng.random()),
            ("wander", rng.random()), ("hang", rng.random()), ("leaves", rng.random() < 0.8),
            ("leaf_size", rng.choice([0.01, 0.06, 0.2])), ("leaf_density", rng.choice([0.0, 30.0, 100.0])),
            ("seed", rng.randrange(100)), ("step", rng.choice([0.01, 0.025, 0.08])),
            ("stem_radius", rng.choice([0.001, 0.008, 0.04])),
            ("gravity", rng.random()), ("stem_color", (rng.random(), rng.random(), rng.random())),
            ("leaf_shape", rng.choice(['IVY', 'HEART', 'ROUND', 'LONG', 'CUSTOM'])),
            ("leaf_object", some_object({'MESH'})), ("fruit_object", some_object({'MESH'})),
            ("leaf_color_a", (rng.random(), rng.random(), rng.random())),
            ("fruit", rng.choice(['NONE', 'FLOWERS', 'GRAPES', 'BERRIES', 'CUSTOM'])),
            ("fruit_hang", rng.random() < 0.5), ("fruit_density", rng.choice([0.0, 2.0, 10.0])),
            ("fruit_size", rng.choice([0.02, 0.12, 0.4]))])
        if key in {"leaf_object", "fruit_object"} and value is not None and \
                (value.ivy.is_ivy or len(value.data.polygons) > 5000):
            return  # Only small meshes as leaves and fruit, and never an ivy.
        setattr(ob_ivy.ivy, key, value)
        log("    ivy %s.%s = %s: %d faces" % (ob_ivy.name, key, value, len(ob_ivy.data.polygons)))
    elif r < 0.9:
        ob_ivy = rng.choice(ivies)
        ob_ivy.location = (rng.uniform(-3, 3), rng.uniform(-3, 3), rng.uniform(-1, 1))
        bpy.context.view_layer.update()
        V.grow(ob_ivy)
        log("    moved ivy %s" % ob_ivy.name)
    else:
        ob_ivy = rng.choice(ivies)
        bpy.context.view_layer.objects.active = ob_ivy
        with override():
            res = bpy.ops.object.ivy_remove_stroke()
        log("    remove stroke of %s: %s" % (ob_ivy.name, res))


def a_pattern():
    sc, mod = current()
    import viz_scatter as vs
    key = rng.choice(['NONE'] + list(vs.PATTERNS))
    with override():
        bpy.ops.scatter.map_pattern(pattern=key)
    log("    pattern", key)
    if rng.random() < 0.3 and mod.distribution_map is not None:
        with override():
            bpy.ops.object.select_all(action='DESELECT')
            if ob("Rock"):
                ob("Rock").select_set(True)
            sc.select_set(True)
            bpy.context.view_layer.objects.active = sc
            r = bpy.ops.scatter.fill_opposite()
        log("    fill opposite", r)


def a_delete_object():
    o = rng.choice([ob(n) for n in ("Tree", "Rock", "Path", "Pond", "House", "Cam", "TreeLOD",
                                    "Garden", "Swayer", "Grass")] + [some_object()])
    if o is None:
        return
    log("    delete", o.name, o.type)
    bpy.data.objects.remove(o)
    # bring the base objects back now and then
    if rng.random() < 0.5:
        for name, make in (("Tree", lambda: make_cone("Tree", 3.0, 0.8)),
                           ("Rock", lambda: make_cone("Rock", 0.5, 0.5)),
                           ("Grass", lambda: make_cone("Grass", 0.4, 0.1))):
            if ob(name) is None:
                make()


def a_transform():
    o = rng.choice(scatters() + [ob("Terrain"), ob("House"), ob("Path"), ob("Cam"), some_object()])
    if o is None:
        return
    k = rng.random()
    if k < 0.4:
        o.location = (rng.uniform(-5, 5), rng.uniform(-5, 5), rng.uniform(-2, 2))
    elif k < 0.7:
        o.rotation_euler = (rng.uniform(-0.5, 0.5), rng.uniform(-0.5, 0.5), rng.uniform(-3, 3))
    else:
        o.scale = tuple(rng.choice([-1.0, 0.0, 0.5, 1.0, 2.0]) for _ in range(3))
    log("    transform", o.name, tuple(round(c, 2) for c in o.location), tuple(o.scale))


def a_edit_terrain():
    t = ob("Terrain")
    if t is None or t.name not in bpy.context.view_layer.objects:
        return
    with override():
        bpy.ops.object.select_all(action='DESELECT')
        t.select_set(True)
        bpy.context.view_layer.objects.active = t
        bpy.ops.object.mode_set(mode='EDIT')
        k = rng.random()
        bpy.ops.mesh.select_all(action='DESELECT')
        bpy.ops.mesh.select_random(ratio=rng.choice([0.05, 0.3]), seed=rng.randint(0, 999))
        if k < 0.3:
            bpy.ops.mesh.delete(type='FACE')
            what = "delete faces"
        elif k < 0.6:
            bpy.ops.transform.translate(value=(0, 0, rng.uniform(-2, 2)))
            what = "move up/down"
        else:
            bpy.ops.mesh.subdivide()
            what = "subdivide"
        bpy.ops.object.mode_set(mode='OBJECT')
    log("    terrain:", what, len(t.data.polygons), "faces")


def a_undo():
    n = rng.randint(1, 4)
    with override():
        for _ in range(n):
            if rng.random() < 0.75:
                bpy.ops.ed.undo()
            else:
                bpy.ops.ed.redo()
    log("    undo/redo x%d" % n)


def a_frame():
    f = rng.randint(1, 48)
    bpy.context.scene.frame_set(f)
    log("    frame", f)


def a_shading():
    _w, area, _r = win_area()
    sp = area.spaces.active
    sp.shading.type = rng.choice(['SOLID', 'SOLID', 'RENDERED', 'MATERIAL', 'WIREFRAME'])
    log("    shading", sp.shading.type)


def a_render():
    scene = bpy.context.scene
    scene.render.filepath = os.path.join(OUT, "scatter_stress_render.png")
    with override():
        bpy.ops.render.render(write_still=True)
    log("    rendered")


def a_save_reload():
    path = os.path.join(OUT, "scatter_stress_%d.blend" % SEED)
    with override():
        bpy.ops.wm.save_as_mainfile(filepath=path)
    with override():
        bpy.ops.wm.open_mainfile(filepath=path)
    log("    saved and reopened")


def a_copy_paste():
    if too_many():
        return
    with override():
        # A few scatters and some other objects: pasting brings the scatters' items along, so
        # copying every scatter each time doubles the scene.
        chosen = {s.name for s in rng.sample(scatters(), min(4, len(scatters())))}
        for o in bpy.context.view_layer.objects:
            o.select_set(o.name in chosen or (rng.random() < 0.2 and len(bpy.data.objects) < 3000))
        bpy.ops.view3d.copybuffer()
        bpy.ops.view3d.pastebuffer()
    log("    copy & paste, now %d objects" % len(bpy.data.objects))


def a_duplicate():
    if too_many():
        return
    sc, _mod = current()
    if sc.name not in bpy.context.view_layer.objects:
        return
    with override():
        bpy.ops.object.select_all(action='DESELECT')
        sc.select_set(True)
        bpy.context.view_layer.objects.active = sc
        bpy.ops.object.duplicate(linked=rng.random() < 0.3)
    log("    duplicated", sc.name)


def a_edit_items():
    sc, mod = current()
    with override():
        if mod.is_editing:
            r = bpy.ops.scatter.finish_items() if rng.random() < 0.7 else {'skip'}
            log("    finish editing", r)
        elif rng.random() < 0.3 and mod.use_custom:
            r = bpy.ops.scatter.back_to_generated()
            log("    back to generated", r)
        elif len(mod.scatter_items) and sum(1 for _ in range(1)) and mod.density * 1600 < 3000:
            r = bpy.ops.scatter.edit_items()
            log("    edit items", r)
            coll = bpy.data.collections.get(sc.name + " Items (editing)")
            if coll and len(coll.objects):
                for o in list(coll.objects)[:5]:
                    if rng.random() < 0.3:
                        bpy.data.objects.remove(o)
                    else:
                        o.location.x += rng.uniform(-1, 1)


def a_anim_variants():
    sc, mod = current()
    items = mod.scatter_items
    idx = next((i for i, it in enumerate(items) if it.object and it.object.name == "Swayer"), None)
    if idx is None:
        if ob("Swayer"):
            mod.item_add(object=ob("Swayer"))
        return
    mod.active_item_index = idx
    with override():
        if rng.random() < 0.6:
            r = bpy.ops.scatter.anim_variants(count=rng.randint(2, 5), spread=rng.randint(1, 30),
                                              loop=rng.random() < 0.5)
        else:
            r = bpy.ops.scatter.anim_variants_remove()
    log("    animation variants", r)


def a_make_real():
    sc, mod = current()
    with override():
        bpy.ops.object.select_all(action='DESELECT')
        sc.select_set(True)
        bpy.context.view_layer.objects.active = sc
        if mod.density * 1600 > 2000 and mod.distribution_mode == 'AREA':
            mod.density = 0.3
        r = bpy.ops.scatter.make_real()
    log("    make real", r)


def a_tint():
    sc, mod = current()
    with override():
        r = bpy.ops.scatter.tint_materials()
    log("    tint materials", r)


def a_remove_modifier():
    sc, mod = current()
    if rng.random() < 0.5:
        sc.modifiers.remove(mod)
        log("    removed the modifier of", sc.name)
    else:
        log("    delete scatter", sc.name)
        bpy.data.objects.remove(sc)


def px(region, rv3d, x, y):
    p = view3d_utils.location_3d_to_region_2d(region, rv3d, Vector((x, y, 0)))
    if p is None:
        return None
    return int(region.x + p.x), int(region.y + p.y)


def a_paint():
    """The brush with simulated mouse input: strokes, erase, F-resize, sidebar clicks, undo."""
    sc, mod = current()
    win, area, region = win_area()
    rv3d = area.spaces.active.region_3d
    with override():
        bpy.context.view_layer.objects.active = sc
        r = bpy.ops.scatter.paint('INVOKE_DEFAULT', new_area=rng.choice(['INCLUDE', 'EXCLUDE']))
    log("    paint", r)
    yield 0.1
    for _ in range(rng.randint(1, 4)):
        k = rng.random()
        x0, y0 = rng.uniform(-15, 15), rng.uniform(-15, 15)
        p = px(region, rv3d, x0, y0)
        if p is None:
            continue
        if k < 0.5:
            ctrl = rng.random() < 0.3
            win.event_simulate(type='MOUSEMOVE', value='NOTHING', x=p[0], y=p[1], ctrl=ctrl)
            yield 0.02
            win.event_simulate(type='LEFTMOUSE', value='PRESS', x=p[0], y=p[1], ctrl=ctrl)
            for s in range(rng.randint(2, 15)):
                q = px(region, rv3d, x0 + s * 0.6, y0 + math.sin(s) * 0.5)
                if q:
                    win.event_simulate(type='MOUSEMOVE', value='NOTHING', x=q[0], y=q[1], ctrl=ctrl)
                yield 0.01
            win.event_simulate(type='LEFTMOUSE', value='RELEASE', x=p[0], y=p[1], ctrl=ctrl)
            log("      stroke", "erase" if ctrl else "")
        elif k < 0.65:
            win.event_simulate(type='F', value='PRESS', x=p[0], y=p[1])
            win.event_simulate(type='F', value='RELEASE', x=p[0], y=p[1])
            yield 0.02
            win.event_simulate(type='MOUSEMOVE', value='NOTHING', x=p[0] + 40, y=p[1])
            yield 0.02
            win.event_simulate(type=rng.choice(['LEFTMOUSE', 'RIGHTMOUSE']), value='PRESS', x=p[0] + 40, y=p[1])
            log("      F resize")
        elif k < 0.75:
            win.event_simulate(type='WHEELUPMOUSE', value='PRESS', x=p[0], y=p[1], ctrl=True)
            log("      ctrl+wheel")
        elif k < 0.85:
            ui = next(r for r in area.regions if r.type == 'UI')
            win.event_simulate(type='MOUSEMOVE', value='NOTHING', x=ui.x + 20, y=ui.y + 8)
            win.event_simulate(type='LEFTMOUSE', value='PRESS', x=ui.x + 20, y=ui.y + 8)
            win.event_simulate(type='LEFTMOUSE', value='RELEASE', x=ui.x + 20, y=ui.y + 8)
            log("      sidebar click")
        else:
            with override():
                bpy.ops.ed.undo()
            log("      undo while painting")
        yield 0.05
    # switch brush or stop
    with override():
        if rng.random() < 0.3 and current_paint_running():
            bpy.ops.scatter.paint('INVOKE_DEFAULT', new_area=rng.choice(['INCLUDE', 'EXCLUDE']))
            log("      switch brush")
    win.event_simulate(type='RET', value='PRESS', x=10, y=10)
    yield 0.05


def current_paint_running():
    import viz_scatter as vs
    return 'paint' in vs._RUNNING


def a_place():
    sc, mod = current()
    win, area, region = win_area()
    rv3d = area.spaces.active.region_3d
    with override():
        if not mod.is_editing:
            if len(mod.scatter_items) == 0 or mod.density * 1600 > 3000:
                return
            bpy.ops.scatter.edit_items()
        r = bpy.ops.scatter.place_items('INVOKE_DEFAULT')
    log("    place items", r)
    yield 0.1
    for _ in range(rng.randint(1, 5)):
        p = px(region, rv3d, rng.uniform(-15, 15), rng.uniform(-15, 15))
        if p is None:
            continue
        win.event_simulate(type='MOUSEMOVE', value='NOTHING', x=p[0], y=p[1])
        win.event_simulate(type='LEFTMOUSE', value='PRESS', x=p[0], y=p[1])
        for s in range(rng.randint(0, 6)):
            win.event_simulate(type='MOUSEMOVE', value='NOTHING', x=p[0] + 5 * s, y=p[1] + 7 * s)
            yield 0.01
        win.event_simulate(type='LEFTMOUSE', value='RELEASE', x=p[0], y=p[1])
        if rng.random() < 0.2:
            win.event_simulate(type='WHEELUPMOUSE', value='PRESS', x=p[0], y=p[1], ctrl=True)
        yield 0.03
    win.event_simulate(type=rng.choice(['RET', 'RIGHTMOUSE', 'ESC']), value='PRESS', x=10, y=10)
    yield 0.05
    if rng.random() < 0.6:
        with override():
            bpy.ops.scatter.finish_items()
        log("      finished")


def a_new_scatter():
    if too_many():
        return
    new_scatter()
    log("    new scatter, now", len(scatters()))


ACTIONS = [
    (a_settings, 30), (a_items, 10), (a_areas, 10), (a_surfaces, 4), (a_rules, 10),
    (a_pattern, 5), (a_delete_object, 3), (a_transform, 6), (a_edit_terrain, 3),
    (a_undo, 8), (a_frame, 5), (a_shading, 3), (a_render, 1), (a_save_reload, 2),
    (a_copy_paste, 1), (a_duplicate, 2), (a_edit_items, 3), (a_anim_variants, 3),
    (a_make_real, 1), (a_tint, 1), (a_remove_modifier, 1), (a_paint, 4), (a_place, 3),
    (a_new_scatter, 2), (a_avoid, 4), (a_library, 4), (a_ivy, 4),
]


def steps():
    win, area, region = win_area()
    sp = area.spaces.active
    sp.show_region_ui = True
    rv3d = sp.region_3d
    rv3d.view_perspective = 'ORTHO'
    rv3d.view_rotation = Quaternion()
    rv3d.view_location = (0, 0, 0)
    rv3d.view_distance = 45
    log("seed", SEED, "steps", STEPS)
    build_scene()
    yield 0.5
    funcs, weights = zip(*ACTIONS)
    for step in range(STEPS):
        f = rng.choices(funcs, weights)[0]
        log("step %d: %s" % (step, f.__name__))
        counts[f.__name__] = counts.get(f.__name__, 0) + 1
        try:
            res = f()
            if hasattr(res, "__next__"):
                for delay in res:
                    yield delay
        except Exception as e:
            msg = "%s: %s" % (type(e).__name__, str(e).splitlines()[0][:160] if str(e) else "")
            errors.append((step, f.__name__, msg))
            log("    PYTHON ERROR", msg)
            log("    " + traceback.format_exc().replace("\n", "\n    "))
            # recover: leave edit mode and stop running tools
            try:
                if bpy.context.object and bpy.context.object.mode != 'OBJECT':
                    with override():
                        bpy.ops.object.mode_set(mode='OBJECT')
            except Exception:
                pass
        # Record an undo step after every action, as the interface does after every change (data
        # changed from Python without one makes undo restore a state that no longer fits).
        if f is not a_undo:
            try:
                with override():
                    bpy.ops.ed.undo_push(message=f.__name__)
            except Exception as e:
                log("    undo push:", str(e).splitlines()[0][:80])
        # Watch for parents: none of the actions sets one, so any parent is a lead.
        try:
            parented = sorted("%s<-%s" % (o.name, o.parent.name) for o in bpy.data.objects if o.parent)
            if parented != getattr(steps, "parented", []):
                log("    parents now:", parented)
                steps.parented = parented
        except Exception as e:
            log("    parents: error", e)
        # the viewport redraws in between, and the evaluation runs
        try:
            bpy.context.evaluated_depsgraph_get().update()
        except Exception as e:
            log("    depsgraph:", e)
        yield rng.choice([0.0, 0.02, 0.05])
    n_inst = 0
    for inst in bpy.context.evaluated_depsgraph_get().object_instances:
        n_inst += inst.is_instance
    log("DONE in %.0f s: %d steps, %d Python errors, %d scatters, %d instances" % (
        time.time() - T0, STEPS, len(errors), len(scatters()), n_inst))
    for name in sorted(counts):
        log("   %-18s %d" % (name, counts[name]))
    for e in errors:
        log("   error at step %d (%s): %s" % e)
    bpy.ops.wm.quit_blender()


G = steps()


def tick():
    try:
        return next(G)
    except StopIteration:
        return None
    except Exception:
        log("FATAL", traceback.format_exc())
        bpy.ops.wm.quit_blender()
        return None


bpy.app.timers.register(tick, first_interval=1.0, persistent=True)
