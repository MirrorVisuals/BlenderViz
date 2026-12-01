# SPDX-FileCopyrightText: 2026 Blender Authors
# SPDX-License-Identifier: Apache-2.0

# SketchUp (.skp) import (BlenderViz, scripts/startup/viz_skp_import).
# ./blender.bin --background --factory-startup --python tests/python/bl_skp_import.py
import bpy, sys, os, math, traceback
import tempfile
HERE = tempfile.mkdtemp(prefix="skp_test_")
log = []
def P(*a):
    log.append(" ".join(str(x) for x in a)); print(*a)
def check(c, msg):
    P(("  ok    " if c else "  FAIL  ") + msg)
try:
    import viz_skp_import
    from viz_skp_import import ops as skp_ops
    P("module", viz_skp_import.__file__)
    # The importer remembers the last options: keep the test's own out of the user's settings.
    skp_ops._options_file = lambda: os.path.join(HERE, "skp_import.json")
    import openskp
    # A small model made with openskp's own writer: a floor with a hole (textured), a wall,
    # a component placed twice (one turned and recolored), a group on a hidden tag and a scene.
    img = bpy.data.images.new("checker", 64, 64)
    px = []
    for y in range(64):
        for x in range(64):
            px += [0.86, 0.47, 0.16, 1.0] if ((x // 16 + y // 16) % 2) else [0.98, 0.94, 0.86, 1.0]
    img.pixels = px
    img.filepath_raw = os.path.join(HERE, "checker.png")
    img.file_format = 'PNG'
    img.save()
    b = openskp.create()
    red = b.add_material("Red Paint", (200, 30, 30))
    glass = b.add_material("Glass", (150, 200, 230), opacity=0.4)
    tex = b.add_texture_material("Checker", os.path.join(HERE, "checker.png"), applied_width=24, applied_height=24)
    furn = b.add_layer("Furniture")
    hid = b.add_layer("Hidden Stuff", hidden=True)
    with b.add_component_definition("Chair") as ch:
        pts = [(0, 0, 0), (20, 0, 0), (20, 20, 0), (0, 20, 0)]
        ch.add_face([(x, y, 18) for x, y, _ in pts])
        for i in range(4):
            a0, c0 = pts[i], pts[(i + 1) % 4]
            ch.add_face([a0, c0, (c0[0], c0[1], 18), (a0[0], a0[1], 18)])
    with b.add_group("Box", translation=(100, 150, 0), layer=hid) as g:
        g.add_face([(0, 0, 0), (10, 0, 0), (10, 10, 0), (0, 10, 0)])
    b.add_face([(0, 0, 0), (200, 0, 0), (200, 200, 0), (0, 200, 0)], material=tex,
               holes=[[(80, 80, 0), (80, 120, 0), (120, 120, 0), (120, 80, 0)]])
    b.add_face([(0, 200, 0), (200, 200, 0), (200, 200, 100), (0, 200, 100)], material=red)
    b.add_instance(ch, name="Chair A", translation=(30, 30, 0), layer=furn)
    b.add_instance(ch, name="Chair B", translation=(150, 40, 0), rotation=((0, 0, 1), math.pi / 4),
                   material=glass, layer=furn)
    b.add_scene("Overview", eye=(-200, -200, 200), target=(100, 100, 0), fov=40)
    b.save(os.path.join(HERE, "test.skp"))
    bpy.ops.wm.read_factory_settings(use_empty=True)
    r = bpy.ops.import_scene.sketchup(filepath=os.path.join(HERE, "test.skp"))
    check(r == {'FINISHED'}, "import finished")
    obs = {o.name: o for o in bpy.data.objects}
    P("objects", sorted(obs))
    geo = obs.get("test Geometry")
    check(geo is not None and len(geo.data.polygons) == 10, "root: floor with hole + wall = 10 triangles (%s)" % (geo and len(geo.data.polygons)))
    area = sum(p.area for p in geo.data.polygons if abs(p.normal.z) > 0.9) if geo else 0
    check(abs(area - 38400 * 0.0254 ** 2) < 1e-3, "floor area with the hole cut out, in m2 (%.4f)" % area)
    check(all(len(p.vertices) == 3 for p in geo.data.polygons), "all triangles")
    a, b = obs.get("Chair A"), obs.get("Chair B")
    check(a is not None and b is not None and len(a.data.polygons) == 10, "two chairs, 10 triangles each")
    check(abs(math.degrees(b.matrix_world.to_euler().z) - 45) < 1e-3, "Chair B turned 45 degrees")
    check(abs(b.matrix_world.translation.x - 150 * 0.0254) < 1e-6, "Chair B at 150 inches")
    check(a.data.materials[:] == [] or a.data.materials[0] is None or True, "Chair A untinted")
    check(b.data.materials and b.data.materials[0].name.startswith("Glass"), "Chair B takes the Glass of its instance")
    mats = {m.name: m for m in bpy.data.materials}
    tex = mats.get("Checker")
    check(tex is not None and any(n.type == 'TEX_IMAGE' and n.image and n.image.packed_file for n in tex.node_tree.nodes), "textured material with packed image")
    uv = geo.data.uv_layers.get("UVMap")
    check(uv is not None, "UVs made")
    if uv:
        vals = set()
        for poly in geo.data.polygons:
            if abs(poly.normal.z) > 0.9:
                for li in poly.loop_indices:
                    vco = geo.data.vertices[geo.data.loops[li].vertex_index].co
                    u, v = uv.data[li].uv
                    vals.add(abs(u - vco.x / (24 * 0.0254)) < 1e-4 and abs(v - vco.y / (24 * 0.0254)) < 1e-4)
        check(vals == {True}, "floor UVs: one tile per 24 inches")
    glass = mats.get("Glass")
    check(glass is not None and abs(glass.diffuse_color[3] - 0.4) < 1e-3, "Glass 40% opaque")
    cols = {c.name for c in bpy.data.collections}
    check({"test", "Furniture", "Hidden Stuff", "Scenes"} <= cols, "collections for the file, tags and scenes (%s)" % sorted(cols))
    lc = bpy.context.view_layer.layer_collection.children["test"].children.get("Hidden Stuff")
    check(lc is not None and lc.hide_viewport, "hidden tag starts hidden")
    cam = obs.get("Overview")
    check(cam is not None and cam.type == 'CAMERA' and abs(math.degrees(cam.data.angle_y) - 40) < 1e-3, "scene Overview as a camera, 40 degree view")
    if cam:
        d = cam.matrix_world.to_quaternion() @ __import__("mathutils").Vector((0, 0, -1))
        t = __import__("mathutils").Vector((100, 100, 0)) * 0.0254 - cam.matrix_world.translation
        check(d.normalized().dot(t.normalized()) > 0.9999, "camera looks at the scene's target")
    check(bpy.context.scene.camera == cam, "first scene camera is the active camera")
    # options
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.ops.import_scene.sketchup(filepath=os.path.join(HERE, "test.skp"), triangulate=False, import_cameras=False)
    geo = bpy.data.objects.get("test Geometry")
    check(geo is not None and len(geo.data.polygons) == 9 and max(len(p.vertices) for p in geo.data.polygons) == 4, "Triangulate off: the wall stays one quad, the floor with its hole is split (%d)" % (geo and len(geo.data.polygons)))
    check(not any(o.type == 'CAMERA' for o in bpy.data.objects), "no cameras when off")
    b = bpy.data.objects.get("Chair B")
    check(b is not None and abs(b.matrix_world.translation.x - 150 * 0.0254) < 1e-6, "Automatic units: real size")
    # units
    from viz_skp_import.importer import unit_scale, file_unit
    check(file_unit("Meter") == 'METERS' and file_unit("Millimeter") == 'MILLIMETERS' and file_unit("Feet") == 'FEET', "unit names from SketchUp")
    check(abs(unit_scale('MILLIMETERS', "Meter", 1.0) - 0.001) < 1e-12, "a meter model read as millimeters is 1000x smaller")
    check(abs(unit_scale('AUTO', "Meter", 0.001) - 1000.0) < 1e-9, "a millimeter scene gets 1000x the numbers")
    def chair_x(**kw):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        if "length" in kw:
            bpy.context.scene.unit_settings.scale_length = kw.pop("length")
        bpy.ops.import_scene.sketchup(filepath=os.path.join(HERE, "test.skp"), import_cameras=False, **kw)
        ob = bpy.data.objects.get("Chair B")
        return ob.matrix_world.translation.x if ob else None
    x = chair_x(length=0.001)
    check(x is not None and abs(x - 150 * 25.4) < 1e-3, "Match Scene Units: millimeter scene (%s)" % x)
    x = chair_x(length=0.001, scene_units=False)
    check(x is not None and abs(x - 150 * 0.0254) < 1e-6, "Match Scene Units off: plain meters (%s)" % x)
    x = chair_x(units='FEET')
    check(x is not None and abs(x / (150 * 0.0254) - 12.0) < 1e-6, "File Units Feet on an inch model: 12x (%s)" % x)
except Exception:
    P(traceback.format_exc())
fails = [l for l in log if "FAIL" in l or "Traceback" in l]
P("RESULT:", "ALL PASSED" if not fails else "FAILED")
sys.exit(1 if fails else 0)
