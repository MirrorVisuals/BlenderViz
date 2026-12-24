# SPDX-FileCopyrightText: 2026 Blender Authors
# SPDX-License-Identifier: Apache-2.0

# 3D Studio (.3ds) import and export (BlenderViz, scripts/startup/viz_3ds).
# ./blender.bin --background --factory-startup --python tests/python/bl_viz_3ds.py [-- test_samples ...]
import math
import os
import sys
import tempfile
import time
import traceback

import bpy
import numpy as np
from mathutils import Matrix, Vector

HERE = tempfile.mkdtemp(prefix="3ds_test_")
SAMPLES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "files", "io_tests", "3ds")
fails = []


def check(ok, text):
    print(("  ok    " if ok else "  FAIL  ") + text)
    if not ok:
        fails.append(text)


def empty():
    bpy.ops.wm.read_factory_settings(use_empty=True)


def world_verts(ob):
    a = np.empty(len(ob.data.vertices) * 3, np.float32)
    ob.data.vertices.foreach_get("co", a)
    m = np.array(ob.matrix_world)
    return a.reshape(-1, 3) @ m[:3, :3].T + m[:3, 3]


def bounds(obs):
    v = np.vstack([world_verts(o) for o in obs if o.type == 'MESH' and len(o.data.vertices)])
    return np.array((v.min(0), v.max(0)))


def area_volume(ob):
    """World area, and volume (its sign tells which way the faces point)."""
    v = world_verts(ob)
    ob.data.calc_loop_triangles()
    t = np.array([tuple(x.vertices) for x in ob.data.loop_triangles])
    if ob.matrix_world.determinant() < 0:
        t = t[:, ::-1]
    a, b, c = v[t[:, 0]], v[t[:, 1]], v[t[:, 2]]
    return (np.linalg.norm(np.cross(b - a, c - a), axis=1).sum() / 2, (a * np.cross(b, c)).sum() / 6)


def load(path, **kw):
    kw.setdefault("units", 'METERS')
    return bpy.ops.import_scene.viz_3ds(filepath=path, **kw)


def save(name, **kw):
    path = os.path.join(HERE, name)
    kw.setdefault("units", 'METERS')
    return path, bpy.ops.export_scene.viz_3ds(filepath=path, **kw)


def test_samples():
    from viz_3ds.reader import read_3ds
    for name in ("cube", "hierarchy_lara", "hierarchy_greek_trireme"):
        path = os.path.join(SAMPLES, name + ".3ds")
        if not os.path.isfile(path) or os.path.getsize(path) < 200:
            print("  skip  sample", name)
            continue
        empty()
        check(load(path) == {'FINISHED'}, name + ": imports")
        src = read_3ds(path)
        obs = {o.name: o for o in bpy.data.objects}
        worst = 0.0
        for s in src.objects:
            if len(s.faces):
                used = s.verts[np.unique(s.faces)]
                b = bounds([obs[s.name]])
                worst = max(worst, np.abs(b - (used.min(0), used.max(0))).max())
        check(worst < 2e-3, "%s: every object where the file has it (off by %.2g)" % (name, worst))
        check(any(o.parent for o in obs.values()) == (name != "cube"), name + ": parents")
        before = bounds(obs.values())
        count = len([o for o in obs.values() if o.type == 'MESH' and len(o.data.polygons)])
        path, r = save(name + "_out.3ds")
        empty()
        load(path)
        check(np.abs(bounds(bpy.data.objects) - before).max() < 2e-3, name + ": same place after a round trip")
        check(len([o for o in bpy.data.objects if o.type == 'MESH']) == count, name + ": same objects after a round trip")


def build_scene():
    empty()
    img = bpy.data.images.new("a long checker name", 8, 8)
    img.pixels = [0.5, 0.25, 0.75, 1.0] * 64
    red = bpy.data.materials.new("Red Paint")
    red.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value = (0.6, 0.05, 0.02, 1)
    red.node_tree.nodes["Principled BSDF"].inputs["Roughness"].default_value = 0.3
    glass = bpy.data.materials.new("Glass")
    glass.node_tree.nodes["Principled BSDF"].inputs["Alpha"].default_value = 0.4
    tex = bpy.data.materials.new("Checker with a long name")
    t = tex.node_tree.nodes.new("ShaderNodeTexImage")
    t.image = img
    m = tex.node_tree.nodes.new("ShaderNodeMapping")
    m.inputs["Scale"].default_value = (3, 2, 1)
    tex.node_tree.links.new(m.outputs[0], t.inputs[0])
    tex.node_tree.links.new(t.outputs[0], tex.node_tree.nodes["Principled BSDF"].inputs["Base Color"])

    link = bpy.context.collection.objects.link
    parent = bpy.data.objects.new("Group", None)
    link(parent)
    parent.location, parent.rotation_euler = (1, 2, 3), (0.3, -0.5, 1.1)
    bpy.ops.mesh.primitive_cube_add()
    cube = bpy.context.object
    cube.name = "Cube"
    cube.parent = parent
    cube.location, cube.rotation_euler, cube.scale = (2, 0, 1), (0.7, 0.2, -0.4), (1, 2, -0.5)  # Mirrored.
    for x in (red, glass, tex):
        cube.data.materials.append(x)
    for i, p in enumerate(cube.data.polygons):
        p.material_index = i % 3
    bpy.ops.mesh.primitive_uv_sphere_add(segments=24, ring_count=12, location=(5, 0, 0))
    ball = bpy.context.object
    ball.name = "A ball with a long name"
    ball.parent = cube
    ball.data.materials.append(tex)
    ball.data.polygons.foreach_set("use_smooth", [True] * len(ball.data.polygons))
    bpy.ops.mesh.primitive_cylinder_add(vertices=16, location=(-4, 0, 0))
    can = bpy.context.object
    can.name = "Can"
    bpy.ops.object.shade_smooth_by_angle(angle=math.radians(40))
    cam = bpy.data.objects.new("Cam", bpy.data.cameras.new("Cam"))
    link(cam)
    cam.location, cam.rotation_euler, cam.data.angle = (3, -8, 2), (1.3, 0.2, 0.4), math.radians(55)
    spot = bpy.data.objects.new("Spot", bpy.data.lights.new("Spot", 'SPOT'))
    link(spot)
    spot.location, spot.rotation_euler = (0, 0, 5), (0.4, 0.1, 0)
    spot.data.energy, spot.data.spot_size, spot.data.spot_blend = 500, 1.0, 0.25
    lamp = bpy.data.objects.new("Lamp", bpy.data.lights.new("Lamp", 'POINT'))
    link(lamp)
    lamp.location, lamp.data.color = (1, 1, 4), (1.0, 0.5, 0.2)
    bpy.context.view_layer.update()
    return {o.name[:10].strip(): o for o in bpy.data.objects}


def test_round_trip():
    src = build_scene()
    want = {n: area_volume(o) for n, o in src.items() if o.type == 'MESH'}
    boxes = {n: bounds([o]) for n, o in src.items() if o.type == 'MESH'}
    cam, spot = src["Cam"].matrix_world.copy(), src["Spot"].matrix_world.copy()
    path, r = save("scene.3ds")
    check(r == {'FINISHED'}, "export finished")
    empty()
    load(path)
    obs = {o.name: o for o in bpy.data.objects}
    for n in want:
        ob = obs.get(n)
        check(ob is not None, "%s is there" % n)
        if ob is None:
            continue
        got = area_volume(ob)
        check(all(abs(a - b) < 1e-3 * abs(a) for a, b in zip(want[n], got)), "%s: area, volume and face direction" % n)
        check(np.abs(bounds([ob]) - boxes[n]).max() < 1e-4, "%s: place" % n)
    check(len(obs["Cube"].data.vertices) == 8 and len(obs["Cube"].data.edges) == 18, "UV seams joined")
    check(obs["Cube"].parent == obs.get("Group") and obs["A ball wit"].parent == obs["Cube"], "hierarchy")
    check(obs["Group"].type == 'EMPTY', "empty comes back")
    check(np.abs(np.array(obs["Cam"].matrix_world) - np.array(cam)).max() < 1e-4, "camera place, aim and roll")
    check(abs(obs["Cam"].data.angle - math.radians(55)) < 1e-4, "camera field of view")
    aim = lambda m: (m.to_3x3() @ Vector((0, 0, -1))).normalized()
    check((aim(obs["Spot"].matrix_world) - aim(spot)).length < 1e-4, "spot aim")
    s = obs["Spot"].data
    check(abs(s.energy - 500) < 0.1 and abs(s.spot_size - 1) < 1e-4 and abs(s.spot_blend - 0.25) < 1e-4, "spot settings")
    check((Vector(obs["Lamp"].data.color) - Vector((1, 0.5, 0.2))).length < 1e-3, "light color")
    can = obs["Can"].data
    sharp = can.attributes.get("sharp_edge")
    count = sum(d.value for d in sharp.data) if sharp else 0
    check(count == 32, "cylinder: rims sharp, side smooth (%d)" % count)
    ball = obs["A ball wit"].data
    check(ball.attributes.get("sharp_edge") is None and all(p.use_smooth for p in ball.polygons), "ball: all smooth")
    mats = {m.name: m.node_tree.nodes["Principled BSDF"].inputs for m in bpy.data.materials}
    red = mats["Red Paint"]
    check((Vector(red["Base Color"].default_value[:3]) - Vector((0.6, 0.05, 0.02))).length < 0.01, "color")
    check(abs(red["Roughness"].default_value - 0.3) < 0.006, "roughness")
    check(abs(mats["Glass"]["Alpha"].default_value - 0.4) < 0.006, "transparency")
    long = mats.get("Checker with a l")
    check(long is not None and long["Base Color"].is_linked, "texture linked")
    if long is not None and long["Base Color"].is_linked:
        t = long["Base Color"].links[0].from_node
        check(t.image.size[0] == 8 and abs(t.image.pixels[0] - 0.5) < 0.01, "texture copied next to the file and found")
        check(t.inputs[0].is_linked and tuple(t.inputs[0].links[0].from_node.inputs["Scale"].default_value) == (3, 2, 1),
              "texture tiling")
    index = [p.material_index for p in obs["Cube"].data.polygons]
    check(sorted(index.count(i) for i in range(3)) == [4, 4, 4], "materials per face")


def test_format():
    """What other programs were found to need, which a round trip does not show."""
    from viz_3ds import writer as w
    from viz_3ds.reader import read_3ds
    build_scene()
    path, r = save("a long file name.3ds")
    with open(path, "rb") as fh:
        data = fh.read()
    p = data.index(b"\x0a\xb0") + 8
    check(data.index(b"\0", p) - p <= 8, "scene name of at most 8 characters")
    src = read_3ds(path)
    check(all(len(o.name) <= 10 for o in src.objects) and all(len(m.name) <= 16 for m in src.materials), "short names")
    cam = next(o for o in src.objects if o.kind == 'CAMERA')
    # The camera's right side points down here, which is a positive roll in the format.
    check(bpy.data.objects["Cam"].matrix_world[2][0] < 0 and cam.roll > 0, "camera roll direction (%.3f)" % cam.roll)

    two = w.chunk(0xA020, w.chunk(0x0011, bytes((203, 45, 0))), w.chunk(0x0012, bytes((200, 20, 20))))
    mat = w.chunk(0xAFFF, w.chunk(0xA000, w.text("Red")), two)
    path = os.path.join(HERE, "color.3ds")
    with open(path, "wb") as fh:
        fh.write(w.document([mat], [], b""))
    got = [round(x * 255) for x in read_3ds(path).materials[0].diffuse]
    check(got == [200, 20, 20], "the true color of the two that are stored (%s)" % got)


def test_options():
    build_scene()
    path, r = save("mm.3ds", units='MILLIMETERS')
    size = np.ptp(bounds([bpy.data.objects["Can"]]), axis=0)
    empty()
    load(path)
    check(np.allclose(np.ptp(bounds([bpy.data.objects["Can"]]), axis=0), size * 1000, rtol=1e-4), "millimeters in the file")
    empty()
    load(path, units='MILLIMETERS')
    check(np.allclose(np.ptp(bounds([bpy.data.objects["Can"]]), axis=0), size, rtol=1e-4), "read as millimeters")
    empty()
    bpy.context.scene.unit_settings.scale_length = 0.001
    load(path, units='MILLIMETERS')
    check(np.allclose(np.ptp(bounds([bpy.data.objects["Can"]]), axis=0), size * 1000, rtol=1e-4), "Match Scene Units")

    obs = build_scene()
    bpy.ops.object.select_all(action='DESELECT')
    obs["Can"].select_set(True)
    path, r = save("one.3ds", use_selection=True, hierarchy=False)
    empty()
    load(path)
    check([o.name for o in bpy.data.objects] == ["Can"], "Selected Only")
    empty()
    try:
        r = save("none.3ds")[1]
    except RuntimeError:
        r = {'CANCELLED'}
    check(r == {'CANCELLED'} and not os.path.exists(os.path.join(HERE, "none.3ds")), "empty scene: no file")

    # A texture never replaces another file of the same name.
    folder = os.path.join(HERE, "other")
    os.makedirs(folder)
    with open(os.path.join(folder, "alongche.png"), "wb") as fh:
        fh.write(b"mine")
    build_scene()
    for i in range(2):
        bpy.ops.export_scene.viz_3ds(filepath=os.path.join(folder, "a.3ds"), units='METERS')
    with open(os.path.join(folder, "alongche.png"), "rb") as fh:
        check(fh.read() == b"mine", "existing files are not overwritten")
    check(len(os.listdir(folder)) == 3, "exporting again reuses the copied texture (%s)" % sorted(os.listdir(folder)))


def test_large_and_instances():
    empty()
    bpy.ops.mesh.primitive_grid_add(x_subdivisions=300, y_subdivisions=300, size=10)
    grid = bpy.context.object
    area = area_volume(grid)[0]
    path, r = save("large.3ds")
    empty()
    load(path)
    obs = [o for o in bpy.data.objects if o.type == 'MESH']
    check(len(obs) > 1 and sum(len(o.data.polygons) for o in obs) == 180000, "a large mesh is split (%d)" % len(obs))
    check(abs(sum(area_volume(o)[0] for o in obs) - area) < 1e-2, "and keeps its area")

    empty()
    bpy.ops.mesh.primitive_cube_add(location=(0, 0, 20))
    cube = bpy.context.object
    col = bpy.data.collections.new("Part")
    col.objects.link(cube)
    bpy.context.collection.objects.unlink(cube)
    for i in range(3):
        e = bpy.data.objects.new("Copy", None)
        e.instance_type, e.instance_collection = 'COLLECTION', col
        e.location, e.scale = (5 * i, 0, 0), (1 if i else -1, 1, 1)
        bpy.context.collection.objects.link(e)
    mod_cube = bpy.data.objects.new("Array", cube.data.copy())
    bpy.context.collection.objects.link(mod_cube)
    mod_cube.modifiers.new("Array", 'ARRAY').count = 3
    text = bpy.data.objects.new("Text", bpy.data.curves.new("Text", 'FONT'))
    text.data.body = "Hi"
    text.data.extrude = 0.1
    bpy.context.collection.objects.link(text)
    path, r = save("inst.3ds")
    empty()
    load(path)
    obs = [o for o in bpy.data.objects if o.type == 'MESH']
    cubes = [o for o in obs if len(o.data.polygons) == 12]
    check(len(cubes) == 3 and sorted(round(o.matrix_world.translation.x) for o in cubes) == [0, 5, 10], "collection instances")
    check(all(abs(area_volume(o)[1] - 8) < 1e-3 for o in cubes), "faces of a mirrored instance point out")
    check(any(len(o.data.polygons) == 36 for o in obs), "modifiers applied")
    check(any(o.name.startswith("Text") for o in obs), "text exported")


def test_scenes():
    """Found by exporting real projects."""
    from viz_3ds.exporter import LIMIT, split_faces
    # A mirror-imaged double of a face, and an exact double, both stay.
    from viz_3ds import writer as w
    empty()
    co = w.floats(0, 0, 0, 1, 0, 0, 0, 1, 0) * 3
    tri = b"".join(w.struct.pack("<4H", *t, 7) for t in ((0, 1, 2), (0, 2, 1), (3, 4, 5), (6, 7, 8), (0, 1, 2)))
    ob = w.chunk(0x4000, w.text("Double"), w.chunk(0x4100, w.chunk(0x4110, w.ushort(9), co), w.chunk(0x4120, w.ushort(5), tri)))
    path = os.path.join(HERE, "double.3ds")
    with open(path, "wb") as fh:
        fh.write(w.document([], [ob], b""))
    load(path)
    check(len(bpy.data.objects["Double"].data.polygons) == 5, "doubled faces are kept")

    # Greek and Cyrillic names, and thousands of equal ones.
    empty()
    me = bpy.data.meshes.new("Tri")
    me.from_pydata([(0, 0, 0), (1, 0, 0), (0, 1, 0)], [], [(0, 1, 2)])
    for name in ["Τοίχος", "Стул", "椅"] + ["Chair legs"] * 5000:
        bpy.context.collection.objects.link(bpy.data.objects.new(name, me))
    started = time.time()
    path, r = save("names.3ds")
    check(time.time() - started < 15, "5000 equal names are quick (%.1f s)" % (time.time() - started))
    empty()
    load(path)
    check({"Toichos", "Stul", "_"} <= {o.name for o in bpy.data.objects}, "names in Greek and Cyrillic are spelled out")

    # A material in a node group, and a cut-out made with a Mix Shader.
    build_scene()
    mat = bpy.data.materials["Checker with a long name"]
    tree = mat.node_tree
    img = next(n.image for n in tree.nodes if n.type == 'TEX_IMAGE')
    group = bpy.data.node_groups.new("Wrap", 'ShaderNodeTree')
    group.interface.new_socket("Tint", in_out='INPUT', socket_type='NodeSocketColor')
    group.interface.new_socket("Shader", in_out='OUTPUT', socket_type='NodeSocketShader')
    a, b, c = (group.nodes.new(t) for t in ("NodeGroupInput", "ShaderNodeBsdfDiffuse", "NodeGroupOutput"))
    group.links.new(a.outputs[0], b.inputs["Color"])
    group.links.new(b.outputs[0], c.inputs[0])
    node = tree.nodes.new("ShaderNodeGroup")
    node.node_tree = group
    clear = tree.nodes.new("ShaderNodeBsdfTransparent")
    mix = tree.nodes.new("ShaderNodeMixShader")
    mask = tree.nodes.new("ShaderNodeTexImage")
    mask.image = img
    picture = next(n for n in tree.nodes if n.type == 'TEX_IMAGE' and n != mask)
    out = next(n for n in tree.nodes if n.type == 'OUTPUT_MATERIAL')
    for x, y in ((picture.outputs[0], node.inputs[0]), (mask.outputs[1], mix.inputs[0]), (clear.outputs[0], mix.inputs[1]),
                 (node.outputs[0], mix.inputs[2]), (mix.outputs[0], out.inputs["Surface"])):
        tree.links.new(x, y)
    path, r = save("groups.3ds")
    from viz_3ds.reader import read_3ds
    maps = next(m for m in read_3ds(path).materials if m.name.startswith("Checker")).maps
    check("diffuse" in maps and maps["diffuse"].scale == [3, 2], "texture through a node group")
    check("opacity" in maps and maps["opacity"].tiling & 0x40, "cut-out through a Mix Shader")

    cube = bpy.data.objects["Cube"]
    bpy.context.view_layer.objects.active = cube
    bpy.ops.object.mode_set(mode='EDIT')
    save("edit.3ds")
    check(bpy.context.mode == 'EDIT_MESH', "Edit Mode is kept")
    bpy.ops.object.mode_set(mode='OBJECT')

    rng = np.random.default_rng(2)
    tri = rng.integers(0, 400000, (300000, 3))
    runs = split_faces(tri)
    check(runs[0][0] == 0 and runs[-1][1] == 300000 and all(x[1] == y[0] for x, y in zip(runs, runs[1:])) and
          all(y - x <= LIMIT and len(np.unique(tri[x:y])) <= LIMIT for x, y in runs), "splitting covers every face, within the limits")

    # Too large for the format: say so, and leave the file that was there.
    path = os.path.join(HERE, "keep.3ds")
    with open(path, "wb") as fh:
        fh.write(b"old")
    limit, w.MAX_SIZE = w.MAX_SIZE, 5000
    try:
        save("keep.3ds")
        text = ""
    except RuntimeError as ex:
        text = str(ex)
    finally:
        w.MAX_SIZE = limit
    with open(path, "rb") as fh:
        check("4 GB" in text and fh.read() == b"old", "too large: a clear message, the old file stays")


def test_damaged():
    build_scene()
    path, r = save("whole.3ds")
    with open(path, "rb") as fh:
        data = fh.read()
    rng = np.random.default_rng(1)
    bad = os.path.join(HERE, "bad.3ds")
    errors = 0
    for i in range(400):
        d = bytearray(data)
        if i % 3 == 0:
            d = d[:int(rng.integers(7, len(d)))]
        else:
            for p in rng.integers(6, len(d), 25):
                d[p] = int(rng.integers(0, 256))
        with open(bad, "wb") as fh:
            fh.write(d)
        empty()
        try:
            load(bad)
        except RuntimeError as ex:
            errors += 1
            print("   ", i, str(ex).strip()[-200:])
        for me in bpy.data.meshes:
            if me.validate():
                errors += 1
    check(errors == 0, "damaged files: read as far as possible (%d errors)" % errors)
    with open(bad, "wb") as fh:
        fh.write(b"not a model at all")
    empty()
    try:
        r = load(bad)
    except RuntimeError:
        r = {'CANCELLED'}
    check(r == {'CANCELLED'} and not bpy.data.objects, "another kind of file is refused")


try:
    import viz_3ds.ops
    # Keep the test's options out of the user's settings.
    viz_3ds.ops._options_file = lambda name: os.path.join(HERE, name)
    only = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    for test in (test_samples, test_round_trip, test_format, test_options, test_large_and_instances, test_scenes,
                 test_damaged):
        if only and test.__name__ not in only:
            continue
        print(test.__name__)
        try:
            test()
        except Exception:
            traceback.print_exc()
            fails.append(test.__name__)
except Exception:
    traceback.print_exc()
    fails.append("setup")
print("RESULT:", "FAILED: %s" % fails if fails else "ALL PASSED")
sys.exit(1 if fails else 0)
