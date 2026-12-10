# SPDX-FileCopyrightText: 2026 BlenderViz
# SPDX-License-Identifier: GPL-2.0-or-later
"""
Scatter stress test: a long random sequence of interactive changes in a real window.

Run with a window and simulated events:
  blender --enable-event-simulate --factory-startup --python bl_scatter_stress.py -- SEED STEPS LOGDIR

Every step is written to LOGDIR/stress_SEED.log before it runs, so a crash names its step.
Python errors in a step are logged and the test goes on; a crash ends the process.
Nothing is held across steps: everything is looked up by name, since undo and reopening a
file replace every object.
"""

import faulthandler
import math
import os
import random
import sys
import time
import traceback

import bpy
from mathutils import Matrix, Vector

argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
SEED = int(argv[0]) if len(argv) > 0 else 1
STEPS = int(argv[1]) if len(argv) > 1 else 400
LOGDIR = argv[2] if len(argv) > 2 else os.path.dirname(os.path.abspath(__file__))
os.makedirs(LOGDIR, exist_ok=True)
LOG = open(os.path.join(LOGDIR, "stress_%d.log" % SEED), "w", buffering=1)
faulthandler.enable(file=open(os.path.join(LOGDIR, "stress_%d.fault.txt" % SEED), "w"))
rng = random.Random(SEED)
stats = {"steps": 0, "errors": 0, "actions": {}}


def log(*a):
    LOG.write(" ".join(str(x) for x in a) + "\n")


# ---------------------------------------------------------------------------
# Scene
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


def ensure_scene():
    """(Re)make the objects the scatters use, when a step deleted them."""
    D = bpy.data
    if "Terrain" not in D.objects:
        me = D.meshes.new("Terrain")
        n, size = 30, 40.0
        verts = [((i / n - 0.5) * size, (j / n - 0.5) * size,
                  1.5 * math.sin(i * 0.35) * math.cos(j * 0.27)) for j in range(n + 1) for i in range(n + 1)]
        faces = [(j * (n + 1) + i, j * (n + 1) + i + 1, (j + 1) * (n + 1) + i + 1, (j + 1) * (n + 1) + i)
                 for j in range(n) for i in range(n)]
        me.from_pydata(verts, [], faces)
        me.uv_layers.new(name="UVMap")
        for poly in me.polygons:
            for li in poly.loop_indices:
                v = me.vertices[me.loops[li].vertex_index].co
                me.uv_layers[0].data[li].uv = (v.x / size + 0.5, v.y / size + 0.5)
        link(D.objects.new("Terrain", me))
    if "Tree" not in D.objects:
        bpy.ops.mesh.primitive_cone_add(radius1=0.5, depth=2.0, location=(0, 0, -50))
        bpy.context.object.name = "Tree"
    if "Rock" not in D.objects:
        bpy.ops.mesh.primitive_ico_sphere_add(subdivisions=2, radius=0.4, location=(3, 0, -50))
        bpy.context.object.name = "Rock"
    if "Bob" not in D.objects:
        bpy.ops.mesh.primitive_cube_add(size=0.5, location=(6, 0, -50))
        bob = bpy.context.object
        bob.name = "Bob"
        bob.shape_key_add(name="Basis")
        k = bob.shape_key_add(name="Tall")
        for v in k.data:
            v.co.z += 1.0 if v.co.z > 0 else 0.0
        k.value = 0.0
        k.keyframe_insert("value", frame=1)
        k.value = 1.0
        k.keyframe_insert("value", frame=30)
    if "Bushes" not in D.collections:
        coll = D.collections.new("Bushes")
        bpy.context.scene.collection.children.link(coll)
        for x in (0.0, 0.6):
            ob = D.objects.new("Bush%.1f" % x, D.meshes.new("Bush"))
            ob.data.from_pydata([(x, 0, 0), (x + 0.5, 0, 0), (x, 0.5, 0), (x, 0, 0.6)], [],
                                [(0, 1, 2), (0, 1, 3), (1, 2, 3), (0, 2, 3)])
            coll.objects.link(ob)
        coll.hide_render = True
    for name, closed, pts in (("Path", False, [(-18, -5, 2), (0, 3, 2), (18, -2, 2)]),
                              ("Pond", True, [(-4, -4, 3), (4, -4, 3), (5, 3, 3), (-3, 5, 3)])):
        if name not in D.objects:
            cu = D.curves.new(name, 'CURVE')
            sp = cu.splines.new('POLY')
            sp.points.add(len(pts) - 1)
            for p, co in zip(sp.points, pts):
                p.co = (*co, 1.0)
            sp.use_cyclic_u = closed
            link(D.objects.new(name, cu))
    if "House" not in D.objects:
        bpy.ops.mesh.primitive_cube_add(size=3.0, location=(8, 8, 1))
        bpy.context.object.name = "House"
    if "Markers" not in D.collections:
        coll = D.collections.new("Markers")
        bpy.context.scene.collection.children.link(coll)
        for i in range(6):
            e = D.objects.new("Mark%d" % i, None)
            e.location = (rng.uniform(-15, 15), rng.uniform(-15, 15), 1)
            e.rotation_euler.z = rng.uniform(0, 6.28)
            coll.objects.link(e)
    if "Cam" not in D.objects:
        cam = link(D.objects.new("Cam", D.cameras.new("Cam")))
        cam.location = (0, -35, 12)
        cam.rotation_euler = (math.radians(72), 0, 0)
    if bpy.context.scene.camera is None:
        bpy.context.scene.camera = D.objects["Cam"]


def scatters():
    return [o for o in bpy.data.objects if any(m.type == 'SCATTER' for m in o.modifiers)]


def pick_scatter():
    s = scatters()
    if not s:
        make_scatter()
        s = scatters()
    return rng.choice(s)


def smod(ob):
    return next(m for m in ob.modifiers if m.type == 'SCATTER')


def make_scatter():
    ensure_scene()
    with override():
        bpy.ops.object.select_all(action='DESELECT')
        for n in ("Tree", "Rock"):
            bpy.data.objects[n].select_set(True)
        t = bpy.data.objects["Terrain"]
        t.select_set(True)
        bpy.context.view_layer.objects.active = t
        bpy.ops.object.scatter_new()
    ob = bpy.context.view_layer.objects.active
    m = smod(ob)
    m.density = 0.6
    m.max_items = 60000
    return ob


def activate(ob):
    if ob.name not in bpy.context.view_layer.objects:
        return False
    for o in bpy.context.selected_objects:
        o.select_set(False)
    ob.select_set(True)
    bpy.context.view_layer.objects.active = ob
    bpy.context.scene.scatter_target = ob
    return True


# ---------------------------------------------------------------------------
# Fuzzing a struct's properties within sensible limits
# ---------------------------------------------------------------------------

SKIP = {"rna_type", "name", "type", "show_viewport", "show_render", "show_in_editmode",
        "show_on_cage", "show_expanded", "is_active", "is_override_data_editable",
        "use_apply_on_spline", "persistent_uid", "use_pin_to_last", "execution_time",
        "is_editing", "use_custom", "dabs_num", "matrix", "item"}
LIMITS = {"density": (0.0, 3.0), "max_items": (0, 80000), "display_max": (0, 80000),
          "path_spacing": (0.2, 5.0), "path_rows": (1, 5), "cluster_size": (0.5, 20.0),
          "global_scale": (0.1, 3.0), "collision_scale": (0.0, 3.0), "map_size": (0.5, 40.0),
          "noise_size": (0.5, 30.0), "camera_far": (1.0, 200.0), "shadow_distance": (0.0, 60.0),
          "path_row_spacing": (0.2, 4.0), "scale": (0.1, 3.0), "probability": (0.0, 100.0),
          "collision_radius": (0.0, 2.0), "thickness": (0.0, 5.0), "margin": (0.0, 3.0)}


def fuzz_prop(owner, prop):
    p = owner.bl_rna.properties[prop]
    if p.type == 'BOOLEAN':
        if getattr(p, "is_array", False) or p.array_length:
            return None
        v = rng.random() < 0.5
    elif p.type == 'ENUM':
        if p.is_enum_flag:
            return None
        keys = [e.identifier for e in p.enum_items]
        if not keys:
            return None
        v = rng.choice(keys)
    elif p.type in {'FLOAT', 'INT'}:
        lo, hi = LIMITS.get(prop, (p.soft_min, p.soft_max))
        lo, hi = max(lo, p.hard_min), min(hi, p.hard_max)
        if hi - lo > 1e6:
            lo, hi = -50.0, 50.0
        def one():
            r = rng.random()
            if r < 0.08:
                return lo
            if r < 0.16:
                return hi
            x = rng.uniform(lo, hi)
            return int(round(x)) if p.type == 'INT' else x
        v = [one() for _ in range(p.array_length)] if p.array_length else one()
        if p.array_length and prop in {"map_size"}:
            v = [v[0]] * p.array_length
    else:
        return None
    setattr(owner, prop, v)
    return v


def fuzz_struct(owner, n=1):
    props = [p.identifier for p in owner.bl_rna.properties
             if p.identifier not in SKIP and not p.is_readonly and p.type in {'BOOLEAN', 'ENUM', 'FLOAT', 'INT'}]
    done = []
    for _ in range(n):
        if not props:
            break
        prop = rng.choice(props)
        done.append((prop, fuzz_prop(owner, prop)))
    return done


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------

def a_fuzz_modifier():
    ob = pick_scatter()
    return ob.name, fuzz_struct(smod(ob), rng.randint(1, 4))


def a_fuzz_entry():
    ob = pick_scatter()
    m = smod(ob)
    lists = [l for l in ("scatter_items", "scatter_areas", "scatter_surfaces", "scatter_rules")
             if len(getattr(m, l))]
    if not lists:
        return "empty"
    l = rng.choice(lists)
    entry = getattr(m, l)[rng.randrange(len(getattr(m, l)))]
    return ob.name, l, fuzz_struct(entry, rng.randint(1, 3))


def random_object(types=None):
    obs = [o for o in bpy.data.objects if (types is None or o.type in types)]
    return rng.choice(obs) if obs else None


def a_add_entry():
    ensure_scene()
    ob = pick_scatter()
    m = smod(ob)
    kind = rng.choice(["item", "item", "collection", "area", "paint", "surface", "rule"])
    if kind == "item":
        m.item_add(object=random_object({'MESH', 'EMPTY', 'CURVE'}))
    elif kind == "collection":
        i = m.item_add()
        m.scatter_items[i].collection = rng.choice(list(bpy.data.collections))
    elif kind == "area":
        m.area_add(object=random_object({'CURVE', 'MESH'}), mode=rng.choice(['INCLUDE', 'EXCLUDE']))
    elif kind == "paint":
        m.area_add(mode=rng.choice(['INCLUDE', 'EXCLUDE']))
    elif kind == "surface":
        m.surface_add(object=random_object({'MESH'}))
    else:
        i = m.rule_add(input=rng.choice(['OBJECT', 'EDGE', 'CAMERA', 'ALTITUDE', 'SLOPE', 'NOISE']),
                       target=rng.choice(['DENSITY', 'SCALE']))
        m.scatter_rules[i].object = random_object()
    return ob.name, kind


def a_remove_entry():
    ob = pick_scatter()
    m = smod(ob)
    l = rng.choice(["item", "area", "surface", "rule"])
    coll = getattr(m, "scatter_%ss" % l if l != "rule" else "scatter_rules")
    if not len(coll):
        return "nothing"
    i = rng.randrange(len(coll))
    getattr(m, "%s_remove" % l)(index=i)
    return ob.name, l, i


def a_move_entry():
    ob = pick_scatter()
    m = smod(ob)
    l = rng.choice(["item", "area", "rule"])
    coll = getattr(m, "scatter_%ss" % l if l != "rule" else "scatter_rules")
    if not len(coll):
        return "nothing"
    getattr(m, "%s_move" % l)(index=rng.randrange(len(coll)), direction=rng.choice([-1, 1]))
    return ob.name, l


def a_pointer():
    ob = pick_scatter()
    m = smod(ob)
    what = rng.choice(["camera", "reference", "map", "lod", "rule_obj"])
    if what == "camera":
        m.camera = random_object({'CAMERA'}) if rng.random() < 0.7 else None
    elif what == "reference":
        m.reference_collection = rng.choice(list(bpy.data.collections) + [None])
    elif what == "map":
        with override():
            activate(ob)
            bpy.ops.scatter.map_pattern(pattern=rng.choice(
                ['NONE', 'DENSE', 'SCATTERED', 'GROUPS', 'PATCHES', 'BANDS', 'ROWS', 'NATURAL']))
    elif what == "lod" and len(m.scatter_items):
        m.scatter_items[rng.randrange(len(m.scatter_items))].lod_object = random_object({'MESH'})
    elif what == "rule_obj" and len(m.scatter_rules):
        m.scatter_rules[rng.randrange(len(m.scatter_rules))].object = random_object()
    return ob.name, what


def a_paint_dabs():
    ob = pick_scatter()
    m = smod(ob)
    painted = [a for a in m.scatter_areas if a.object is None]
    if not painted:
        m.area_add(mode='INCLUDE')
        painted = [m.scatter_areas[-1]]
    a = rng.choice(painted)
    for _ in range(rng.randint(1, 30)):
        a.dab_add(x=rng.uniform(-20, 20), y=rng.uniform(-20, 20), radius=rng.uniform(0.2, 6),
                  erase=rng.random() < 0.2, mode=rng.choice(['AREA', 'INCLUDE', 'EXCLUDE']))
    if rng.random() < 0.1:
        a.dabs_clear()
    return ob.name, a.dabs_num


def a_move_object():
    ensure_scene()
    ob = random_object({'MESH', 'CURVE', 'EMPTY', 'CAMERA'})
    ob.location += Vector((rng.uniform(-3, 3), rng.uniform(-3, 3), rng.uniform(-1, 1)))
    ob.rotation_euler.z += rng.uniform(-1, 1)
    if rng.random() < 0.3:
        ob.scale = (rng.uniform(0.3, 2),) * 3
    return ob.name


def a_delete_used():
    """Delete an object the scatters use (item, area, surface, rule, camera)."""
    names = ["Tree", "Rock", "Bob", "Path", "Pond", "House", "Terrain", "Cam", "Mark0"]
    name = rng.choice(names)
    ob = bpy.data.objects.get(name)
    if ob is None:
        ensure_scene()
        return "remade", name
    bpy.data.objects.remove(ob)
    return "deleted", name


def a_delete_scatter():
    s = scatters()
    if len(s) < 2:
        return "kept"
    ob = rng.choice(s)
    name = ob.name
    bpy.data.objects.remove(ob)
    return name


def a_operator():
    ob = pick_scatter()
    m = smod(ob)
    op = rng.choice(["fill_opposite", "edit_finish", "variants", "variants_remove", "make_real",
                     "tint", "duplicate", "back", "new"])
    with override():
        if not activate(ob):
            return "hidden"
        if op == "fill_opposite":
            if m.distribution_map is None:
                bpy.ops.scatter.map_pattern(pattern='GROUPS')
            bpy.ops.scatter.fill_opposite()
        elif op == "edit_finish":
            if m.is_editing:
                bpy.ops.scatter.finish_items()
            else:
                m.max_items = min(m.max_items, 3000)
                bpy.ops.scatter.edit_items()
                coll = bpy.data.collections.get(ob.name + " Items (editing)")
                if coll and len(coll.objects):
                    for o in list(coll.objects)[:rng.randint(0, 5)]:
                        if rng.random() < 0.5:
                            bpy.data.objects.remove(o)
                        else:
                            o.location.x += rng.uniform(-2, 2)
                if rng.random() < 0.7:
                    activate(ob)
                    bpy.ops.scatter.finish_items()
        elif op == "variants":
            items = [i for i, it in enumerate(m.scatter_items) if it.object and "scatter_anim_source" not in it.object]
            if items:
                m.active_item_index = rng.choice(items)
                bpy.ops.scatter.anim_variants(count=rng.randint(2, 6), spread=rng.randint(1, 60),
                                              loop=rng.random() < 0.5)
        elif op == "variants_remove":
            if len(m.scatter_items):
                m.active_item_index = rng.randrange(len(m.scatter_items))
                bpy.ops.scatter.anim_variants_remove()
        elif op == "make_real":
            m.max_items = min(m.max_items, 400)
            bpy.ops.scatter.make_real()
            coll = bpy.data.collections.get(ob.name + " Real")
            if coll:
                for o in list(coll.objects):
                    bpy.data.objects.remove(o)
                bpy.data.collections.remove(coll)
            m.show_viewport = True
            m.show_render = True
        elif op == "tint":
            bpy.ops.scatter.tint_materials()
        elif op == "duplicate":
            bpy.ops.object.duplicate(linked=rng.random() < 0.5)
        elif op == "back":
            if not m.is_editing:
                bpy.ops.scatter.back_to_generated()
        elif op == "new":
            if len(scatters()) < 6:
                make_scatter()
    return ob.name, op


def a_brush():
    """Paint, size and erase with the brush tool through simulated mouse and keys."""
    ob = pick_scatter()
    win, area, region = win_area()
    sp = area.spaces.active
    with override():
        activate(ob)
        r = bpy.ops.scatter.paint('INVOKE_DEFAULT', new_area=rng.choice(['INCLUDE', 'EXCLUDE']))
    yield 0.05
    for stroke in range(rng.randint(1, 3)):
        x, y = region.x + rng.randint(50, region.width - 50), region.y + rng.randint(50, region.height - 50)
        ctrl = rng.random() < 0.3
        win.event_simulate(type='MOUSEMOVE', value='NOTHING', x=x, y=y, ctrl=ctrl)
        yield 0.02
        if rng.random() < 0.3:
            win.event_simulate(type='F', value='PRESS', x=x, y=y)
            win.event_simulate(type='F', value='RELEASE', x=x, y=y)
            win.event_simulate(type='MOUSEMOVE', value='NOTHING', x=x + 40, y=y)
            win.event_simulate(type='LEFTMOUSE', value='PRESS', x=x + 40, y=y)
            win.event_simulate(type='LEFTMOUSE', value='RELEASE', x=x + 40, y=y)
            yield 0.02
        if rng.random() < 0.3:
            win.event_simulate(type='EXCLUDE' == 'x' and 'E' or 'RIGHT_BRACKET', value='PRESS', x=x, y=y)
        win.event_simulate(type='LEFTMOUSE', value='PRESS', x=x, y=y, ctrl=ctrl)
        for k in range(rng.randint(2, 12)):
            x += rng.randint(-25, 25)
            y += rng.randint(-25, 25)
            win.event_simulate(type='MOUSEMOVE', value='NOTHING', x=x, y=y, ctrl=ctrl)
            yield 0.01
        win.event_simulate(type='LEFTMOUSE', value='RELEASE', x=x, y=y, ctrl=ctrl)
        yield 0.02
        if rng.random() < 0.3:
            # Change the size in the sidebar while the brush is on, and switch brush.
            bpy.context.scene.scatter_brush_radius = rng.uniform(0.2, 5)
            with override():
                bpy.ops.scatter.paint('INVOKE_DEFAULT', new_area=rng.choice(['INCLUDE', 'EXCLUDE']))
            yield 0.02
        if rng.random() < 0.15:
            with override():
                bpy.ops.ed.undo()
            yield 0.05
    win.event_simulate(type='RET', value='PRESS', x=x, y=y)
    yield 0.05
    return r


def a_place():
    ob = pick_scatter()
    m = smod(ob)
    win, area, region = win_area()
    with override():
        activate(ob)
        if not m.is_editing:
            m.max_items = min(m.max_items, 2000)
            bpy.ops.scatter.edit_items()
        r = bpy.ops.scatter.place_items('INVOKE_DEFAULT')
    yield 0.05
    for _ in range(rng.randint(1, 5)):
        x, y = region.x + rng.randint(50, region.width - 50), region.y + rng.randint(50, region.height - 50)
        win.event_simulate(type='MOUSEMOVE', value='NOTHING', x=x, y=y)
        if rng.random() < 0.3:
            win.event_simulate(type='WHEELUPMOUSE', value='PRESS', x=x, y=y, ctrl=True)
        win.event_simulate(type='LEFTMOUSE', value='PRESS', x=x, y=y)
        win.event_simulate(type='MOUSEMOVE', value='NOTHING', x=x + 30, y=y + 20)
        win.event_simulate(type='LEFTMOUSE', value='RELEASE', x=x + 30, y=y + 20)
        yield 0.02
    win.event_simulate(type='RET', value='PRESS', x=x, y=y)
    yield 0.03
    if rng.random() < 0.8:
        ob = bpy.data.objects.get(ob.name)
        if ob is not None:
            with override():
                activate(ob)
                bpy.ops.scatter.finish_items()
    return r


def a_undo_redo():
    with override():
        bpy.ops.ed.undo_push(message="stress")
        n = rng.randint(1, 4)
        for _ in range(n):
            bpy.ops.ed.undo()
        if rng.random() < 0.5:
            for _ in range(rng.randint(1, n)):
                bpy.ops.ed.redo()
    return n


def a_frame():
    bpy.context.scene.frame_set(rng.randint(-10, 120))
    return bpy.context.scene.frame_current


def a_shading():
    win, area, region = win_area()
    sc = bpy.context.scene
    sc.render.engine = rng.choice(['CYCLES', 'BLENDER_EEVEE', 'BLENDER_WORKBENCH'])
    if sc.render.engine == 'CYCLES':
        sc.cycles.preview_samples = 1
        sc.cycles.samples = 1
    area.spaces.active.shading.type = rng.choice(['SOLID', 'RENDERED', 'RENDERED', 'MATERIAL'])
    return sc.render.engine, area.spaces.active.shading.type


def a_render():
    sc = bpy.context.scene
    sc.render.engine = rng.choice(['CYCLES', 'BLENDER_EEVEE'])
    sc.cycles.samples = 1
    sc.render.resolution_x, sc.render.resolution_y = 64, 48
    sc.render.resolution_percentage = 100
    if sc.camera is None:
        ensure_scene()
        sc.camera = bpy.data.objects["Cam"]
    bpy.ops.render.render()
    return sc.render.engine


def a_save_reopen():
    path = os.path.join(LOGDIR, "stress_%d.blend" % SEED)
    bpy.ops.wm.save_as_mainfile(filepath=path, copy=False)
    bpy.ops.wm.open_mainfile(filepath=path)
    return len(scatters())


def a_copy_paste():
    with override():
        bpy.ops.object.select_all(action='DESELECT')
        for o in scatters()[:2]:
            o.select_set(True)
        bpy.ops.view3d.copybuffer()
        bpy.ops.view3d.pastebuffer()
    return len(scatters())


def a_convert():
    ob = pick_scatter()
    with override():
        activate(ob)
        if rng.random() < 0.5:
            bpy.ops.object.duplicates_make_real() if False else None
        smod(ob).max_items = min(smod(ob).max_items, 500)
        bpy.ops.object.convert(target='MESH', keep_original=True)
    return ob.name


ACTIONS = [
    (a_fuzz_modifier, 30), (a_fuzz_entry, 14), (a_add_entry, 10), (a_remove_entry, 6),
    (a_move_entry, 3), (a_pointer, 8), (a_paint_dabs, 5), (a_move_object, 8),
    (a_delete_used, 3), (a_delete_scatter, 1), (a_operator, 8), (a_brush, 3), (a_place, 2),
    (a_undo_redo, 5), (a_frame, 4), (a_shading, 3), (a_render, 1), (a_save_reopen, 1),
    (a_copy_paste, 1), (a_convert, 1),
]
WEIGHTS = [w for _f, w in ACTIONS]


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

def run():
    ensure_scene()
    win, area, region = win_area()
    area.spaces.active.region_3d.view_distance = 60
    make_scatter()
    yield 0.3
    t0 = time.time()
    for step in range(STEPS):
        func = rng.choices([f for f, _w in ACTIONS], weights=WEIGHTS)[0]
        log("step %d %s" % (step, func.__name__))
        stats["actions"][func.__name__] = stats["actions"].get(func.__name__, 0) + 1
        try:
            result = func()
            if hasattr(result, "__next__"):
                try:
                    while True:
                        yield next(result)
                except StopIteration as stop:
                    result = stop.value
            log("   ->", result)
        except Exception:
            stats["errors"] += 1
            log("   PYTHON ERROR\n" + traceback.format_exc())
        stats["steps"] += 1
        # Let the window evaluate and draw (and the rendered view sync) between steps.
        yield rng.choice([0.0, 0.01, 0.02, 0.05])
    log("DONE %d steps in %.0f s, %d Python errors" % (stats["steps"], time.time() - t0, stats["errors"]))
    log("actions", sorted(stats["actions"].items()))
    bpy.ops.wm.quit_blender()


G = run()


def tick():
    try:
        return next(G)
    except StopIteration:
        return None
    except Exception:
        log("RUNNER ERROR\n" + traceback.format_exc())
        bpy.ops.wm.quit_blender()
        return None


# Persistent: the test saves and reopens the file, which removes other timers.
bpy.app.timers.register(tick, first_interval=1.0, persistent=True)
