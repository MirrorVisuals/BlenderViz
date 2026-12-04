# SPDX-License-Identifier: GPL-2.0-or-later
"""
Tests for the scatter library (viz_scatter_library.py): the built-in setups, Poly Haven models
(downloaded once into the user's cache, so the first run needs the network), saving and applying
setups of your own.

  blender -b --factory-startup --python tests/python/bl_scatter_library.py
"""

import json
import math
import os
import sys
import tempfile
import time
import traceback

import bpy

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "scripts",
                                "startup"))
import viz_scatter as vs  # noqa: E402
import viz_scatter_library as L  # noqa: E402

failures = []
TMP = tempfile.mkdtemp(prefix="scatter_library_")


def check(cond, msg):
    print(("  ok    " if cond else "  FAIL  ") + msg, flush=True)
    if not cond:
        failures.append(msg)


def count(ob):
    dg = bpy.context.evaluated_depsgraph_get()
    dg.update()
    return sum(1 for i in dg.object_instances if i.is_instance and i.parent and i.parent.original == ob)


def terrain(size=30.0):
    bpy.ops.mesh.primitive_grid_add(x_subdivisions=30, y_subdivisions=30, size=size)
    t = bpy.context.object
    t.name = "Terrain"
    for v in t.data.vertices:
        v.co.z = 0.6 * math.sin(v.co.x * 0.3) * math.cos(v.co.y * 0.25)
    return t


def border_curve():
    cu = bpy.data.curves.new("Border", 'CURVE')
    cu.dimensions = '3D'
    sp = cu.splines.new('POLY')
    sp.points.add(1)
    sp.points[0].co = (-12, 0, 0, 1)
    sp.points[1].co = (12, 0, 0, 1)
    ob = bpy.data.objects.new("Border", cu)
    bpy.context.scene.collection.objects.link(ob)
    return ob


try:
    print("Setups and models")
    L._reload_previews()
    builtin = [s for s in L.setups() if s["builtin"]]
    check(len(builtin) >= 8, "%d built-in setups" % len(builtin))
    used = sorted({m for s in builtin for m in L.setup_models(s)})
    check(all(m in L.MODELS for m in used), "every model a setup uses is in the model list")
    check(L.model_variants("grass_medium_01",
                           ["grass_medium_01_mid_a_LOD0", "grass_medium_01_mid_a_LOD1",
                            "grass_medium_01_mid_a_LOD2", "grass_medium_01_geonodes_mid_a_LOD0",
                            "grass_medium_01_geometry_nodes"]) ==
          {"mid_a": ("grass_medium_01_mid_a_LOD0", "grass_medium_01_mid_a_LOD2")},
          "variants: LOD0 is the item, LOD2 its stand-in, generators are skipped")
    check(L.model_variants("fir_sapling", ["fir_sapling_a", "fir_sapling_b"]) ==
          {"a": ("fir_sapling_a", None), "b": ("fir_sapling_b", None)},
          "variants without LODs")
    check(set(L.model_variants("tree_small_02", [
        "tree_small_02_trunk", "tree_small_02_LOD0", "tree_small_02_LOD2", "tree_small_02_leaves_a_LOD0",
        "tree_small_02_geometry_nodes"])) == {""} and
          set(L.model_variants("fir_sapling_medium", [
              "fir_sapling_medium_a_LOD0", "fir_sapling_medium_twigs_a_LOD0",
              "fir_sapling_medium_needles_a", "fir_sapling_medium_dead_branches_a",
              "fir_sapling_medium_twigs_tips_a_LOD0"])) == {"a"} and
          set(L.model_variants("grass_medium_02", ["grass_medium_02_a", "grass_medium_02_a_geo"])) == {"a"} and
          set(L.model_variants("grass_bermuda_01", ["grass_bermuda_01_small_a",
                                                    "grass_bermuda_01_geometry_small_a"])) == {"small_a"} and
          set(L.model_variants("dry_branches_medium_01", ["dry_branches_medium_01_a"])) == {"a"},
          "parts (trunk, leaves, twigs, needles, branches) and generator copies are not items")
    t0 = time.time()
    missing = [m for m in used if L.model_blend(m) is None]
    for m in missing:
        L.download_model(m)
    check(all(L.model_blend(m) for m in used),
          "%d models ready (%d downloaded in %.0f s)" % (len(used), len(missing), time.time() - t0))

    for s in builtin:
        bpy.ops.wm.read_factory_settings(use_empty=True)
        print(s["name"], flush=True)
        ground = terrain()
        curves = [border_curve()] if any(l["settings"].get("distribution_mode") == 'PATH'
                                         for l in s["layers"]) else []
        t0 = time.time()
        made = L.apply_setup(bpy.context, s, [ground], curves)
        check(len(made) == len(s["layers"]),
              "%s: %d scatters, one per layer" % (s["name"], len(made)))
        for ob, layer in zip(made, s["layers"]):
            mod = vs.scatter_modifier(ob)
            n = count(ob)
            want_avoid = len(layer.get("avoid", []))
            lods = sum(1 for i in mod.scatter_items if i.lod_object is not None)
            check(len(mod.scatter_items) > 0 and n > 0 and len(mod.scatter_avoids) == want_avoid,
                  "  %s: %d items (%d with LOD), %d instances, avoids %d" %
                  (layer["name"], len(mod.scatter_items), lods, n, len(mod.scatter_avoids)))
            for key, value in layer["settings"].items():
                got = getattr(mod, key)
                got = list(got) if not isinstance(got, (str, int, float, bool)) else got
                same = (all(abs(a - b) < 1e-4 for a, b in zip(got, value)) if isinstance(value, list)
                        else (abs(got - value) < 1e-4 if isinstance(value, float) else got == value))
                if not same:
                    check(False, "  %s.%s = %r (setup: %r)" % (layer["name"], key, got, value))
        print("  %.1f s" % (time.time() - t0))
        lib = bpy.data.collections.get(L.LIBRARY_COLLECTION)
        check(lib is not None and lib.hide_render and lib.hide_viewport and
              all(o.get("scatter_model") for o in lib.objects),
              "  the models are in the hidden Scatter Library collection")

    print("Models are brought in once")
    bpy.ops.wm.read_factory_settings(use_empty=True)
    ground = terrain()
    meadow = next(s for s in builtin if s["name"] == "Meadow")
    L.apply_setup(bpy.context, meadow, [ground])
    n_obs = len(bpy.data.objects)
    n_mats = len(bpy.data.materials)
    L.apply_setup(bpy.context, meadow, [ground])
    check(len(bpy.data.objects) == n_obs + 3 and len(bpy.data.materials) == n_mats,
          "a second Meadow adds 3 scatters and no models or materials")

    print("Settings round trip")
    mod = vs.scatter_modifier(bpy.data.objects["Meadow Grass"])
    saved = L.settings_of(mod)
    o2 = bpy.data.objects.new("Copy", bpy.data.meshes.new("Copy"))
    bpy.context.scene.collection.objects.link(o2)
    m2 = o2.modifiers.new("Scatter", 'SCATTER')
    L.apply_settings(m2, saved)
    check(L.settings_of(m2) == saved, "settings_of / apply_settings give the same settings")
    check("scatter_items" not in saved and "name" not in saved and "is_editing" not in saved,
          "settings leave out items, the name and the editing state")

    print("Save a setup of your own")
    L.user_setups_dir = lambda: TMP
    bpy.ops.wm.read_factory_settings(use_empty=True)
    ground = terrain()
    bpy.ops.mesh.primitive_cone_add(radius1=0.4, depth=1.5, location=(0, 0, -40))
    cone = bpy.context.object
    cone.name = "My Cone"
    sc = bpy.data.objects.new("My Scatter", bpy.data.meshes.new("My Scatter"))
    bpy.context.scene.collection.objects.link(sc)
    m = sc.modifiers.new("Scatter", 'SCATTER')
    m.surface_add(object=ground)
    m.item_add(object=cone)
    pairs = L.load_model("rock_07", bpy.context.scene)
    m.item_add(object=pairs[0][0])
    m.scatter_items[1].lod_object = pairs[0][1]
    m.density = 0.7
    m.diversity = 'CLUSTERS'
    r = m.rule_add(input='SLOPE', target='DENSITY')
    m.scatter_rules[r].input_to = 25.0
    bpy.context.view_layer.objects.active = sc
    vs._remember(bpy.context.scene, sc)
    bpy.ops.scatter.map_pattern(pattern='PATCHES')
    n_before = count(sc)
    path = L.save_setup(bpy.context, "My Rocks", "A test", [sc])
    with open(path) as f:
        data = json.load(f)
    check(os.path.exists(path) and os.path.exists(os.path.splitext(path)[0] + ".blend"),
          "saved: my_rocks.json and my_rocks.blend (the cone)")
    lay = data["layers"][0]
    check(lay["items"][0].get("object") == "My Cone" and lay["items"][1].get("model") == "rock_07" and
          lay.get("pattern") == 'PATCHES' and lay["rules"][0]["input"] == 'SLOPE',
          "the setup keeps the cone by name, the rock as a library model, the pattern and the effect")
    L._reload_previews()
    mine = next((s for s in L.setups() if s["name"] == "My Rocks"), None)
    check(mine is not None and not mine["builtin"], "it is listed as one of yours")

    bpy.ops.wm.read_factory_settings(use_empty=True)
    ground = terrain()
    made = L.apply_setup(bpy.context, mine, [ground])
    m3 = vs.scatter_modifier(made[0])
    names = [i.object.name if i.object else None for i in m3.scatter_items]
    check(len(made) == 1 and "My Cone" in names and any(n and n.startswith("rock_07") for n in names) and
          m3.scatter_items[1].lod_object is not None and vs.current_pattern(m3) == 'PATCHES' and
          abs(m3.density - 0.7) < 1e-6 and m3.diversity == 'CLUSTERS' and len(m3.scatter_rules) == 1,
          "applied in a new file: the cone comes from the setup's .blend, the rock from the cache")
    check(count(made[0]) == n_before, "the same %d items as the scatter it was saved from" % n_before)
except Exception:
    check(False, "the test ran to the end:\n" + traceback.format_exc())

if failures:
    print("\n%d FAILED:" % len(failures))
    for f in failures:
        print("  " + f.splitlines()[0][:300])
    print("RESULT: FAILED")
    sys.exit(1)
print("\nRESULT: ALL PASSED")
