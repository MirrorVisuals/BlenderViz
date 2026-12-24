# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: Apache-2.0

# Edit Mode levels (modifier and node) when things around them change: the base mesh, names,
# duplicated levels, repeated stable IDs, linked objects and library overrides.
# ./blender.bin --background --factory-startup --python tests/python/bl_edit_mode_robustness.py
import os
import sys
import tempfile

import bmesh
import bpy
from mathutils import Vector

failures = []
last_error = ""
KINDS = ("modifier", "node")
TMP = tempfile.mkdtemp(prefix="edit_mode_robustness_")


def check(cond, msg, detail=""):
    print(("  ok    " if cond else "  FAIL  ") + msg + ("" if cond or detail == "" else "  [{!s}]".format(detail)))
    if not cond:
        failures.append(msg)


def reset():
    bpy.ops.wm.read_factory_settings(use_empty=True)


def call(op, **kwargs):
    global last_error
    last_error = ""
    try:
        return op(**kwargs)
    except RuntimeError as ex:
        last_error = str(ex).strip()
        return {'CANCELLED'}


def tab():
    return call(bpy.ops.object.edit_mode_tab)


def activate(ob):
    for other in bpy.context.selected_objects:
        other.select_set(False)
    ob.select_set(True)
    bpy.context.view_layer.objects.active = ob


def node_tree():
    tree = bpy.data.node_groups.new("Edit Mode", 'GeometryNodeTree')
    tree.interface.new_socket("Geometry", in_out='INPUT', socket_type='NodeSocketGeometry')
    tree.interface.new_socket("Geometry", in_out='OUTPUT', socket_type='NodeSocketGeometry')
    group_in, group_out = tree.nodes.new('NodeGroupInput'), tree.nodes.new('NodeGroupOutput')
    node = tree.nodes.new('GeometryNodeEditMode')
    tree.links.new(group_in.outputs[0], node.inputs[0])
    tree.links.new(node.outputs[0], group_out.inputs[0])
    return tree


def add_level(ob, kind):
    if kind == "modifier":
        level = ob.modifiers.new("Level", 'EDIT_MODE')
    else:
        level = ob.modifiers.new("Level", 'NODES')
        level.node_group = node_tree()
    ob.modifiers.active = level
    return level


def edit_button(ob, level):
    activate(ob)
    if level.type == 'EDIT_MODE':
        return call(bpy.ops.object.edit_mode_level_edit, modifier=level.name)
    return call(bpy.ops.object.edit_mode_node_edit, modifier=level.name, node_id=level.edit_mode_pick())


def cube(name="Cube"):
    bpy.ops.mesh.primitive_cube_add()
    bpy.context.object.name = name
    return bpy.context.object


def result(ob):
    bpy.context.view_layer.update()
    dg = bpy.context.evaluated_depsgraph_get()
    dg.update()
    me = ob.evaluated_get(dg).to_mesh()
    return ([tuple(round(c, 3) for c in v.co) for v in me.vertices],
            [(p.use_smooth, p.material_index) for p in me.polygons])


def top(ob):
    return max((co[2] for co in result(ob)[0]), default=None)


def edit(ob, fn):
    bm = bmesh.from_edit_mesh(ob.data)
    fn(bm)
    bmesh.update_edit_mesh(ob.data)


def raise_top(ob, dz=1.0):
    def fn(bm):
        z = max(v.co.z for v in bm.verts)
        for v in bm.verts:
            if v.co.z > z - 1e-4:
                v.co.z += dz
    edit(ob, fn)


def select_faces(ob, pred):
    def fn(bm):
        for v in bm.verts:
            v.select_set(False)
        bm.select_flush(False)
        for f in bm.faces:
            f.select_set(pred(f))
    bpy.ops.mesh.select_mode(type='FACE')
    edit(ob, fn)


def extrude(ob, pred, dz):
    select_faces(ob, pred)
    bpy.ops.mesh.extrude_region_move(TRANSFORM_OT_translate={"value": (0, 0, dz)})


def is_top(f):
    return f.normal.z > 0.9


def is_bottom(f):
    return f.normal.z < -0.9


def session_keys(ob):
    return [key for key in ob.keys() if key.startswith(("_edit_mode", "_unwrap"))]


def edit_base(ob, fn):
    bpy.ops.object.mode_set(mode='EDIT')
    fn()
    bpy.ops.object.mode_set(mode='OBJECT')


def reopen(path):
    bpy.ops.wm.open_mainfile(filepath=path)


def test_rename_while_editing(kind):
    ob = cube()
    below = ob.modifiers.new("Below", 'SUBSURF')
    level = add_level(ob, kind)
    before = top(ob)
    tab()
    raise_top(ob)
    level.name = "Other Name"
    below.name = "Other Below"
    ob.name = "Other Object"
    tab()
    check(ob.mode == 'OBJECT' and not session_keys(ob), "leaves the renamed level", last_error)
    check(top(ob) > before + 0.9, "edits of the renamed level kept", top(ob))
    check(below.show_viewport, "renamed modifier below is visible again")


def test_base_element_deleted(kind):
    for below in ('NONE', 'SUBSURF', 'MIRROR', 'ARRAY', 'DECIMATE'):
        reset()
        bpy.ops.mesh.primitive_grid_add(x_subdivisions=4, y_subdivisions=4)
        ob = bpy.context.object
        if below != 'NONE':
            mod = ob.modifiers.new("Below", below)
        if below == 'SUBSURF':
            mod.subdivision_type = 'SIMPLE'
        if below == 'MIRROR':
            mod.use_axis = (False, False, True)
            mod.use_mirror_merge = False
        add_level(ob, kind)
        tab()
        target = Vector((0.5, 0.5, 0.0))
        edit(ob, lambda bm: setattr(min(bm.verts, key=lambda v: (v.co - target).length).co, "z", 1.0))
        tab()
        raised = [co[:2] for co in result(ob)[0] if co[2] > 0.9]

        def delete_corner():
            def fn(bm):
                for v in bm.verts:
                    v.select_set(v.co.x < -0.9 and v.co.y < -0.9)
            bpy.ops.mesh.select_mode(type='VERT')
            edit(ob, fn)
            bpy.ops.mesh.delete(type='VERT')
        edit_base(ob, delete_corner)
        now = [co[:2] for co in result(ob)[0] if co[2] > 0.9]
        check(len(raised) == 1 and now == raised, "above {}: edit stays on its point".format(below), (raised, now))


def test_base_extruded(kind):
    for collapse in (False, True):
        reset()
        ob = cube()
        if collapse:
            ob.modifiers.new("Below", 'SUBSURF').levels = 1
            bpy.ops.object.edit_mode_collapse_to(modifier="Below")
        add_level(ob, kind)
        tab()
        raise_top(ob)
        tab()
        before = top(ob)
        edit_base(ob, lambda: extrude(ob, lambda f: f.calc_center_median().z < -0.6, -1.0))
        check(abs(top(ob) - before) < 1e-3, "base extruded: edit kept", (before, top(ob)))
        edit_base(ob, lambda: bpy.ops.mesh.primitive_cube_add(location=(5, 0, 0)))
        check(abs(top(ob) - before) < 1e-3, "primitive added to the base: edit kept", (before, top(ob)))
        tab()
        ids = [tuple(d.value) for d in ob["_edit_mode_mesh"].attributes[".stable_id_point"].data]
        check(ob.mode == 'EDIT' and len(set(ids)) == len(ids) and (0, 0) not in ids, "base has unique IDs again")
        tab()
        check(abs(top(ob) - before) < 1e-3, "opened and closed: edit kept", (before, top(ob)))


def test_apply_below(kind):
    """Applying or collapsing modifiers below a level does not change the result."""
    for below in ('BEVEL', 'SUBSURF', 'SOLIDIFY'):
        for collapse in (False, True):
            reset()
            ob = cube()
            ob.modifiers.new("Below", below)
            add_level(ob, kind)
            tab()
            raise_top(ob)
            extrude(ob, is_top, 0.5)
            tab()
            before = sorted(result(ob)[0])
            if collapse:
                bpy.ops.object.edit_mode_collapse_to(modifier="Below")
            else:
                bpy.ops.object.modifier_apply(modifier="Below")
            check(sorted(result(ob)[0]) == before, "{} {}: same result".format(
                below, "collapsed" if collapse else "applied"))


def test_reopen_above_repeated_ids(kind):
    for below in ('BEVEL', 'SOLIDIFY'):
        reset()
        ob = cube()
        ob.modifiers.new("Subdivision", 'SUBSURF').levels = 1
        ob.modifiers.new("Below", below)
        add_level(ob, kind)
        tab()
        z = max(v.co.z for v in ob.data.vertices)
        select_faces(ob, lambda f: f.calc_center_median().z > z - 0.3 and f.normal.z > 0.5)
        bpy.ops.mesh.extrude_region_move(TRANSFORM_OT_translate={"value": (0, 0, 0.5)})
        tab()
        before = sorted(result(ob)[0])
        tab()
        check(ob.mode == 'EDIT', "level above Subdivision + {} opens again".format(below), last_error)
        if ob.mode == 'EDIT':
            tab()
        check(sorted(result(ob)[0]) == before, "above {}: same result after it".format(below))


def test_new_element_data(kind):
    ob = cube()
    for i in range(2):
        ob.data.materials.append(bpy.data.materials.new("Material"))
    for polygon in ob.data.polygons:
        polygon.material_index = 1
    crease = ob.data.attributes.new("crease_vert", 'FLOAT', 'POINT')
    for item in crease.data:
        item.value = 1.0
    add_level(ob, kind)
    tab()
    extrude(ob, is_top, 0.5)

    def fn(bm):
        layer = bm.verts.layers.float["crease_vert"]
        for v in bm.verts:
            v[layer] = 0.0
        for f in bm.faces:
            f.smooth = True
            f.material_index = 0
    edit(ob, fn)
    tab()
    faces = result(ob)[1]
    check(len(faces) == 10 and set(faces) == {(True, 0)}, "new faces keep smooth shading and the first material", faces)
    dg = bpy.context.evaluated_depsgraph_get()
    attribute = ob.evaluated_get(dg).data.attributes.get("crease_vert")
    check(attribute is None or max(d.value for d in attribute.data) == 0.0, "new vertices keep a cleared crease")


def test_empty_mesh(kind):
    ob = bpy.data.objects.new("Empty", bpy.data.meshes.new("Empty"))
    bpy.context.collection.objects.link(ob)
    activate(ob)
    add_level(ob, kind)
    tab()
    bpy.ops.mesh.primitive_cube_add(location=(3, 0, 0))
    tab()
    check(ob.mode == 'OBJECT' and len(result(ob)[0]) == 8, "cube added on an empty mesh is stored", last_error)
    tab()
    extrude(ob, is_top, 0.5)
    tab()
    points = result(ob)[0]
    check(ob.mode == 'OBJECT' and len(points) == 12 and abs(top(ob) - 1.5) < 1e-3 and
          min(co[0] for co in points) == 2.0, "and can be edited again", (len(points), last_error))


def test_same_new_elements(kind):
    # A duplicated level has the same IDs for its new elements.
    ob = cube()
    level = add_level(ob, kind)
    tab()
    extrude(ob, is_top, 0.5)
    edit(ob, lambda bm: [setattr(f, "material_index", 3) for f in bm.faces if is_top(f)])
    tab()
    bpy.ops.object.modifier_copy(modifier=level.name)
    ob.modifiers.active = ob.modifiers[-1]
    twice = len(result(ob)[0])
    check(twice == 16, "duplicated level is applied as well", twice)
    tab()
    check(ob.mode == 'EDIT', "duplicated level opens", last_error)
    if ob.mode == 'EDIT':
        raise_top(ob)
        tab()
    check(ob.mode == 'OBJECT' and len(result(ob)[0]) == 16 and top(ob) > 2.4, "and stores its edits", top(ob))

    # The lower level makes the same elements after the upper one did.
    reset()
    ob = cube()
    low, high = add_level(ob, kind), add_level(ob, kind)
    high.name = "High"
    tab()
    extrude(ob, is_top, 0.5)
    tab()
    ob.modifiers.active = low
    tab()
    extrude(ob, is_top, 0.25)
    tab()
    check(len(result(ob)[0]) == 16, "extrude in the level below later: both kept", len(result(ob)[0]))
    ob.modifiers.active = high
    tab()
    check(ob.mode == 'EDIT', "upper level opens", last_error)


def library(kind):
    ob = cube("Linked")
    add_level(ob, kind)
    tab()
    raise_top(ob)
    tab()
    path = os.path.join(TMP, "library.blend")
    bpy.ops.wm.save_as_mainfile(filepath=path)
    reset()
    with bpy.data.libraries.load(path, link=True) as (_src, dst):
        dst.objects = ["Linked"]
    ob = dst.objects[0]
    bpy.context.collection.objects.link(ob)
    return ob


def test_linked(kind):
    ob = library(kind)
    mesh = ob.data
    edit_button(ob, ob.modifiers[0])
    check(last_error != "" and ob.data == mesh and not session_keys(ob), "linked object: refused and unchanged")
    call(bpy.ops.object.edit_mode_collapse_to, modifier=ob.modifiers[0].name)
    check(last_error != "" and ob.data == mesh and len(ob.modifiers) == 1, "linked object: Collapse to Here refused")

    over = ob.override_create(remap_local_usages=True)
    mesh = over.data
    edit_button(over, over.modifiers[0])
    check(last_error != "" and over.data == mesh and over.mode == 'OBJECT', "level of a library override: refused")

    activate(over)
    bpy.ops.object.modifier_add(type='EDIT_MODE')
    own = over.modifiers[-1]
    edit_button(over, own)
    check(over.mode == 'EDIT', "own level on a library override opens", last_error)
    if over.mode == 'EDIT':
        raise_top(over)
        tab()
    before = top(over)
    name, path = over.name, os.path.join(TMP, "override.blend")
    bpy.ops.wm.save_as_mainfile(filepath=path)
    reopen(path)
    over = next(o for o in bpy.data.objects if o.name == name and o.override_library)
    check(before == 3.0 and top(over) == before, "its edits are there after save and reload", (before, top(over)))


def test_local_object_linked_mesh(kind):
    ob = library(kind)
    activate(ob)
    bpy.ops.object.make_local(type='SELECT_OBJECT')
    ob = bpy.context.object
    check(ob.library is None and ob.data.library is not None, "object is local, its mesh is linked")
    tab()
    check(ob.mode == 'EDIT', "Tab opens the level", last_error)
    raise_top(ob)
    tab()
    name, path = ob.name, os.path.join(TMP, "local.blend")
    bpy.ops.wm.save_as_mainfile(filepath=path)
    reopen(path)
    check(top(bpy.data.objects[name]) == 3.0, "edit is there after save and reload", top(bpy.data.objects[name]))


def test_unwrap(_kind):
    ob = cube()
    ob.modifiers.new("Bevel", 'BEVEL')
    level = ob.modifiers.new("Level", 'EDIT_MODE')
    ob.modifiers.active = level
    tab()
    raise_top(ob)
    tab()
    unwrap = ob.modifiers.new("Unwrap", 'UNWRAP')
    ob.modifiers.move(2, 1)
    ob.modifiers.active = unwrap
    tab()
    count = len(ob.data.polygons)
    bpy.ops.uv.smart_project()
    unwrap.name = "Other Unwrap"
    tab()
    check(ob.mode == 'OBJECT' and not session_keys(ob), "leaves the renamed Unwrap")
    check(unwrap.faces_num == count, "all faces above a Bevel are stored", (unwrap.faces_num, count))
    check(ob.modifiers["Bevel"].show_viewport, "Bevel visible again")


for name, test in [(k[5:], v) for k, v in list(globals().items()) if k.startswith("test_")]:
    for kind in KINDS if name != "unwrap" else ("modifier",):
        print("{} ({})".format(name.replace("_", " "), kind))
        reset()
        try:
            test(kind)
        except Exception as ex:
            import traceback
            traceback.print_exc()
            failures.append("{} ({}): {!r}".format(name, kind, ex))

print()
print("RESULT:", "ALL PASSED" if not failures else "{} FAILED".format(len(failures)))
# A non-zero exit code makes the test fail when run by CTest.
sys.exit(1 if failures else 0)
